from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from psycopg.types.json import Json

from app.db import transaction
from app.graph import is_codable_criterion
from app.graph_service import GraphService
from app.views import _strip_display_text, levels_view

EVENT_TYPES = frozenset(
    {
        "EVIDENCE_CODED",
        "CODING_REVISED",
        "CODING_REMOVED",
        "TENTATIVE_LEVEL_SET",
        "TENTATIVE_LEVEL_CLEARED",
    }
)

EXAMINER_RELATIONS = frozenset({"SUPPORTS", "PARTIALLY_SUPPORTS"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _span_id(start_char: int, end_char: int) -> str:
    return f"span-{start_char}-{end_char}"


def _new_relation_id() -> str:
    return f"rel-{uuid.uuid4().hex[:8]}"


def _new_session_id() -> str:
    return f"ms-{uuid.uuid4().hex[:8]}"


def _serialize_ts(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return value


def _empty_judgement_state(
    marking_session_id: str,
    assessment_id: str,
    response_id: str,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "marking_session_id": marking_session_id,
        "assessment_id": assessment_id,
        "response_id": response_id,
        "evidence_spans": [],
        "relations": [],
        "tentative_level": None,
        "events": [],
        "updated_at": None,
    }


class JudgementStore:
    """Marking session metadata and judgement documents in PostgreSQL."""

    def __init__(self, judgements_dir: Path | None = None) -> None:
        del judgements_dir

    def create_session(
        self,
        examiner_id: str,
        label: str | None = None,
        *,
        participant_id: str | None = None,
    ) -> dict[str, Any]:
        marking_session_id = _new_session_id()
        now = datetime.now(timezone.utc)
        owner = participant_id
        if owner is None and examiner_id.startswith(("BIO-", "STAGE2-", "FLOW-", "CONC-")):
            owner = examiner_id
        effective_examiner = owner or examiner_id
        with transaction() as conn:
            row = conn.execute(
                """
                INSERT INTO marking_sessions (
                    marking_session_id, participant_id, examiner_id, label, created_at
                ) VALUES (%s, %s, %s, %s, %s)
                RETURNING marking_session_id, examiner_id, label, created_at
                """,
                (marking_session_id, owner, effective_examiner, label, now),
            ).fetchone()
        return {
            "marking_session_id": row["marking_session_id"],
            "examiner_id": row["examiner_id"],
            "label": row["label"],
            "created_at": _serialize_ts(row["created_at"]),
        }

    def get_session(self, marking_session_id: str) -> dict[str, Any]:
        with transaction() as conn:
            row = conn.execute(
                """
                SELECT marking_session_id, examiner_id, label, created_at
                FROM marking_sessions
                WHERE marking_session_id = %s
                """,
                (marking_session_id,),
            ).fetchone()
        if row is None:
            raise KeyError(marking_session_id)
        return {
            "marking_session_id": row["marking_session_id"],
            "examiner_id": row["examiner_id"],
            "label": row["label"],
            "created_at": _serialize_ts(row["created_at"]),
        }

    def load(
        self,
        marking_session_id: str,
        assessment_id: str,
        response_id: str,
    ) -> dict[str, Any]:
        with transaction() as conn:
            row = conn.execute(
                """
                SELECT state FROM judgements
                WHERE marking_session_id = %s AND response_id = %s
                """,
                (marking_session_id, response_id),
            ).fetchone()
        if row is None:
            return _empty_judgement_state(marking_session_id, assessment_id, response_id)
        state = dict(row["state"])
        state.setdefault("marking_session_id", marking_session_id)
        state.setdefault("response_id", response_id)
        state.setdefault("assessment_id", assessment_id)
        return state

    def save(self, state: dict[str, Any]) -> None:
        marking_session_id = state["marking_session_id"]
        response_id = state["response_id"]
        assessment_id = state["assessment_id"]
        state["updated_at"] = _utc_now()
        now = datetime.now(timezone.utc)
        with transaction() as conn:
            conn.execute(
                """
                INSERT INTO judgements (
                    marking_session_id, response_id, assessment_id, state, version, updated_at
                ) VALUES (%s, %s, %s, %s, 1, %s)
                ON CONFLICT (marking_session_id, response_id) DO UPDATE SET
                    state = EXCLUDED.state,
                    assessment_id = EXCLUDED.assessment_id,
                    version = judgements.version + 1,
                    updated_at = EXCLUDED.updated_at
                """,
                (marking_session_id, response_id, assessment_id, Json(state), now),
            )

    def update(
        self,
        marking_session_id: str,
        assessment_id: str,
        response_id: str,
        mutator: Callable[[dict[str, Any]], Any],
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        with transaction() as conn:
            conn.execute(
                """
                INSERT INTO judgements (
                    marking_session_id, response_id, assessment_id, state, version, updated_at
                ) VALUES (%s, %s, %s, %s, 1, %s)
                ON CONFLICT (marking_session_id, response_id) DO NOTHING
                """,
                (
                    marking_session_id,
                    response_id,
                    assessment_id,
                    Json(_empty_judgement_state(marking_session_id, assessment_id, response_id)),
                    now,
                ),
            )
            row = conn.execute(
                """
                SELECT state, version FROM judgements
                WHERE marking_session_id = %s AND response_id = %s
                FOR UPDATE
                """,
                (marking_session_id, response_id),
            ).fetchone()
            if row is None:
                raise KeyError(marking_session_id)
            state = dict(row["state"])
            state.setdefault("marking_session_id", marking_session_id)
            state.setdefault("response_id", response_id)
            state.setdefault("assessment_id", assessment_id)
            mutator(state)
            state["updated_at"] = _utc_now()
            conn.execute(
                """
                UPDATE judgements
                SET state = %s, version = %s, updated_at = %s, assessment_id = %s
                WHERE marking_session_id = %s AND response_id = %s
                """,
                (Json(state), int(row["version"]) + 1, now, assessment_id, marking_session_id, response_id),
            )
        return state


def _append_event(
    state: dict[str, Any],
    event_type: str,
    examiner_id: str,
    payload: dict[str, Any],
) -> None:
    if event_type not in EVENT_TYPES:
        raise ValueError(f"Unknown event type: {event_type}")
    events = state.setdefault("events", [])
    seq = len(events) + 1
    events.append(
        {
            "seq": seq,
            "type": event_type,
            "at": _utc_now(),
            "examiner_id": examiner_id,
            "payload": payload,
        }
    )


def _validate_span(record: dict[str, Any], start_char: int, end_char: int, text: str) -> None:
    response_text = record["text"]
    if start_char < 0 or end_char <= start_char or end_char > len(response_text):
        raise ValueError("Invalid character offsets for response text")
    if response_text[start_char:end_char] != text:
        raise ValueError("Text does not match response slice at given offsets")


def _require_criterion(graph_service: GraphService, criterion_id: str) -> dict[str, Any]:
    try:
        node = graph_service.get_node(criterion_id)
    except KeyError as exc:
        raise KeyError(criterion_id) from exc
    if not is_codable_criterion(node.get("segment_type")):
        raise ValueError(f"Node is not a codable criterion: {criterion_id}")
    return node


def _find_span(state: dict[str, Any], start_char: int, end_char: int) -> dict[str, Any] | None:
    span_id = _span_id(start_char, end_char)
    for span in state["evidence_spans"]:
        if span["id"] == span_id:
            return span
    return None


def _ensure_span(
    state: dict[str, Any],
    record: dict[str, Any],
    start_char: int,
    end_char: int,
    text: str,
) -> dict[str, Any]:
    _validate_span(record, start_char, end_char, text)
    existing = _find_span(state, start_char, end_char)
    if existing is not None:
        return existing
    span = {
        "id": _span_id(start_char, end_char),
        "response_id": record["response_id"],
        "start_char": start_char,
        "end_char": end_char,
        "text": text,
        "created_at": _utc_now(),
    }
    state["evidence_spans"].append(span)
    return span


def _find_relation(state: dict[str, Any], span_id: str, criterion_id: str) -> dict[str, Any] | None:
    for relation in state["relations"]:
        if (
            relation["source"] == span_id
            and relation["target"] == criterion_id
            and relation.get("origin") == "examiner"
            and relation.get("relation") in EXAMINER_RELATIONS
        ):
            return relation
    return None


def _validate_examiner_relation(relation: str) -> str:
    normalized = relation.strip().upper()
    if normalized not in EXAMINER_RELATIONS:
        raise ValueError(f"Unsupported examiner relation: {relation}")
    return normalized


def _find_relation_by_id(state: dict[str, Any], coding_id: str) -> dict[str, Any] | None:
    for relation in state["relations"]:
        if relation["id"] == coding_id:
            return relation
    return None


def _cleanup_orphan_span(state: dict[str, Any], span_id: str) -> None:
    if any(relation["source"] == span_id for relation in state["relations"]):
        return
    state["evidence_spans"] = [span for span in state["evidence_spans"] if span["id"] != span_id]


def _criterion_display(graph_service: GraphService, criterion_id: str) -> dict[str, Any]:
    node = graph_service.get_node(criterion_id)
    parent_id = node.get("parent_id")
    parent_text = None
    if parent_id:
        try:
            parent = graph_service.get_node(parent_id)
            if parent.get("segment_type") == "indicative_point":
                parent_text = _strip_display_text(parent["text"])
        except KeyError:
            parent_text = None
    return {
        "criterion_id": criterion_id,
        "criterion_text": _strip_display_text(node["text"]),
        "parent_key_step_id": parent_id if parent_text else None,
        "parent_key_step_text": parent_text,
    }


def create_coding(
    state: dict[str, Any],
    record: dict[str, Any],
    graph_service: GraphService,
    *,
    start_char: int,
    end_char: int,
    text: str,
    criterion_id: str,
    examiner_id: str,
    relation: str = "SUPPORTS",
) -> dict[str, Any]:
    _require_criterion(graph_service, criterion_id)
    relation_type = _validate_examiner_relation(relation)
    span = _ensure_span(state, record, start_char, end_char, text)
    existing = _find_relation(state, span["id"], criterion_id)
    if existing is not None:
        return existing

    now = _utc_now()
    relation = {
        "id": _new_relation_id(),
        "source": span["id"],
        "target": criterion_id,
        "relation": relation_type,
        "origin": "examiner",
        "examiner_id": examiner_id,
        "created_at": now,
        "updated_at": now,
    }
    state["relations"].append(relation)
    _append_event(
        state,
        "EVIDENCE_CODED",
        examiner_id,
        {
            "coding_id": relation["id"],
            "span": {
                "start_char": start_char,
                "end_char": end_char,
                "text": text,
            },
            "criterion_id": criterion_id,
        },
    )
    return relation


def update_coding(
    state: dict[str, Any],
    record: dict[str, Any],
    graph_service: GraphService,
    coding_id: str,
    *,
    criterion_id: str | None = None,
    start_char: int | None = None,
    end_char: int | None = None,
    text: str | None = None,
    examiner_id: str,
    relation: str | None = None,
) -> dict[str, Any]:
    relation_row = _find_relation_by_id(state, coding_id)
    if relation_row is None:
        raise KeyError(coding_id)

    before = {
        "coding_id": relation_row["id"],
        "span_id": relation_row["source"],
        "criterion_id": relation_row["target"],
        "relation": relation_row.get("relation"),
    }
    old_span_id = relation_row["source"]

    if criterion_id is not None:
        _require_criterion(graph_service, criterion_id)
        duplicate = _find_relation(state, relation_row["source"], criterion_id)
        if duplicate is not None and duplicate["id"] != coding_id:
            raise ValueError("Coding already exists for this span and criterion")
        relation_row["target"] = criterion_id

    if start_char is not None or end_char is not None or text is not None:
        if start_char is None or end_char is None or text is None:
            raise ValueError("Provide start_char, end_char, and text together")
        span = _ensure_span(state, record, start_char, end_char, text)
        duplicate = _find_relation(state, span["id"], relation_row["target"])
        if duplicate is not None and duplicate["id"] != coding_id:
            raise ValueError("Coding already exists for this span and criterion")
        relation_row["source"] = span["id"]

    if relation is not None:
        relation_row["relation"] = _validate_examiner_relation(relation)

    relation_row["updated_at"] = _utc_now()
    relation_row["examiner_id"] = examiner_id
    _cleanup_orphan_span(state, old_span_id)

    after = {
        "coding_id": relation_row["id"],
        "span_id": relation_row["source"],
        "criterion_id": relation_row["target"],
        "relation": relation_row.get("relation"),
    }
    if before != after:
        _append_event(
            state,
            "CODING_REVISED",
            examiner_id,
            {"before": before, "after": after},
        )
    return relation_row


def remove_coding(
    state: dict[str, Any],
    coding_id: str,
    *,
    examiner_id: str,
) -> None:
    relation = _find_relation_by_id(state, coding_id)
    if relation is None:
        raise KeyError(coding_id)

    span_id = relation["source"]
    state["relations"] = [item for item in state["relations"] if item["id"] != coding_id]
    _cleanup_orphan_span(state, span_id)
    _append_event(
        state,
        "CODING_REMOVED",
        examiner_id,
        {
            "coding_id": coding_id,
            "span_id": span_id,
            "criterion_id": relation["target"],
        },
    )


def set_tentative_level(
    state: dict[str, Any],
    levels: list[dict[str, Any]],
    level: int | None,
    *,
    examiner_id: str,
) -> dict[str, Any] | None:
    previous = state.get("tentative_level")
    if level is None:
        if previous is not None:
            state["tentative_level"] = None
            _append_event(
                state,
                "TENTATIVE_LEVEL_CLEARED",
                examiner_id,
                {"previous_level": previous.get("level")},
            )
        return None

    entry = next((item for item in levels if item["level"] == level), None)
    if entry is None:
        raise ValueError(f"Unknown level: {level}")

    tentative = {
        "level": entry["level"],
        "level_node_id": entry.get("id"),
        "source": entry.get("source"),
        "examiner_id": examiner_id,
        "set_at": _utc_now(),
    }
    state["tentative_level"] = tentative
    _append_event(
        state,
        "TENTATIVE_LEVEL_SET",
        examiner_id,
        {
            "previous_level": previous.get("level") if previous else None,
            "level": tentative["level"],
            "level_node_id": tentative["level_node_id"],
        },
    )
    return tentative


def _span_by_id(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {span["id"]: span for span in state.get("evidence_spans", [])}


def judgement_view(
    state: dict[str, Any],
    graph_service: GraphService,
    data_dir: str | Path,
) -> dict[str, Any]:
    spans_by_id = _span_by_id(state)
    codings: list[dict[str, Any]] = []
    for relation in state.get("relations", []):
        span = spans_by_id.get(relation["source"])
        if span is None:
            continue
        criterion = _criterion_display(graph_service, relation["target"])
        codings.append(
            {
                "id": relation["id"],
                "relation": relation["relation"],
                "origin": relation.get("origin"),
                "start_char": span["start_char"],
                "end_char": span["end_char"],
                "text": span["text"],
                "created_at": relation.get("created_at"),
                "updated_at": relation.get("updated_at"),
                **criterion,
            }
        )

    tentative_level = state.get("tentative_level")
    level_context = None
    if tentative_level is not None:
        level_context = level_context_view(
            graph_service,
            data_dir,
            tentative_level["level"],
            state=state,
        )

    return {
        "marking_session_id": state["marking_session_id"],
        "assessment_id": state["assessment_id"],
        "spans": [
            {
                "id": span["id"],
                "start_char": span["start_char"],
                "end_char": span["end_char"],
                "text": span["text"],
            }
            for span in state.get("evidence_spans", [])
        ],
        "codings": codings,
        "tentative_level": tentative_level,
        "level_context": level_context,
    }


def level_context_view(
    graph_service: GraphService,
    data_dir: str | Path,
    level: int,
    *,
    state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    levels_payload = levels_view(graph_service, data_dir)
    levels = levels_payload["levels"]
    entry = next((item for item in levels if item["level"] == level), None)
    if entry is None:
        raise ValueError(f"Unknown level: {level}")

    coding_ids_by_criterion: dict[str, list[str]] = {}
    if state is not None:
        for relation in state.get("relations", []):
            coding_ids_by_criterion.setdefault(relation["target"], []).append(relation["id"])

    required_criteria: list[dict[str, Any]] = []
    for node_id, node in graph_service.graph.nodes.items():
        if node["node_type"] != "level_rule" or node.get("level") != level:
            continue
        for edge in graph_service.graph.out_edges.get(node_id, []):
            if edge["kind"] != "assessment" or edge["relation"] != "REQUIRES":
                continue
            target_id = edge["target"]
            try:
                target = graph_service.get_node(target_id)
            except KeyError:
                continue
            subtree_ids = graph_service.part_of_subtree_ids(target_id)
            linked_coding_ids: list[str] = []
            seen_coding_ids: set[str] = set()
            for criterion_id in subtree_ids:
                for coding_id in coding_ids_by_criterion.get(criterion_id, []):
                    if coding_id not in seen_coding_ids:
                        seen_coding_ids.add(coding_id)
                        linked_coding_ids.append(coding_id)
            required_criteria.append(
                {
                    "criterion_id": target_id,
                    "criterion_text": _strip_display_text(target["text"]),
                    "rule_id": node_id,
                    "rule_text": node["text"].strip(),
                    "coding_ids": linked_coding_ids,
                }
            )

    return {
        "level": entry["level"],
        "label": entry["label"],
        "mark_range": entry.get("mark_range"),
        "text": entry.get("text"),
        "rules": entry.get("rules", []),
        "source": entry.get("source"),
        "provenance": entry.get("provenance"),
        "mark_range_source": entry.get("mark_range_source"),
        "required_criteria": required_criteria,
    }
