"""PostgreSQL persistence for study assignments, sessions, and trials."""

from __future__ import annotations

import hashlib
import json
import secrets
import uuid
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any

from psycopg import errors
from psycopg.types.json import Json

from app.db import open_pool, transaction
from app.study.security import study_session_ttl_hours


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _trial_create_lock_key(participant_id: str, assessment_id: str, response_id: str) -> int:
    raw = f"{participant_id}\0{assessment_id}\0{response_id}".encode("utf-8")
    return zlib.crc32(raw) & 0x7FFFFFFF


def _iso(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _parse_updated_at(value: Any) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _canonical_updated_at(value: Any) -> str:
    return _parse_updated_at(value).isoformat()


def _updated_at_matches(stored: Any, expected: str) -> bool:
    try:
        return _parse_updated_at(stored) == _parse_updated_at(expected)
    except (TypeError, ValueError):
        return False


def _monotonic_updated_at(previous: Any | None) -> datetime:
    """Ensure updated_at strictly increases so rapid writes cannot look unchanged."""
    now = _utc_now()
    if previous is None:
        return now
    prev = _parse_updated_at(previous)
    if now <= prev:
        return prev + timedelta(microseconds=1)
    return now


def _serialize_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {key: _iso(val) for key, val in dict(row).items()}


def _assignment_key(questions: list[dict[str, Any]]) -> tuple[tuple[str, str, int, str], ...]:
    return tuple(
        sorted(
            (
                str(item["assessment_id"]),
                str(item["artifact_version"]),
                int(item["question_order"]),
                str(item.get("condition", "vea")),
            )
            for item in questions
        )
    )


class StudyStore:
    def __init__(self) -> None:
        open_pool()

    @classmethod
    def from_env(cls) -> StudyStore:
        return cls()

    def upsert_participant(
        self,
        *,
        participant_id: str,
        study_id: str,
        token_digest: str,
        condition: str,
        subject: str,
        experience: str,
    ) -> None:
        with transaction() as conn:
            conn.execute(
                """
                INSERT INTO participants (
                    participant_id, study_id, token_digest, condition, subject, experience, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (participant_id) DO UPDATE SET
                    study_id = EXCLUDED.study_id,
                    token_digest = EXCLUDED.token_digest,
                    condition = EXCLUDED.condition,
                    subject = EXCLUDED.subject,
                    experience = EXCLUDED.experience
                """,
                (
                    participant_id,
                    study_id,
                    token_digest,
                    condition,
                    subject,
                    experience,
                    _utc_now(),
                ),
            )

    def replace_participant_questions(
        self,
        participant_id: str,
        questions: list[dict[str, Any]],
    ) -> None:
        current = self.list_participant_questions(participant_id)
        if _assignment_key(current) == _assignment_key(questions):
            return
        with transaction() as conn:
            conn.execute(
                "DELETE FROM participant_questions WHERE participant_id = %s",
                (participant_id,),
            )
            for item in questions:
                conn.execute(
                    """
                    INSERT INTO participant_questions (
                        participant_id, assessment_id, artifact_version, question_order, condition
                    ) VALUES (%s, %s, %s, %s, %s)
                    """,
                    (
                        participant_id,
                        item["assessment_id"],
                        item["artifact_version"],
                        item["question_order"],
                        item.get("condition", "vea"),
                    ),
                )

    def get_participant_by_token_digest(self, token_digest: str) -> dict[str, Any] | None:
        with transaction() as conn:
            row = conn.execute(
                "SELECT * FROM participants WHERE token_digest = %s",
                (token_digest,),
            ).fetchone()
        return _serialize_row(row)

    def get_participant(self, participant_id: str) -> dict[str, Any] | None:
        with transaction() as conn:
            row = conn.execute(
                "SELECT * FROM participants WHERE participant_id = %s",
                (participant_id,),
            ).fetchone()
        return _serialize_row(row)

    def list_participant_questions(self, participant_id: str) -> list[dict[str, Any]]:
        with transaction() as conn:
            rows = conn.execute(
                """
                SELECT assessment_id, artifact_version, question_order, condition
                FROM participant_questions
                WHERE participant_id = %s
                ORDER BY question_order ASC, assessment_id ASC
                """,
                (participant_id,),
            ).fetchall()
        return [_serialize_row(dict(row)) for row in rows]  # type: ignore[misc]

    def create_study_session(self, participant_id: str) -> dict[str, Any]:
        session_id = _new_id("ss")
        now = _utc_now()
        ttl = study_session_ttl_hours()
        expires_at = now + timedelta(hours=ttl)
        with transaction() as conn:
            conn.execute(
                """
                UPDATE study_sessions
                SET revoked_at = %s
                WHERE participant_id = %s AND revoked_at IS NULL
                """,
                (now, participant_id),
            )
            conn.execute(
                """
                INSERT INTO study_sessions (
                    session_id, participant_id, created_at, last_seen_at, expires_at
                ) VALUES (%s, %s, %s, %s, %s)
                """,
                (session_id, participant_id, now, now, expires_at),
            )
        return {
            "session_id": session_id,
            "participant_id": participant_id,
            "created_at": now.isoformat(),
            "expires_at": expires_at.isoformat(),
        }

    def revoke_study_session(self, session_id: str) -> bool:
        now = _utc_now()
        with transaction() as conn:
            row = conn.execute(
                """
                UPDATE study_sessions
                SET revoked_at = %s
                WHERE session_id = %s AND revoked_at IS NULL
                RETURNING session_id
                """,
                (now, session_id),
            ).fetchone()
        return row is not None

    def touch_study_session(self, session_id: str) -> dict[str, Any] | None:
        now = _utc_now()
        ttl = study_session_ttl_hours()
        expires_at = now + timedelta(hours=ttl)
        with transaction() as conn:
            row = conn.execute(
                """
                SELECT * FROM study_sessions
                WHERE session_id = %s
                FOR UPDATE
                """,
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            if row.get("revoked_at") is not None:
                return None
            row_expires = row.get("expires_at")
            if row_expires is not None and _parse_updated_at(row_expires) < now:
                return None
            conn.execute(
                """
                UPDATE study_sessions
                SET last_seen_at = %s, expires_at = %s
                WHERE session_id = %s
                """,
                (now, expires_at, session_id),
            )
            row = conn.execute(
                "SELECT * FROM study_sessions WHERE session_id = %s",
                (session_id,),
            ).fetchone()
        return _serialize_row(row)

    def set_study_session_expires_at(self, session_id: str, expires_at: datetime) -> None:
        with transaction() as conn:
            conn.execute(
                "UPDATE study_sessions SET expires_at = %s WHERE session_id = %s",
                (expires_at, session_id),
            )

    def get_marking_session_participant_id(self, marking_session_id: str) -> str | None:
        with transaction() as conn:
            row = conn.execute(
                """
                SELECT participant_id FROM marking_sessions
                WHERE marking_session_id = %s
                """,
                (marking_session_id,),
            ).fetchone()
        if row is None:
            return None
        return row.get("participant_id")

    def get_study_session(self, session_id: str) -> dict[str, Any] | None:
        with transaction() as conn:
            row = conn.execute(
                "SELECT * FROM study_sessions WHERE session_id = %s",
                (session_id,),
            ).fetchone()
        return _serialize_row(row)

    def create_trial(
        self,
        *,
        participant_id: str,
        assessment_id: str,
        artifact_version: str,
        response_id: str,
        candidate_id: str,
        response_order: int,
        marking_session_id: str,
    ) -> dict[str, Any]:
        trial_id = _new_id("trial")
        now = _utc_now()
        with transaction() as conn:
            conn.execute(
                "SELECT pg_advisory_xact_lock(%s)",
                (_trial_create_lock_key(participant_id, assessment_id, response_id),),
            )
            existing = conn.execute(
                """
                SELECT * FROM trials
                WHERE participant_id = %s AND assessment_id = %s AND response_id = %s
                """,
                (participant_id, assessment_id, response_id),
            ).fetchone()
            if existing is not None:
                return _serialize_row(existing)
            conn.execute(
                """
                INSERT INTO marking_sessions (
                    marking_session_id, participant_id, examiner_id, label, created_at
                ) VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (marking_session_id) DO NOTHING
                """,
                (marking_session_id, participant_id, participant_id, "study-trial", now),
            )
            conn.execute("SAVEPOINT trial_insert")
            try:
                row = conn.execute(
                    """
                    INSERT INTO trials (
                        trial_id, participant_id, assessment_id, artifact_version,
                        response_id, candidate_id, response_order, marking_session_id,
                        status, created_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'open', %s)
                    RETURNING *
                    """,
                    (
                        trial_id,
                        participant_id,
                        assessment_id,
                        artifact_version,
                        response_id,
                        candidate_id,
                        response_order,
                        marking_session_id,
                        now,
                    ),
                ).fetchone()
            except errors.UniqueViolation:
                conn.execute("ROLLBACK TO SAVEPOINT trial_insert")
                row = conn.execute(
                    """
                    SELECT * FROM trials
                    WHERE participant_id = %s AND assessment_id = %s AND response_id = %s
                       OR marking_session_id = %s
                    LIMIT 1
                    """,
                    (participant_id, assessment_id, response_id, marking_session_id),
                ).fetchone()
        return _serialize_row(row) or {}

    def get_trial(self, trial_id: str) -> dict[str, Any] | None:
        with transaction() as conn:
            row = conn.execute("SELECT * FROM trials WHERE trial_id = %s", (trial_id,)).fetchone()
        return _serialize_row(row)

    def get_open_trial(self, participant_id: str, assessment_id: str) -> dict[str, Any] | None:
        with transaction() as conn:
            row = conn.execute(
                """
                SELECT * FROM trials
                WHERE participant_id = %s AND assessment_id = %s AND status = 'open'
                ORDER BY response_order ASC
                LIMIT 1
                """,
                (participant_id, assessment_id),
            ).fetchone()
        return _serialize_row(row)

    def list_trials_for_question(self, participant_id: str, assessment_id: str) -> list[dict[str, Any]]:
        with transaction() as conn:
            rows = conn.execute(
                """
                SELECT t.*, s.final_mark, s.submitted_at
                FROM trials t
                LEFT JOIN trial_submissions s ON s.trial_id = t.trial_id
                WHERE t.participant_id = %s AND t.assessment_id = %s
                ORDER BY t.response_order ASC
                """,
                (participant_id, assessment_id),
            ).fetchall()
        return [_serialize_row(dict(row)) for row in rows]  # type: ignore[misc]

    def submit_trial(self, trial_id: str, final_mark: int) -> dict[str, Any]:
        now = _utc_now()
        with transaction() as conn:
            locked = conn.execute(
                "SELECT trial_id, status FROM trials WHERE trial_id = %s FOR UPDATE",
                (trial_id,),
            ).fetchone()
            if locked is None:
                return {}
            existing = conn.execute(
                "SELECT final_mark FROM trial_submissions WHERE trial_id = %s",
                (trial_id,),
            ).fetchone()
            if existing:
                if int(existing["final_mark"]) == final_mark:
                    row = conn.execute(
                        "SELECT * FROM trials WHERE trial_id = %s",
                        (trial_id,),
                    ).fetchone()
                    return _serialize_row(row) or {}
                raise ValueError("Trial already submitted with a different mark")
            conn.execute(
                "INSERT INTO trial_submissions (trial_id, final_mark, submitted_at) VALUES (%s, %s, %s)",
                (trial_id, final_mark, now),
            )
            conn.execute(
                "UPDATE trials SET status = 'submitted' WHERE trial_id = %s",
                (trial_id,),
            )
            row = conn.execute(
                "SELECT * FROM trials WHERE trial_id = %s",
                (trial_id,),
            ).fetchone()
        return _serialize_row(row) or {}

    def get_walkthrough_completion(
        self,
        participant_id: str,
        condition: str = "vea",
    ) -> dict[str, Any] | None:
        with transaction() as conn:
            row = conn.execute(
                """
                SELECT * FROM walkthrough_completions
                WHERE participant_id = %s AND condition = %s
                """,
                (participant_id, condition),
            ).fetchone()
        return _serialize_row(row)

    def record_walkthrough_completion(
        self,
        participant_id: str,
        marking_session_id: str,
        final_mark: int,
        *,
        condition: str = "vea",
    ) -> dict[str, Any]:
        now = _utc_now()
        with transaction() as conn:
            conn.execute(
                """
                INSERT INTO walkthrough_completions (
                    participant_id, condition, marking_session_id, final_mark, completed_at
                ) VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (participant_id, condition) DO UPDATE SET
                    marking_session_id = EXCLUDED.marking_session_id,
                    final_mark = EXCLUDED.final_mark,
                    completed_at = EXCLUDED.completed_at
                """,
                (participant_id, condition, marking_session_id, final_mark, now),
            )
            row = conn.execute(
                """
                SELECT * FROM walkthrough_completions
                WHERE participant_id = %s AND condition = %s
                """,
                (participant_id, condition),
            ).fetchone()
        return _serialize_row(row) or {}

    def get_submission(self, trial_id: str) -> dict[str, Any] | None:
        with transaction() as conn:
            row = conn.execute(
                "SELECT * FROM trial_submissions WHERE trial_id = %s",
                (trial_id,),
            ).fetchone()
        return _serialize_row(row)

    def final_mark_for_marking_session(self, marking_session_id: str) -> tuple[int | None, str | None]:
        with transaction() as conn:
            row = conn.execute(
                """
                SELECT s.final_mark, s.submitted_at
                FROM trial_submissions s
                JOIN trials t ON t.trial_id = s.trial_id
                WHERE t.marking_session_id = %s
                """,
                (marking_session_id,),
            ).fetchone()
        if row is None:
            return None, None
        submitted_at = _iso(row["submitted_at"])
        return int(row["final_mark"]), str(submitted_at) if submitted_at else None

    def get_interface_labels(self, participant_id: str) -> dict[str, str] | None:
        with transaction() as conn:
            row = conn.execute(
                "SELECT interface_labels FROM participants WHERE participant_id = %s",
                (participant_id,),
            ).fetchone()
        if not row or not row["interface_labels"]:
            return None
        loaded = row["interface_labels"]
        if isinstance(loaded, str):
            loaded = json.loads(loaded)
        if not isinstance(loaded, dict) or not loaded.get("A") or not loaded.get("B"):
            return None
        return {"A": str(loaded["A"]), "B": str(loaded["B"])}

    def set_interface_labels_if_empty(self, participant_id: str, labels: dict[str, str]) -> dict[str, str]:
        existing = self.get_interface_labels(participant_id)
        if existing:
            return existing
        payload = {"A": labels["A"], "B": labels["B"]}
        with transaction() as conn:
            conn.execute(
                """
                UPDATE participants
                SET interface_labels = %s
                WHERE participant_id = %s AND interface_labels IS NULL
                """,
                (Json(payload), participant_id),
            )
        return self.get_interface_labels(participant_id) or {"A": labels["A"], "B": labels["B"]}

    def _questionnaire_row_to_item(self, row: dict[str, Any]) -> dict[str, Any]:
        item = _serialize_row(row) or {}
        answers = item.pop("answers_json", None)
        context = item.pop("context_json", None)
        if isinstance(answers, str):
            answers = json.loads(answers or "{}")
        item["answers"] = answers or {}
        if isinstance(context, str):
            context = json.loads(context or "null")
        item["context"] = context
        if item.get("updated_at") is not None:
            item["updated_at"] = _canonical_updated_at(item["updated_at"])
        return item

    def get_questionnaire_response(
        self,
        participant_id: str,
        questionnaire_key: str,
        scope: str,
    ) -> dict[str, Any] | None:
        with transaction() as conn:
            row = conn.execute(
                """
                SELECT * FROM questionnaire_responses
                WHERE participant_id = %s AND questionnaire_key = %s AND scope = %s
                """,
                (participant_id, questionnaire_key, scope),
            ).fetchone()
        if not row:
            return None
        return self._questionnaire_row_to_item(dict(row))

    def list_questionnaire_responses(
        self,
        participant_id: str | None = None,
        *,
        submitted_only: bool = False,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM questionnaire_responses"
        params: list[Any] = []
        clauses: list[str] = []
        if participant_id:
            clauses.append("participant_id = %s")
            params.append(participant_id)
        if submitted_only:
            clauses.append("status = 'submitted'")
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY participant_id, scope, questionnaire_key"
        with transaction() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._questionnaire_row_to_item(dict(row)) for row in rows]

    def save_questionnaire_response(
        self,
        *,
        participant_id: str,
        questionnaire_key: str,
        scope: str,
        version: int,
        answers: dict[str, Any],
        context: dict[str, Any] | None,
        status: str,
        expected_updated_at: str | None,
    ) -> dict[str, Any]:
        answers_json = Json(answers)
        context_json = Json(context) if context is not None else None
        with transaction() as conn:
            current = conn.execute(
                """
                SELECT status, updated_at, answers_json, started_at
                FROM questionnaire_responses
                WHERE participant_id = %s AND questionnaire_key = %s AND scope = %s
                FOR UPDATE
                """,
                (participant_id, questionnaire_key, scope),
            ).fetchone()
            current_answers = None
            if current:
                raw_answers = current["answers_json"]
                if isinstance(raw_answers, str):
                    current_answers = raw_answers
                else:
                    current_answers = json.dumps(raw_answers, sort_keys=True)
            new_answers = json.dumps(answers, sort_keys=True)
            if current and current["status"] == "submitted":
                if status != "submitted" or current_answers != new_answers:
                    raise ValueError("Questionnaire already submitted")
                return self.get_questionnaire_response(participant_id, questionnaire_key, scope) or {}
            if current and expected_updated_at:
                if not _updated_at_matches(current["updated_at"], expected_updated_at):
                    raise ValueError("Questionnaire was updated elsewhere")
            if current and expected_updated_at is None:
                raise ValueError("Questionnaire was updated elsewhere")
            now = _monotonic_updated_at(current["updated_at"] if current else None)
            submitted_at = now if status == "submitted" else None
            if current is None:
                conn.execute(
                    """
                    INSERT INTO questionnaire_responses (
                        participant_id, questionnaire_key, scope, version, answers_json,
                        context_json, status, started_at, updated_at, submitted_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        participant_id,
                        questionnaire_key,
                        scope,
                        version,
                        answers_json,
                        context_json,
                        status,
                        now,
                        now,
                        submitted_at,
                    ),
                )
            else:
                updated = conn.execute(
                    """
                    UPDATE questionnaire_responses
                    SET version = %s, answers_json = %s, context_json = %s, status = %s,
                        updated_at = %s, submitted_at = COALESCE(%s, submitted_at)
                    WHERE participant_id = %s AND questionnaire_key = %s AND scope = %s
                      AND updated_at = %s
                    """,
                    (
                        version,
                        answers_json,
                        context_json,
                        status,
                        now,
                        submitted_at,
                        participant_id,
                        questionnaire_key,
                        scope,
                        current["updated_at"],
                    ),
                )
                if updated.rowcount == 0:
                    raise ValueError("Questionnaire was updated elsewhere")
        return self.get_questionnaire_response(participant_id, questionnaire_key, scope) or {}

    def get_trial_by_marking_session(self, marking_session_id: str) -> dict[str, Any] | None:
        with transaction() as conn:
            row = conn.execute(
                "SELECT * FROM trials WHERE marking_session_id = %s",
                (marking_session_id,),
            ).fetchone()
        return _serialize_row(row)

    @staticmethod
    def generate_token() -> str:
        return secrets.token_urlsafe(32)