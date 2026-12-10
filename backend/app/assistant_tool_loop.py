"""Bounded OpenAI tool loop for link and general assistant chats."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any

from app.assistant_context import (
    compact_layers_for_llm,
    ensure_layers,
    expire_pending_actions,
    increment_turn,
    sync_flat_mirrors,
    verify_anchor_unchanged,
)
from app.assistant_tools import ToolRuntime, tool_schemas, unambiguous_evidence_match

MAX_TOOL_ROUNDS = 4
MAX_TOOL_CALLS = 8
EVIDENCE_CHECK_TOOLS = frozenset({"find_support", "assess_link"})
EVIDENCE_RELATIONS = frozenset(
    {"SUPPORTS", "PARTIALLY_SUPPORTS", "DOES_NOT_SUPPORT", "UNCERTAIN"}
)


def fast_evidence_reply_enabled() -> bool:
    """On unless VEA_FAST_EVIDENCE_REPLY is 0, false, off, or no."""
    value = os.environ.get("VEA_FAST_EVIDENCE_REPLY", "1").strip().lower()
    return value in {"1", "true", "yes", "on"}


def _quoted(text: str) -> str:
    return "“" + " ".join(text.split()) + "”"


def evidence_reply_from_tool_result(result: dict[str, Any]) -> str | None:
    """Examiner sentence from one JEV check, or None when the model should write it."""
    if not isinstance(result, dict) or result.get("error"):
        return None
    if "span" in result and result.get("span") is None:
        return None
    assessment = result.get("assessment")
    if not isinstance(assessment, dict) or assessment.get("error") or assessment.get("needs_review"):
        return None
    relation = assessment.get("relation")
    evidence = assessment.get("evidence_text")
    criterion = assessment.get("criterion_text")
    if relation not in EVIDENCE_RELATIONS:
        return None
    if not isinstance(evidence, str) or not evidence.strip():
        return None
    if not isinstance(criterion, str) or not criterion.strip():
        return None
    evidence_q = _quoted(evidence)
    criterion_q = _quoted(criterion)
    if relation == "SUPPORTS":
        return f"{evidence_q} supports the criterion {criterion_q}."
    if relation == "PARTIALLY_SUPPORTS":
        return (
            f"{evidence_q} is relevant to {criterion_q}, but only partly supports it. "
            "Something required is missing or unclear."
        )
    if relation == "DOES_NOT_SUPPORT":
        return f"{evidence_q} does not support the criterion {criterion_q}."
    return (
        f"It is uncertain whether {evidence_q} supports {criterion_q}. "
        "This check could not decide reliably."
    )


def straight_evidence_reply(tool_trace: list[dict[str, Any]], rounds: int) -> str | None:
    """Reply for one completed evidence check on the first tool round."""
    if not fast_evidence_reply_enabled() or rounds != 1 or len(tool_trace) != 1:
        return None
    entry = tool_trace[0]
    if entry.get("name") not in EVIDENCE_CHECK_TOOLS or entry.get("error"):
        return None
    result = entry.get("result")
    if not isinstance(result, dict):
        return None
    return evidence_reply_from_tool_result(result)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _history_for_llm(messages: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [
        {"role": message["role"], "content": message["content"]}
        for message in messages
        if message.get("role") in {"user", "assistant"}
    ]


def run_assistant_turn(
    *,
    content: str | None,
    active_context: dict[str, Any],
    graph_service,
    record: dict[str, Any],
    judgement_state: dict[str, Any],
    classifier,
    retrieval_service,
    llm,
    prompt_loader,
    history: list[dict[str, Any]],
    data_dir: str,
    launch: bool = False,
) -> dict[str, Any]:
    from app.level_conversation import is_level_conversation_context, process_level_conversation_turn

    if is_level_conversation_context(active_context):
        context_id = active_context.get("context_id", "")
        user_content = content or ""
        history_messages = [
            *history,
            {"role": "user", "content": user_content, "context_id": context_id},
        ]
        return process_level_conversation_turn(
            active_context=active_context,
            llm=llm,
            prompt_loader=prompt_loader,
            messages=history_messages,
            context_id=context_id,
        )

    ensure_layers(active_context)
    expire_pending_actions(active_context)
    if not launch:
        increment_turn(active_context)

    citations: list[dict[str, Any]] = []
    tool_trace: list[dict[str, Any]] = []
    rounds = 0
    tool_calls = 0
    pending_created: list[str] = []
    pending_resolved: list[str] = []

    runtime = ToolRuntime(
        graph_service=graph_service,
        record=record,
        judgement_state=judgement_state,
        classifier=classifier,
        retrieval_service=retrieval_service,
        data_dir=data_dir,
        context=active_context,
        on_citations=lambda items: citations.extend(items),
    )

    system_prompt = prompt_loader.load_system()
    if launch:
        launch_prompt = prompt_loader.load_launch(active_context["source"])
        tools_prompt = prompt_loader.load("assistant_tools.txt")
        instructions = f"{system_prompt}\n\n{launch_prompt}\n\n{tools_prompt}"
        input_items: list[dict[str, Any]] = []
    else:
        tools_prompt = prompt_loader.load("assistant_tools.txt")
        instructions = f"{system_prompt}\n\n{tools_prompt}"
        input_items = _history_for_llm(history)
        if content:
            input_items.append({"role": "user", "content": content})

    context_payload = compact_layers_for_llm(active_context, graph_service)
    input_items = [
        {
            "role": "system",
            "content": f"Conversation context JSON:\n{json.dumps(context_payload, indent=2)}",
        },
        *input_items,
    ]

    tools = tool_schemas()
    assistant_text = ""
    fast_evidence_reply = False
    if not launch and content and str(content).strip() and fast_evidence_reply_enabled() and graph_service is not None:
        match = unambiguous_evidence_match(str(content), graph_service, record)
        if match is not None:
            started = _utc_now()
            try:
                result = runtime.assess_link(
                    int(match["start_char"]),
                    int(match["end_char"]),
                    str(match["criterion_id"]),
                    text=match.get("text"),
                )
            except Exception as exc:  # noqa: BLE001
                result = {"error": str(exc)}
            reply = evidence_reply_from_tool_result(result) if isinstance(result, dict) else None
            if reply:
                tool_trace.append(
                    {
                        "name": "assess_link",
                        "args": {
                            "start_char": match["start_char"],
                            "end_char": match["end_char"],
                            "criterion_id": match["criterion_id"],
                            "text": match.get("text"),
                        },
                        "result": result,
                        "error": None,
                        "started_at": started,
                    }
                )
                assistant_text = reply
                fast_evidence_reply = True

    while not assistant_text and rounds < MAX_TOOL_ROUNDS and tool_calls < MAX_TOOL_CALLS:
        rounds += 1
        response = llm.respond_with_tools(
            instructions=instructions,
            input_items=input_items,
            tools=tools if tool_calls < MAX_TOOL_CALLS else [],
        )
        if response.get("type") == "text":
            assistant_text = response.get("text") or ""
            break
        calls = response.get("calls") or []
        if not calls:
            break
        for call in calls:
            if tool_calls >= MAX_TOOL_CALLS:
                break
            tool_calls += 1
            name = call["name"]
            args = call.get("arguments") or {}
            started = _utc_now()
            try:
                result = runtime.dispatch(name, args)
            except Exception as exc:  # noqa: BLE001
                result = {"error": str(exc)}
            tool_trace.append(
                {
                    "name": name,
                    "args": args,
                    "result": result,
                    "error": result.get("error") if isinstance(result, dict) else None,
                    "started_at": started,
                }
            )
            if name == "propose_action" and isinstance(result, dict) and result.get("action_id"):
                pending_created.append(result["action_id"])
            if name == "resolve_pending_action" and isinstance(result, dict) and result.get("action_id"):
                pending_resolved.append(result["action_id"])
            call_id = call.get("call_id") or f"call-{tool_calls}"
            input_call = call.get("input_call")
            if input_call is None:
                input_call = {
                    "type": "function_call",
                    "call_id": call_id,
                    "name": name,
                    "arguments": json.dumps(args),
                }
            input_items.append(input_call)
            input_items.append(
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": json.dumps(result),
                }
            )
        reply = straight_evidence_reply(tool_trace, rounds)
        if reply:
            assistant_text = reply
            fast_evidence_reply = True
            break

    if not assistant_text:
        final = llm.respond_with_tools(
            instructions=instructions + "\n\nProvide a concise examiner-facing reply. Do not call tools.",
            input_items=input_items,
            tools=[],
        )
        assistant_text = final.get("text") or "I couldn't complete that request."

    sync_flat_mirrors(active_context)
    active_context["updated_at"] = _utc_now()
    verify_anchor_unchanged(active_context)

    trace = {
        "rounds": rounds,
        "tool_calls": tool_trace,
        "pending_created": pending_created,
        "pending_resolved": pending_resolved,
        "model": getattr(llm, "model", getattr(llm, "name", "unknown")),
        "fast_evidence_reply": fast_evidence_reply,
    }
    active_context["last_trace"] = trace

    return {
        "content": assistant_text,
        "intent": "TOOLS",
        "tool_results": tool_trace,
        "citations": _dedupe_citations(citations),
        "resolved_references": {},
        "clarification_needed": False,
        "active_context": active_context,
        "trace": trace,
    }


def _dedupe_citations(citations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for item in citations:
        key = json.dumps(item, sort_keys=True, default=str)
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique
