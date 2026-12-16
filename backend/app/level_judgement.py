"""Orchestrate tentative-level AI checking."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from app.level_classifier import LevelJudgementClassifier
from app.level_context import (
    build_level_judgement_context,
    counts_as_level_support,
    discover_uncoded_candidates,
    summarize_coded_evidence,
)
from app.level_debug import maybe_save_level_judgement_prompt_debug
from app.level_evaluation import assemble_response_evaluation, present_selected_level

USER_STATUSES = frozenset({"dismissed", "explore"})
AI_CHECK_LABELS = {
    "ALIGNS": "Broadly aligns",
    "PARTIALLY_ALIGNS": "Needs review",
    "DOES_NOT_ALIGN": "Does not align",
    "UNCERTAIN": "Needs review",
}

logger = logging.getLogger(__name__)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _alignment(decision: dict[str, Any] | None) -> str:
    if not decision:
        return "UNCERTAIN"
    return str(decision.get("alignment") or decision.get("outcome") or "UNCERTAIN")


def _needs_attention(
    decision: dict[str, Any],
    rule_coverage: list[dict[str, Any]],
) -> list[str]:
    items: list[str] = []
    seen: set[str] = set()

    for item in rule_coverage:
        if not item.get("satisfied"):
            line = f"Missing requirement: {item['criterion_text']}"
            if line not in seen:
                items.append(line)
                seen.add(line)

    for entry in decision.get("unresolved") or []:
        line = str(entry).strip()
        if line and line not in seen:
            items.append(line)
            seen.add(line)

    for dimension, note in dict(decision.get("dimension_coverage") or {}).items():
        if not note:
            continue
        lowered = note.lower()
        if any(token in lowered for token in ("gap", "missing", "weak", "partial", "unclear", "issue", "lack")):
            label = dimension.replace("_", " ")
            line = f"{label}: {note}"
            if line not in seen:
                items.append(line)
                seen.add(line)
    return items


def build_level_review_summary(
    interpretation: dict[str, Any],
    *,
    context: dict[str, Any],
) -> dict[str, Any]:
    verdict = interpretation.get("verdict") or {}
    alignment = _alignment(verdict)
    supporting_evidence = [
        item
        for item in context.get("coded_support") or []
        if counts_as_level_support(item.get("jev_relation"))
    ]
    evidence_mapped = summarize_coded_evidence(supporting_evidence)
    needs_attention = _needs_attention(verdict, context.get("rule_coverage") or [])

    return {
        "level": interpretation.get("level"),
        "descriptor_text": (context.get("level_descriptor") or {}).get("text"),
        "ai_check_label": AI_CHECK_LABELS.get(alignment, "Needs review"),
        "alignment": alignment,
        "reason": verdict.get("reason"),
        "evidence_mapped": evidence_mapped,
        "needs_attention": needs_attention,
        "key_guidance": context.get("key_guidance") or "",
        "mapped_evidence_detail": [
            {
                "criterion_id": item["criterion_id"],
                "label": item["label"],
                "spans": item["spans"],
            }
            for item in evidence_mapped
        ],
    }


def _cached_evaluation(
    ai_payload: dict[str, Any],
    fingerprint: str,
) -> dict[str, Any] | None:
    matches = [
        item
        for item in ai_payload.get("level_interpretations", [])
        if item.get("status") != "error"
        and item.get("judgement_fingerprint") == fingerprint
        and item.get("response_evaluation")
    ]
    if not matches:
        return None
    matches.sort(key=lambda item: item.get("updated_at") or item.get("created_at") or "")
    return matches[-1]


def run_level_check(
    *,
    classifier: LevelJudgementClassifier,
    evidence_classifier,
    graph_service,
    record: dict[str, Any],
    judgement_state: dict[str, Any],
    ai_payload: dict[str, Any],
    data_dir: str,
    stage: str,
    stage_source: str,
    retrieval_service=None,
) -> dict[str, Any]:
    if judgement_state.get("tentative_level") is None:
        raise ValueError("Tentative level must be set before running a level check.")

    context = build_level_judgement_context(
        graph_service=graph_service,
        record=record,
        judgement_state=judgement_state,
        ai_payload=ai_payload,
        data_dir=data_dir,
        stage=stage,
        stage_source=stage_source,
    )
    tentative = judgement_state["tentative_level"]
    fingerprint = context["judgement_fingerprint"]
    cached = _cached_evaluation(ai_payload, fingerprint)
    now = _utc_now()
    interpretation: dict[str, Any] = {
        "id": f"ai-{uuid.uuid4().hex[:8]}",
        "kind": "level",
        "response_id": record["response_id"],
        "level": tentative["level"],
        "level_node_id": tentative.get("level_node_id"),
        "judgement_fingerprint": fingerprint,
        "evidence_fingerprint": fingerprint,
        "context": context,
        "stage": stage,
        "stage_source": stage_source,
        "explore_context": None,
        "created_at": now,
        "updated_at": now,
        "llm_call": False,
    }

    if cached is not None:
        evaluation = cached["response_evaluation"]
        interpretation["uncoded_candidates"] = list(cached.get("uncoded_candidates") or [])
    else:
        maybe_save_level_judgement_prompt_debug(
            context,
            meta={
                "response_id": record["response_id"],
                "marking_session_id": judgement_state.get("marking_session_id"),
                "assessment_id": judgement_state.get("assessment_id"),
                "tentative_level": tentative.get("level"),
                "stage": stage,
                "stage_source": stage_source,
            },
        )
        try:
            decision = classifier.classify(context)
        except Exception as exc:
            logger.exception("level check failed")
            interpretation["verdict"] = None
            interpretation["intervention"] = None
            interpretation["status"] = "error"
            interpretation["error"] = str(exc)
            return interpretation
        interpretation["llm_call"] = True
        evaluation = assemble_response_evaluation(context, decision.reading)
        unmet = [
            item
            for item in evaluation.get("levels") or []
            if item.get("level") == tentative["level"]
            for requirement in item.get("requirements") or []
            if requirement.get("status") == "unmet"
        ]
        if unmet:
            context = {**context, "rule_coverage": unmet}
            interpretation["uncoded_candidates"] = discover_uncoded_candidates(
                classifier=evidence_classifier,
                graph_service=graph_service,
                record=record,
                judgement_state=judgement_state,
                context=context,
                retrieval_service=retrieval_service,
            )
        else:
            interpretation["uncoded_candidates"] = []

    presented = present_selected_level(
        evaluation,
        int(tentative["level"]),
        guidance=list(context.get("level_guidance") or []),
        coded_support=list(context.get("coded_support") or []),
    )
    interpretation["response_evaluation"] = evaluation
    interpretation["verdict"] = presented["verdict"]
    interpretation["intervention"] = presented["intervention"]
    interpretation["summary"] = presented["summary"]
    interpretation["reading_evidence"] = presented["reading_evidence"]
    interpretation["status"] = "silent" if presented["intervention"]["type"] == "SILENCE" else "pending"
    return interpretation


def build_level_explore_context(
    interpretation: dict[str, Any],
    judgement_state: dict[str, Any],
) -> dict[str, Any]:
    return {
        "kind": "level",
        "level": interpretation.get("level"),
        "verdict": interpretation.get("verdict"),
        "intervention": interpretation.get("intervention"),
        "summary": interpretation.get("summary"),
        "context": interpretation.get("context"),
        "uncoded_candidates": interpretation.get("uncoded_candidates"),
        "tentative_level": judgement_state.get("tentative_level"),
        "stage": interpretation.get("stage"),
        "prepared_at": _utc_now(),
    }


def update_level_interpretation_status(
    payload: dict[str, Any],
    ai_id: str,
    status: str,
    judgement_state: dict[str, Any],
) -> dict[str, Any]:
    if status not in USER_STATUSES:
        raise ValueError(f"Unsupported status: {status}")
    interpretation = None
    for item in payload.get("level_interpretations", []):
        if item["id"] == ai_id:
            interpretation = item
            break
    if interpretation is None:
        raise KeyError(ai_id)
    if interpretation["status"] not in {"pending", "dismissed", "explore"}:
        raise ValueError(f"Interpretation is not actionable: {interpretation['status']}")
    interpretation["status"] = status
    interpretation["updated_at"] = _utc_now()
    if status == "explore":
        interpretation["explore_context"] = build_level_explore_context(
            interpretation,
            judgement_state,
        )
    return interpretation
