"""Shared FastAPI dependencies."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import HTTPException, Request

from app.judgement import JudgementStore
from app.study.security import study_mode_enabled
from app.study.service import StudyService
from app.study.store import StudyStore

STUDY_SESSION_COOKIE = "vea_study_session"

from app.paths import DATA_DIR as _DATA_DIR_PATH
from app.paths import PROJECT_ROOT

DATA_DIR = str(_DATA_DIR_PATH)
JUDGEMENTS_DIR = Path(os.getenv("VEA_JUDGEMENTS_DIR", str(Path(DATA_DIR) / "judgements")))

_study_store: StudyStore | None = None


def judgement_store() -> JudgementStore:
    path = Path(os.getenv("VEA_JUDGEMENTS_DIR", str(Path(DATA_DIR) / "judgements")))
    return JudgementStore(path)


def study_store() -> StudyStore:
    global _study_store
    if _study_store is None:
        _study_store = StudyStore()
    return _study_store


def study_service() -> StudyService:
    return StudyService(
        store=study_store(),
        judgement_store=judgement_store(),
        data_dir=DATA_DIR,
        project_root=str(PROJECT_ROOT),
    )


def get_study_session_id(request: Request) -> str | None:
    return request.cookies.get(STUDY_SESSION_COOKIE)


def require_study_session(request: Request) -> tuple[str, dict]:
    session_id = get_study_session_id(request)
    if not session_id:
        raise HTTPException(status_code=401, detail="Study session required")
    try:
        payload = study_service().restore_session(session_id)
    except KeyError:
        raise HTTPException(status_code=401, detail="Study session expired or invalid") from None
    return session_id, payload


def reject_if_study_mode() -> None:
    if study_mode_enabled():
        raise HTTPException(status_code=404, detail="Not found")


def require_marking_access(request: Request, marking_session_id: str) -> str:
    """Return the owning participant_id when the session is study-scoped."""
    owner = study_store().get_marking_session_participant_id(marking_session_id)
    if owner is None:
        if study_mode_enabled():
            raise HTTPException(
                status_code=404,
                detail=f"Marking session not found: {marking_session_id}",
            )
        return ""
    _, payload = require_study_session(request)
    participant_id = payload["participant"]["participant_id"]
    if participant_id != owner:
        raise HTTPException(
            status_code=403,
            detail="Marking session does not belong to this participant",
        )
    return participant_id


def require_trial_access(request: Request, trial_id: str) -> dict:
    _, session = require_study_session(request)
    participant_id = session["participant"]["participant_id"]
    try:
        return study_service().get_trial(participant_id, trial_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Trial not found: {trial_id}") from None
