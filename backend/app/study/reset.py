"""Reset study progress for one internal TEST or INT participant.

The participant row, token digest, question assignments and interface labels stay.
interaction_events are append-only for vea_app, so this module only counts them.
Deletion of those rows is a separate admin command.
"""

from __future__ import annotations

import os
import re
from typing import Any

import psycopg
from psycopg.rows import dict_row

from app.db import transaction

_RESET_ID = re.compile(r"^(TEST|INT)-\d{3}$")
_STUDY_ID = "pilot-study"


class ResetRefused(ValueError):
    """The reset must not run."""


def reset_participant(
    participant_id: str,
    *,
    apply: bool = False,
    allow_active: bool = False,
) -> dict[str, Any]:
    """Dry-run by default. Pass apply=True to delete this participant's progress."""
    participant_id = _require_participant_id(participant_id)
    with transaction() as conn:
        _lock_participant(conn, participant_id)
        if _active_session_count(conn, participant_id) and not allow_active:
            raise ResetRefused(
                f"{participant_id} has an active study session. "
                "Pass --allow-active when that session is safe to discard."
            )
        session_ids = _marking_session_ids(conn, participant_id)
        counts = _progress_counts(conn, participant_id, session_ids)
        if apply:
            counts = _delete_progress(conn, participant_id, session_ids)
    result: dict[str, Any] = {
        "participant_id": participant_id,
        "study_id": _STUDY_ID,
        "dry_run": not apply,
        "applied": apply,
        "counts": counts,
    }
    if counts["interaction_events"]:
        result["marking_session_ids"] = session_ids
        result["interaction_events_cleanup"] = _cleanup_command(participant_id, session_ids)
    return result


def purge_interaction_events(
    participant_id: str,
    marking_session_ids: list[str],
    *,
    apply: bool = False,
) -> dict[str, Any]:
    """Delete interaction_events for session ids collected from a TEST or INT reset.

    Uses VEA_ADMIN_DATABASE_URL. Does not grant vea_app delete permission.
    """
    participant_id = _require_participant_id(participant_id)
    session_ids = _clean_session_ids(marking_session_ids)
    with transaction() as conn:
        _lock_participant(conn, participant_id)
        _refuse_foreign_sessions(conn, participant_id, session_ids)
        remaining = _event_count(conn, session_ids)
    deleted = 0
    if apply and remaining:
        deleted = _admin_delete_events(session_ids)
        with transaction() as conn:
            remaining = _event_count(conn, session_ids)
    return {
        "participant_id": participant_id,
        "study_id": _STUDY_ID,
        "dry_run": not apply,
        "applied": apply,
        "counts": {"interaction_events": deleted if apply else remaining},
        "interaction_events_remaining": remaining,
    }


def _require_participant_id(participant_id: str) -> str:
    cleaned = participant_id.strip()
    if not _RESET_ID.fullmatch(cleaned):
        raise ResetRefused(
            f"Refusing to reset {cleaned}. "
            "Only existing TEST-### and INT-### participants in pilot-study can be reset."
        )
    return cleaned


def _lock_participant(conn: psycopg.Connection, participant_id: str) -> None:
    row = conn.execute(
        """
        SELECT study_id FROM participants
        WHERE participant_id = %s
        FOR UPDATE
        """,
        (participant_id,),
    ).fetchone()
    if row is None:
        raise ResetRefused(f"Unknown participant: {participant_id}")
    if row["study_id"] != _STUDY_ID:
        raise ResetRefused(f"{participant_id} is not in {_STUDY_ID}")


def _active_session_count(conn: psycopg.Connection, participant_id: str) -> int:
    row = conn.execute(
        """
        SELECT COUNT(*) AS n FROM study_sessions
        WHERE participant_id = %s
          AND revoked_at IS NULL
          AND (expires_at IS NULL OR expires_at > NOW())
        """,
        (participant_id,),
    ).fetchone()
    return int(row["n"])


def _marking_session_ids(conn: psycopg.Connection, participant_id: str) -> list[str]:
    rows = conn.execute(
        """
        SELECT marking_session_id FROM marking_sessions
        WHERE participant_id = %s
        ORDER BY created_at, marking_session_id
        """,
        (participant_id,),
    ).fetchall()
    return [str(row["marking_session_id"]) for row in rows]


def _progress_counts(
    conn: psycopg.Connection,
    participant_id: str,
    session_ids: list[str],
) -> dict[str, int]:
    def one(sql: str, params: tuple[Any, ...]) -> int:
        row = conn.execute(sql, params).fetchone()
        return int(row["n"])

    return {
        "trial_submissions": one(
            """
            SELECT COUNT(*) AS n FROM trial_submissions
            WHERE trial_id IN (SELECT trial_id FROM trials WHERE participant_id = %s)
            """,
            (participant_id,),
        ),
        "trials": one(
            "SELECT COUNT(*) AS n FROM trials WHERE participant_id = %s",
            (participant_id,),
        ),
        "questionnaire_responses": one(
            "SELECT COUNT(*) AS n FROM questionnaire_responses WHERE participant_id = %s",
            (participant_id,),
        ),
        "walkthrough_completions": one(
            "SELECT COUNT(*) AS n FROM walkthrough_completions WHERE participant_id = %s",
            (participant_id,),
        ),
        "study_sessions": one(
            "SELECT COUNT(*) AS n FROM study_sessions WHERE participant_id = %s",
            (participant_id,),
        ),
        "marking_sessions": one(
            "SELECT COUNT(*) AS n FROM marking_sessions WHERE participant_id = %s",
            (participant_id,),
        ),
        "judgements": _count_sessions(conn, "judgements", session_ids),
        "ai_interpretations": _count_sessions(conn, "ai_interpretations", session_ids),
        "conversations": _count_sessions(conn, "conversations", session_ids),
        "interaction_events": _event_count(conn, session_ids),
    }


