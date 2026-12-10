"""Study session, question selection, and trial endpoints."""

from __future__ import annotations

import os

import time

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator

from app.dependencies import (
    STUDY_SESSION_COOKIE,
    get_study_session_id,
    require_study_session,
    study_service,
)
from app.study.security import (
    clear_login_failures,
    client_key_for_request,
    login_delay_seconds,
    min_study_token_length,
    record_failed_login,
    study_session_cookie_max_age,
)

router = APIRouter(prefix="/study", tags=["study"])


def _cross_site_cookies_enabled() -> bool:
    return os.getenv("VEA_CROSS_SITE_COOKIES", "0") == "1"


def _apply_study_session_cookie(response: Response, session_id: str) -> None:
    cross_site = _cross_site_cookies_enabled()
    response.set_cookie(
        key=STUDY_SESSION_COOKIE,
        value=session_id,
        httponly=True,
        secure=cross_site,
        samesite="none" if cross_site else "lax",
        max_age=study_session_cookie_max_age(),
        path="/",
    )


def _clear_study_session_cookie(response: Response) -> None:
    cross_site = _cross_site_cookies_enabled()
    response.delete_cookie(
        key=STUDY_SESSION_COOKIE,
        httponly=True,
        secure=cross_site,
        samesite="none" if cross_site else "lax",
        path="/",
    )


class StudySessionRequest(BaseModel):
    token: str = Field(min_length=8)

    @field_validator("token")
    @classmethod
    def validate_token_length(cls, value: str) -> str:
        cleaned = value.strip()
        minimum = min_study_token_length()
        if len(cleaned) < minimum:
            raise ValueError(f"Token must be at least {minimum} characters")
        return cleaned


class SubmitFinalMarkRequest(BaseModel):
    final_mark: int = Field(ge=0)


class CompleteWalkthroughRequest(BaseModel):
    marking_session_id: str = Field(min_length=1)
    final_mark: int = Field(ge=0)


class QuestionnaireWriteRequest(BaseModel):
    answers: dict
    updated_at: str | None = None


@router.post("/session")
def create_study_session(body: StudySessionRequest, request: Request, response: Response) -> dict:
    client_key = client_key_for_request(
        host=request.client.host if request.client else None,
        client=request.headers.get("x-forwarded-for"),
    )
    delay = login_delay_seconds(client_key)
    if delay:
        time.sleep(delay)
    try:
        payload = study_service().authenticate_token(body.token)
    except ValueError as exc:
        record_failed_login(client_key)
        raise HTTPException(status_code=401, detail=str(exc)) from None
    clear_login_failures(client_key)
    _apply_study_session_cookie(response, payload["session_id"])
    return payload


@router.post("/logout")
def logout_study_session(request: Request, response: Response) -> dict:
    session_id = get_study_session_id(request)
    if session_id:
        study_service().logout_study_session(session_id)
    _clear_study_session_cookie(response)
    return {"ok": True}


@router.get("/session")
def get_study_session(request: Request) -> dict:
    _, payload = require_study_session(request)
    return payload


@router.get("/questions")
def list_study_questions(request: Request) -> dict:
    _, payload = require_study_session(request)
    participant_id = payload["participant"]["participant_id"]
    return study_service().list_questions(participant_id)


@router.post("/walkthrough/start")
def start_walkthrough(request: Request) -> dict:
    _, payload = require_study_session(request)
    participant_id = payload["participant"]["participant_id"]
    try:
        return study_service().start_walkthrough(participant_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Participant not found") from None
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.post("/walkthrough/complete")
def complete_walkthrough(body: CompleteWalkthroughRequest, request: Request) -> dict:
    _, payload = require_study_session(request)
    participant_id = payload["participant"]["participant_id"]
    try:
        return study_service().complete_walkthrough(
            participant_id,
            body.marking_session_id,
            body.final_mark,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Participant not found") from None
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.post("/baseline-walkthrough/start")
def start_baseline_walkthrough(request: Request) -> dict:
    _, payload = require_study_session(request)
    participant_id = payload["participant"]["participant_id"]
    try:
        return study_service().start_baseline_walkthrough(participant_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Participant not found") from None
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None


@router.post("/baseline-walkthrough/complete")
def complete_baseline_walkthrough(body: CompleteWalkthroughRequest, request: Request) -> dict:
    _, payload = require_study_session(request)
    participant_id = payload["participant"]["participant_id"]
    try:
        return study_service().complete_baseline_walkthrough(
            participant_id,
            body.marking_session_id,
            body.final_mark,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Participant not found") from None
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


def _questionnaire_error(exc: ValueError) -> HTTPException:
    message = str(exc)
    if "already submitted" in message or "updated elsewhere" in message:
        return HTTPException(status_code=409, detail=message)
    return HTTPException(status_code=422, detail=message)


@router.get("/questionnaires/{key}/{scope}")
def get_questionnaire(key: str, scope: str, request: Request) -> dict:
    _, payload = require_study_session(request)
    participant_id = payload["participant"]["participant_id"]
    try:
        return study_service().get_questionnaire(participant_id, key, scope)
    except KeyError:
        raise HTTPException(status_code=404, detail="Participant not found") from None
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None


@router.put("/questionnaires/{key}/{scope}")
def save_questionnaire(key: str, scope: str, body: QuestionnaireWriteRequest, request: Request) -> dict:
    _, payload = require_study_session(request)
    participant_id = payload["participant"]["participant_id"]
    try:
        return study_service().save_questionnaire_draft(
            participant_id, key, scope, body.answers, body.updated_at
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Participant not found") from None
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise _questionnaire_error(exc) from None


@router.post("/questionnaires/{key}/{scope}/submit")
def submit_questionnaire(key: str, scope: str, body: QuestionnaireWriteRequest, request: Request) -> dict:
    _, payload = require_study_session(request)
    participant_id = payload["participant"]["participant_id"]
    try:
        return study_service().submit_questionnaire(
            participant_id, key, scope, body.answers, body.updated_at
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Participant not found") from None
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise _questionnaire_error(exc) from None


@router.post("/questions/{assessment_id}/next-trial")
def start_question_trial(assessment_id: str, request: Request) -> dict:
    _, payload = require_study_session(request)
    participant_id = payload["participant"]["participant_id"]
    try:
        return study_service().start_question(participant_id, assessment_id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@router.get("/trials/{trial_id}")
def get_trial(trial_id: str, request: Request) -> dict:
    _, payload = require_study_session(request)
    participant_id = payload["participant"]["participant_id"]
    try:
        return study_service().get_trial(participant_id, trial_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Trial not found: {trial_id}") from None
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.post("/trials/{trial_id}/submit")
def submit_trial(trial_id: str, body: SubmitFinalMarkRequest, request: Request) -> dict:
    _, payload = require_study_session(request)
    participant_id = payload["participant"]["participant_id"]
    try:
        return study_service().submit_final_mark(participant_id, trial_id, body.final_mark)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Trial not found: {trial_id}") from None
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
