"""Persistence for evidence- and level-scoped AI interpretations."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from psycopg.types.json import Json

from app.db import transaction

SCHEMA_VERSION = 2


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class AIInterpretationStore:
    def __init__(self, base_dir: Path | None = None) -> None:
        del base_dir

    def load(self, marking_session_id: str, response_id: str) -> dict[str, Any]:
        with transaction() as conn:
            row = conn.execute(
                """
                SELECT payload FROM ai_interpretations
                WHERE marking_session_id = %s AND response_id = %s
                """,
                (marking_session_id, response_id),
            ).fetchone()
        if row is None:
            return self._empty_payload(marking_session_id, response_id)
        payload = dict(row["payload"])
        payload.setdefault("interpretations", [])
        payload.setdefault("level_interpretations", [])
        return payload

    def save(self, payload: dict[str, Any]) -> None:
        marking_session_id = payload["marking_session_id"]
        response_id = payload["response_id"]
        payload["schema_version"] = SCHEMA_VERSION
        payload["updated_at"] = _utc_now()
        now = datetime.now(timezone.utc)
        with transaction() as conn:
            conn.execute(
                """
                INSERT INTO ai_interpretations (
                    marking_session_id, response_id, payload, version, updated_at
                ) VALUES (%s, %s, %s, 1, %s)
                ON CONFLICT (marking_session_id, response_id) DO UPDATE SET
                    payload = EXCLUDED.payload,
                    version = ai_interpretations.version + 1,
                    updated_at = EXCLUDED.updated_at
                """,
                (marking_session_id, response_id, Json(payload), now),
            )

    def update(
        self,
        marking_session_id: str,
        response_id: str,
        mutator: Callable[[dict[str, Any]], Any],
    ) -> Any:
        now = datetime.now(timezone.utc)
        empty = self._empty_payload(marking_session_id, response_id)
        with transaction() as conn:
            conn.execute(
                """
                INSERT INTO ai_interpretations (
                    marking_session_id, response_id, payload, version, updated_at
                ) VALUES (%s, %s, %s, 1, %s)
                ON CONFLICT (marking_session_id, response_id) DO NOTHING
                """,
                (marking_session_id, response_id, Json(empty), now),
            )
            row = conn.execute(
                """
                SELECT payload, version FROM ai_interpretations
                WHERE marking_session_id = %s AND response_id = %s
                FOR UPDATE
                """,
                (marking_session_id, response_id),
            ).fetchone()
            if row is None:
                raise KeyError(marking_session_id)
            payload = dict(row["payload"])
            payload.setdefault("interpretations", [])
            payload.setdefault("level_interpretations", [])
            result = mutator(payload)
            payload["schema_version"] = SCHEMA_VERSION
            payload["updated_at"] = _utc_now()
            conn.execute(
                """
                UPDATE ai_interpretations
                SET payload = %s, version = %s, updated_at = %s
                WHERE marking_session_id = %s AND response_id = %s
                """,
                (Json(payload), int(row["version"]) + 1, now, marking_session_id, response_id),
            )
        return result

    def _empty_payload(self, marking_session_id: str, response_id: str) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "marking_session_id": marking_session_id,
            "response_id": response_id,
            "interpretations": [],
            "level_interpretations": [],
        }

    def add_evidence(self, payload: dict[str, Any], interpretation: dict[str, Any]) -> dict[str, Any]:
        now = _utc_now()
        for existing in payload["interpretations"]:
            if existing.get("coding_id") == interpretation["coding_id"] and existing.get("status") != "superseded":
                existing["status"] = "superseded"
                existing["superseded_by"] = interpretation["id"]
                existing["updated_at"] = now
        payload["interpretations"].append(interpretation)
        return interpretation

    def add_level(self, payload: dict[str, Any], interpretation: dict[str, Any]) -> dict[str, Any]:
        now = _utc_now()
        for existing in payload.get("level_interpretations", []):
            if existing.get("status") == "superseded":
                continue
            if existing.get("level") != interpretation.get("level"):
                continue
            existing["status"] = "superseded"
            existing["superseded_by"] = interpretation["id"]
            existing["updated_at"] = now
        payload.setdefault("level_interpretations", []).append(interpretation)
        return interpretation

    def find_evidence(self, payload: dict[str, Any], ai_id: str) -> dict[str, Any]:
        for interpretation in payload.get("interpretations", []):
            if interpretation["id"] == ai_id:
                return interpretation
        raise KeyError(ai_id)

    def find_level(self, payload: dict[str, Any], ai_id: str) -> dict[str, Any]:
        for interpretation in payload.get("level_interpretations", []):
            if interpretation["id"] == ai_id:
                return interpretation
        raise KeyError(ai_id)

    def add(self, payload: dict[str, Any], interpretation: dict[str, Any]) -> dict[str, Any]:
        return self.add_evidence(payload, interpretation)

    def find(self, payload: dict[str, Any], ai_id: str) -> dict[str, Any]:
        return self.find_evidence(payload, ai_id)


def resolve_evidence_interpretation(
    payload: dict[str, Any],
    *,
    ai_id: str | None = None,
    coding_id: str | None = None,
) -> dict[str, Any]:
    """Find an evidence interpretation by id, or the latest one for a coding."""
    if ai_id:
        for interpretation in payload.get("interpretations", []):
            if interpretation.get("id") == ai_id:
                return interpretation
    if coding_id:
        matches = [
            item
            for item in payload.get("interpretations", [])
            if item.get("coding_id") == coding_id and item.get("status") != "superseded"
        ]
        if not matches:
            matches = [
                item
                for item in payload.get("interpretations", [])
                if item.get("coding_id") == coding_id
            ]
        if matches:
            matches.sort(key=lambda item: item.get("updated_at") or item.get("created_at") or "")
            return matches[-1]
    raise KeyError(ai_id or coding_id or "interpretation")


def _coding_matches(interpretation: dict[str, Any], relation: dict[str, Any], span: dict[str, Any]) -> bool:
    return (
        interpretation["criterion_id"] == relation["target"]
        and interpretation["start_char"] == span["start_char"]
        and interpretation["end_char"] == span["end_char"]
    )


def active_interpretations(
    payload: dict[str, Any],
    judgement_state: dict[str, Any],
) -> list[dict[str, Any]]:
    spans = {span["id"]: span for span in judgement_state.get("evidence_spans", [])}
    relations = {relation["id"]: relation for relation in judgement_state.get("relations", [])}
    active: list[dict[str, Any]] = []
    for interpretation in payload.get("interpretations", []):
        if interpretation.get("status") == "superseded":
            continue
        relation = relations.get(interpretation.get("coding_id"))
        if relation is None:
            continue
        span = spans.get(relation["source"])
        if span is None or not _coding_matches(interpretation, relation, span):
            continue
        active.append(interpretation)
    return active


def materials_revision(data_dir: str | Path, assessment_id: str) -> str:
    root = Path(data_dir) / "questions"
    digest = hashlib.sha256()
    found = False
    for name in (f"{assessment_id}.json", f"{assessment_id}-relationships.json"):
        path = root / name
        if not path.is_file():
            continue
        digest.update(name.encode("utf-8"))
        digest.update(path.read_bytes())
        found = True
    if not found:
        digest.update(assessment_id.encode("utf-8"))
    return digest.hexdigest()[:16]


def evaluation_config_id() -> str:
    from app.paths import PROMPTS_DIR

    path = PROMPTS_DIR / "level_judgement.txt"
    prompt_hash = hashlib.sha256(path.read_bytes()).hexdigest()[:12] if path.is_file() else "missing"
    return f"shared-level-eval-1:{prompt_hash}"


def active_level_interpretation(
    payload: dict[str, Any],
    judgement_state: dict[str, Any],
    *,
    data_dir: str | Path | None = None,
) -> dict[str, Any] | None:
    tentative = judgement_state.get("tentative_level")
    if tentative is None:
        return None
    fingerprint = judgement_fingerprint(judgement_state, payload, data_dir=data_dir)
    matches: list[dict[str, Any]] = []
    for interpretation in payload.get("level_interpretations", []):
        if interpretation.get("status") in {"superseded", "error"}:
            continue
        if interpretation.get("level") != tentative.get("level"):
            continue
        if interpretation.get("judgement_fingerprint") != fingerprint:
            continue
        matches.append(interpretation)
    if not matches:
        return None
    matches.sort(key=lambda item: item.get("updated_at") or item.get("created_at") or "")
    return matches[-1]


def judgement_fingerprint(
    judgement_state: dict[str, Any],
    ai_payload: dict[str, Any] | None = None,
    *,
    data_dir: str | Path | None = None,
) -> str:
    """Evidence-state key. The tentative level is intentionally absent."""
    from app.paths import DATA_DIR

    data_dir = data_dir or DATA_DIR
    assessment_id = str(judgement_state.get("assessment_id") or "")
    relations = sorted(
        (
            relation["id"],
            relation["target"],
            relation["source"],
        )
        for relation in judgement_state.get("relations", [])
    )
    spans = sorted(
        (
            span["id"],
            span["start_char"],
            span["end_char"],
            span.get("text"),
        )
        for span in judgement_state.get("evidence_spans", [])
    )
    jev: list[tuple[Any, Any]] = []
    if ai_payload is not None:
        for item in active_interpretations(ai_payload, judgement_state):
            relation = (item.get("jev_direct") or item.get("jev") or {}).get("relation")
            jev.append((item.get("coding_id"), relation))
        jev.sort(key=lambda pair: (str(pair[0]), str(pair[1])))
    payload = {
        "response_id": judgement_state.get("response_id"),
        "assessment_id": assessment_id,
        "materials": materials_revision(data_dir, assessment_id) if assessment_id else "",
        "config": evaluation_config_id(),
        "relations": relations,
        "spans": spans,
        "jev": jev,
    }
    return json.dumps(payload, sort_keys=True)


_CLIENT_HIDDEN_KEYS = frozenset(
    {
        "response_id",
        "jev",
        "jev_direct",
        "jev_additional",
        "response_evaluation",
    }
)

_PUBLIC_RELATION_CHECK_KEYS = (
    "relation",
    "probability",
    "confidence",
    "probabilities",
    "needs_review",
    "status",
)


def _public_relation_check(interpretation: dict[str, Any]) -> dict[str, Any] | None:
    check = interpretation.get("jev_direct") or interpretation.get("jev")
    if not check:
        return None
    return {key: check[key] for key in _PUBLIC_RELATION_CHECK_KEYS if key in check}


def _sanitize_intervention_message(message: str) -> str:
    if not message:
        return message
    replacements = (
        (
            "Jev could not reliably decide whether this evidence supports",
            "The evidence check could not reliably decide whether this supports",
        ),
        ("Jev reads this evidence as", "This evidence reads as"),
        ("Jev agrees this supports", "This evidence appears to support"),
    )
    updated = message
    for old, new in replacements:
        updated = updated.replace(old, new)
    return updated


def _public_intervention(intervention: dict[str, Any] | None) -> dict[str, Any] | None:
    if not intervention:
        return intervention
    payload = dict(intervention)
    message = payload.get("message")
    if isinstance(message, str):
        payload["message"] = _sanitize_intervention_message(message)
    reasons = payload.get("reasons")
    if isinstance(reasons, list):
        payload["reasons"] = [
            "classifier_disagrees" if reason == "jev_disagrees" else reason
            for reason in reasons
        ]
        payload["reasons"] = [
            "uncertain_relation" if reason == "jev_uncertain" else reason
            for reason in payload["reasons"]
        ]
    return payload


def public_interpretation(interpretation: dict[str, Any]) -> dict[str, Any]:
    payload = {
        key: value
        for key, value in interpretation.items()
        if key not in _CLIENT_HIDDEN_KEYS
    }
    relation_check = _public_relation_check(interpretation)
    if relation_check is not None:
        payload["relation_check"] = relation_check
    if "intervention" in payload:
        payload["intervention"] = _public_intervention(payload.get("intervention"))
    return payload