def _delete_progress(
    conn: psycopg.Connection,
    participant_id: str,
    session_ids: list[str],
) -> dict[str, int]:
    deleted = {
        "trial_submissions": _rowcount(
            conn,
            """
            DELETE FROM trial_submissions
            WHERE trial_id IN (SELECT trial_id FROM trials WHERE participant_id = %s)
            """,
            (participant_id,),
        ),
        "judgements": _delete_sessions(conn, "judgements", session_ids),
        "ai_interpretations": _delete_sessions(conn, "ai_interpretations", session_ids),
        "conversations": _delete_sessions(conn, "conversations", session_ids),
        "trials": _rowcount(
            conn,
            "DELETE FROM trials WHERE participant_id = %s",
            (participant_id,),
        ),
        "questionnaire_responses": _rowcount(
            conn,
            "DELETE FROM questionnaire_responses WHERE participant_id = %s",
            (participant_id,),
        ),
        "walkthrough_completions": _rowcount(
            conn,
            "DELETE FROM walkthrough_completions WHERE participant_id = %s",
            (participant_id,),
        ),
        "study_sessions": _rowcount(
            conn,
            "DELETE FROM study_sessions WHERE participant_id = %s",
            (participant_id,),
        ),
        "marking_sessions": _rowcount(
            conn,
            "DELETE FROM marking_sessions WHERE participant_id = %s",
            (participant_id,),
        ),
    }
    deleted["interaction_events"] = _event_count(conn, session_ids)
    return deleted


_SESSION_TABLES = frozenset({"judgements", "ai_interpretations", "conversations"})


def _count_sessions(conn: psycopg.Connection, table: str, session_ids: list[str]) -> int:
    if table not in _SESSION_TABLES or not session_ids:
        return 0
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM {table} WHERE marking_session_id = ANY(%s)",
        (session_ids,),
    ).fetchone()
    return int(row["n"])


def _delete_sessions(conn: psycopg.Connection, table: str, session_ids: list[str]) -> int:
    if table not in _SESSION_TABLES or not session_ids:
        return 0
    return _rowcount(
        conn,
        f"DELETE FROM {table} WHERE marking_session_id = ANY(%s)",
        (session_ids,),
    )


def _event_count(conn: psycopg.Connection, session_ids: list[str]) -> int:
    if not session_ids:
        return 0
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM interaction_events WHERE marking_session_id = ANY(%s)",
        (session_ids,),
    ).fetchone()
    return int(row["n"])


def _rowcount(conn: psycopg.Connection, sql: str, params: tuple[Any, ...]) -> int:
    cursor = conn.execute(sql, params)
    return int(cursor.rowcount)


def _clean_session_ids(marking_session_ids: list[str]) -> list[str]:
    cleaned: list[str] = []
    for raw in marking_session_ids:
        session_id = str(raw).strip()
        if session_id and session_id not in cleaned:
            cleaned.append(session_id)
    if not cleaned:
        raise ResetRefused("purge-interaction-events requires at least one marking session id")
    return cleaned


def _refuse_foreign_sessions(
    conn: psycopg.Connection,
    participant_id: str,
    session_ids: list[str],
) -> None:
    rows = conn.execute(
        """
        SELECT marking_session_id, participant_id
        FROM marking_sessions
        WHERE marking_session_id = ANY(%s)
        """,
        (session_ids,),
    ).fetchall()
    for row in rows:
        owner = row["participant_id"]
        if owner != participant_id:
            raise ResetRefused(
                f"Refusing to delete interaction events for {row['marking_session_id']}: "
                "that marking session belongs to another participant."
            )


def _admin_delete_events(session_ids: list[str]) -> int:
    url = os.getenv("VEA_ADMIN_DATABASE_URL", "").strip()
    if not url:
        raise ResetRefused(
            "VEA_ADMIN_DATABASE_URL is not set. "
            "vea_app cannot delete interaction_events."
        )
    try:
        with psycopg.connect(url, row_factory=dict_row) as conn:
            with conn.transaction():
                cursor = conn.execute(
                    "DELETE FROM interaction_events WHERE marking_session_id = ANY(%s)",
                    (session_ids,),
                )
                return int(cursor.rowcount)
    except psycopg.errors.InsufficientPrivilege as exc:
        raise ResetRefused(
            "The admin connection cannot delete interaction_events. "
            "Do not grant that permission to vea_app."
        ) from exc
    except psycopg.Error as exc:
        raise ResetRefused(f"Could not delete interaction events ({type(exc).__name__}).") from exc


def _cleanup_command(participant_id: str, session_ids: list[str]) -> str:
    flags = " ".join(f"--marking-session-id {session_id}" for session_id in session_ids)
    return (
        "python -m app.cli purge-interaction-events "
        f"--participant-id {participant_id} {flags} --apply"
    )
