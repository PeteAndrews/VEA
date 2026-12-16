from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

from app.classifier import EvidenceRelationClassifier, JevEvidenceRelationClassifier
from app.conversation import (
    ConversationLLM,
    ConversationStore,
    PromptLoader,
    activate_conversation_context,
    delete_conversation_context,
    get_conversation_llm,
    launch_conversation,
    open_general_conversation_context,
    public_conversation,
    send_conversation_message,
    _find_interpretation_for_coding,
)
from app.graph_service import EdgeKindFilter, GraphService
from app.interpretation_store import (
    AIInterpretationStore,
    active_interpretations,
    active_level_interpretation,
    judgement_fingerprint,
    public_interpretation,
)
from app.interaction_recorder import (
    message_delta,
    record_interaction,
    recording_enabled,
)
from app.intervention import run_evidence_check, update_interpretation_status
from app.classifier import load_env_file
from app.level_classifier import (
    FakeLevelJudgementClassifier,
    LLMLevelJudgementClassifier,
    LevelJudgementClassifier,
)
from app.level_judgement import run_level_check, update_level_interpretation_status
from app.judgement import (
    JudgementStore,
    create_coding,
    judgement_view,
    level_context_view,
    remove_coding,
    set_tentative_level,
    update_coding,
)
from app.responses import load_response
from app.stages import resolve_stage
from app.views import (
    assessment_summary,
    candidate_detail_view,
    candidates_list_view,
    dev_responses_list,
    indicative_content_view,
    levels_view,
    list_assessment_ids,
    question_view,
    candidate_view,
    candidate_aliases,
    resolve_response_id,
    _artifact_version_for_assessment,
    _list_response_ids_for_assessment,
)

from app.paths import DATA_DIR as _DATA_DIR_PATH

DATA_DIR = str(_DATA_DIR_PATH)
RESPONSES_DIR = Path(DATA_DIR) / "responses"
JUDGEMENTS_DIR = Path(os.getenv("VEA_JUDGEMENTS_DIR", str(Path(DATA_DIR) / "judgements")))
AI_INTERPRETATIONS_DIR = Path(
    os.getenv("VEA_AI_INTERPRETATIONS_DIR", str(Path(DATA_DIR) / "ai_interpretations"))
)
CONVERSATIONS_DIR = Path(
    os.getenv("VEA_CONVERSATIONS_DIR", str(Path(DATA_DIR) / "conversations"))
)
DEFAULT_ASSESSMENT_ID = os.getenv("VEA_ASSESSMENT_ID", "C-JUN25-8464C1H-02_3")
_evidence_classifier_instance: EvidenceRelationClassifier | None = None
_level_classifier_instance: LevelJudgementClassifier | None = None
_conversation_llm_instance: ConversationLLM | None = None
_prompt_loader_instance: PromptLoader | None = None

_app_log = logging.getLogger("app")
if not _app_log.handlers:
    _app_log.setLevel(getattr(logging, os.getenv("VEA_LOG_LEVEL", "INFO").upper(), logging.INFO))
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    _app_log.addHandler(_handler)

from app.dependencies import reject_if_study_mode, require_marking_access
from app.routes.study import router as study_router


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    from app.classifier import load_env_file
    from app.db import check_schema, close_pool

    load_env_file()
    check_schema()
    yield
    close_pool()


app = FastAPI(title="VEA Graph API", lifespan=_lifespan)
app.include_router(study_router)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5174",
        "https://agreeable-mushroom-090b69d03.5.azurestaticapps.net",
    ],
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=True,
)


@lru_cache(maxsize=8)
def _graph_service(assessment_id: str) -> GraphService:
    if assessment_id not in list_assessment_ids(DATA_DIR):
        raise KeyError(assessment_id)
    return GraphService.from_data_dir(data_dir=DATA_DIR, assessment_id=assessment_id)


@lru_cache(maxsize=8)
def _evidence_pipeline(assessment_id: str):
    from app.evidence import EvidencePipeline

    return EvidencePipeline(data_dir=DATA_DIR, assessment_id=assessment_id)


def _judgement_store() -> JudgementStore:
    return JudgementStore(JUDGEMENTS_DIR)


def _ai_store() -> AIInterpretationStore:
    return AIInterpretationStore(AI_INTERPRETATIONS_DIR)


def _conversation_store() -> ConversationStore:
    return ConversationStore(CONVERSATIONS_DIR)


def _prompt_loader() -> PromptLoader:
    global _prompt_loader_instance
    if _prompt_loader_instance is None:
        _prompt_loader_instance = PromptLoader()
    return _prompt_loader_instance


def _conversation_llm() -> ConversationLLM:
    global _conversation_llm_instance
    if _conversation_llm_instance is None:
        _conversation_llm_instance = get_conversation_llm()
    return _conversation_llm_instance


def _evidence_classifier() -> EvidenceRelationClassifier:
    global _evidence_classifier_instance
    if _evidence_classifier_instance is None:
        _evidence_classifier_instance = JevEvidenceRelationClassifier()
    return _evidence_classifier_instance


def _level_classifier() -> LevelJudgementClassifier:
    global _level_classifier_instance
    if _level_classifier_instance is None:
        load_env_file()
        provider = (os.environ.get("LEVEL_JUDGEMENT_CLASSIFIER") or "llm").strip().lower()
        if provider == "fake":
            _level_classifier_instance = FakeLevelJudgementClassifier("ALIGNS")
        elif provider == "jev":
            from app.level_classifier import JevLevelJudgementClassifier

            _level_classifier_instance = JevLevelJudgementClassifier()
        else:
            _level_classifier_instance = LLMLevelJudgementClassifier()
    return _level_classifier_instance


def _require_assessment(assessment_id: str) -> GraphService:
    try:
        return _graph_service(assessment_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Assessment not found: {assessment_id}") from None


def _not_found(node_id: str) -> HTTPException:
    return HTTPException(status_code=404, detail=f"Node not found: {node_id}")


def _require_session(request: Request, marking_session_id: str) -> dict:
    require_marking_access(request, marking_session_id)
    try:
        return _judgement_store().get_session(marking_session_id)
    except KeyError:
        raise HTTPException(
            status_code=404,
            detail=f"Marking session not found: {marking_session_id}",
        ) from None


def _examiner_id(request: Request, marking_session_id: str) -> str:
    session = _require_session(request, marking_session_id)
    from app.dependencies import study_store

    owner = study_store().get_marking_session_participant_id(marking_session_id)
    return owner or session["examiner_id"]


def _load_judgement_context(
    request: Request,
    marking_session_id: str,
    assessment_id: str,
    candidate_id: str,
) -> tuple[GraphService, dict, dict, dict]:
    _require_session(request, marking_session_id)
    service = _require_assessment(assessment_id)
    try:
        response_id = resolve_response_id(DATA_DIR, assessment_id, candidate_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Candidate not found: {candidate_id}") from None
    try:
        record = load_response(
            response_id,
            responses_dir=RESPONSES_DIR,
            assessment_id=assessment_id,
            artifact_version=_artifact_version_for_assessment(DATA_DIR, assessment_id),
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Response not found: {response_id}") from None
    store = _judgement_store()
    state = store.load(marking_session_id, assessment_id, response_id)
    return service, record, state, store


def _recording_on() -> bool:
    load_env_file()
    return recording_enabled()


def _candidate_endpoint(
    method: str,
    marking_session_id: str,
    assessment_id: str,
    candidate_id: str,
    suffix: str,
) -> str:
    return (
        f"{method} /marking-sessions/{marking_session_id}/assessments/{assessment_id}"
        f"/candidates/{candidate_id}/{suffix}"
    )


def _record_call(
    kind: str,
    *,
    endpoint: str,
    request: dict,
    response: dict,
    marking_session_id: str,
    assessment_id: str,
    candidate_id: str,
    response_id: str,
    stage: str | None,
    state: dict,
    coding_id: str | None = None,
    new_message_ids: list[str] | None = None,
) -> None:
    if not _recording_on():
        return
    record_interaction(
        kind,
        endpoint=endpoint,
        request=request,
        response=response,
        context={
            "marking_session_id": marking_session_id,
            "assessment_id": assessment_id,
            "candidate_id": candidate_id,
            "response_id": response_id,
            "coding_id": coding_id,
            "stage": stage,
            "tentative_level": state.get("tentative_level"),
        },
        new_message_ids=new_message_ids,
    )


def _prior_messages(marking_session_id: str, response_id: str) -> list | None:
    if not _recording_on():
        return None
    messages = _conversation_store().load(marking_session_id, response_id).get("messages", [])
    return messages if isinstance(messages, list) else []


def _record_conversation_turn(
    kind: str,
    *,
    endpoint: str,
    request: dict,
    response: dict,
    prior_messages: list | None,
    marking_session_id: str,
    assessment_id: str,
    candidate_id: str,
    response_id: str,
    stage: str | None,
    state: dict,
    coding_id: str | None = None,
) -> None:
    if prior_messages is None:
        return
    new_ids, _citations = message_delta(prior_messages, response)
    _record_call(
        kind,
        endpoint=endpoint,
        request=request,
        response=response,
        marking_session_id=marking_session_id,
        assessment_id=assessment_id,
        candidate_id=candidate_id,
        response_id=response_id,
        stage=stage,
        state=state,
        coding_id=coding_id,
        new_message_ids=new_ids,
    )


def _mutate_judgement_view(
    store: JudgementStore,
    marking_session_id: str,
    assessment_id: str,
    response_id: str,
    mutator,
    graph_service: GraphService,
) -> dict:
    state = store.update(marking_session_id, assessment_id, response_id, mutator)
    return judgement_view(state, graph_service, DATA_DIR)


def _resolve_evidence(
    assessment_id: str,
    response_id: str,
    segment_id: str | None,
    start_char: int | None,
    end_char: int | None,
):
    try:
        return _evidence_pipeline(assessment_id).resolve_evidence(
            response_id=response_id,
            segment_id=segment_id,
            start_char=start_char,
            end_char=end_char,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Not found: {exc}") from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


class EvidenceSelector(BaseModel):
    segment_id: str | None = None
    start_char: int | None = None
    end_char: int | None = None

    @model_validator(mode="after")
    def validate_selector(self) -> EvidenceSelector:
        has_segment = self.segment_id is not None
        has_span = self.start_char is not None or self.end_char is not None
        if has_segment and has_span:
            raise ValueError("Provide either segment_id or start_char/end_char, not both")
        if not has_segment and (self.start_char is None or self.end_char is None):
            raise ValueError("Provide segment_id or both start_char and end_char")
        return self


class CandidatesRequest(EvidenceSelector):
    top_k: int = Field(default=5, ge=1, le=50)
    scope: Literal["criteria", "commentary", "question", "all"] = "criteria"


class ClassifyRequest(EvidenceSelector):
    response_id: str
    criterion_id: str
    save: bool = False


class ClassifyTopRequest(EvidenceSelector):
    response_id: str
    top_k: int = Field(default=3, ge=1, le=20)
    scope: Literal["criteria", "commentary", "question", "all"] = "criteria"
    save: bool = False


class CreateMarkingSessionRequest(BaseModel):
    examiner_id: str
    label: str | None = None


class CreateCodingRequest(BaseModel):
    start_char: int = Field(ge=0)
    end_char: int = Field(ge=1)
    text: str
    criterion_id: str
    relation: Literal["SUPPORTS", "PARTIALLY_SUPPORTS"] = "SUPPORTS"


class UpdateCodingRequest(BaseModel):
    criterion_id: str | None = None
    start_char: int | None = Field(default=None, ge=0)
    end_char: int | None = Field(default=None, ge=1)
    text: str | None = None
    relation: Literal["SUPPORTS", "PARTIALLY_SUPPORTS"] | None = None

    @model_validator(mode="after")
    def validate_update(self) -> UpdateCodingRequest:
        span_fields = [self.start_char, self.end_char, self.text]
        if any(value is not None for value in span_fields) and not all(
            value is not None for value in span_fields
        ):
            raise ValueError("Provide start_char, end_char, and text together")
        if (
            self.criterion_id is None
            and self.relation is None
            and not all(value is not None for value in span_fields)
        ):
            raise ValueError("Provide criterion_id and/or a complete span update")
        return self


class TentativeLevelRequest(BaseModel):
    level: int | None = None


class AiCheckRequest(BaseModel):
    stage: str | None = None
    last_action: str | None = None


class AiInterpretationStatusRequest(BaseModel):
    status: Literal["dismissed", "explore"]
    coding_id: str | None = None


class ConversationLaunchRequest(BaseModel):
    source: Literal["explore", "verify", "general", "explore_level", "verify_level"]
    coding_id: str | None = None
    interpretation_id: str | None = None
    stage: str | None = None
    last_action: str | None = None


class ConversationMessageRequest(BaseModel):
    content: str = Field(min_length=1, max_length=4000)


class ConversationActivateRequest(BaseModel):
    context_id: str = Field(min_length=1)


@app.get("/health")
def health():
    from app.db import schema_status

    service = _require_assessment(DEFAULT_ASSESSMENT_ID)
    summary = service.summary()
    database = schema_status()
    payload = {
        "status": "ok",
        "assessment_id": summary["assessment_id"],
        "node_count": summary["node_count"],
        "edge_count": summary["edge_count"],
        "jev_labels": summary["jev_labels"],
        "assessments": list_assessment_ids(DATA_DIR),
        "database": database,
    }
    if database["configured"] and not database["ok"]:
        payload["status"] = "unhealthy"
        return JSONResponse(payload, status_code=503)
    return payload


@app.get("/assessments")
def list_assessments() -> dict:
    items = []
    for assessment_id in list_assessment_ids(DATA_DIR):
        service = _graph_service(assessment_id)
        response_ids = _list_response_ids_for_assessment(RESPONSES_DIR, assessment_id)
        items.append(assessment_summary(service, DATA_DIR, response_ids))
    return {"assessments": items}


@app.get("/assessments/{assessment_id}")
def get_assessment(assessment_id: str) -> dict:
    service = _require_assessment(assessment_id)
    response_ids = _list_response_ids_for_assessment(
        RESPONSES_DIR,
        assessment_id,
    )
    overview = service.assessment_overview()
    summary = assessment_summary(service, DATA_DIR, response_ids)
    return {**overview, **summary}


@app.get("/assessments/{assessment_id}/question")
def get_assessment_question(assessment_id: str) -> dict:
    service = _require_assessment(assessment_id)
    return question_view(service, DATA_DIR)


@app.get("/assessments/{assessment_id}/levels")
def get_assessment_levels(assessment_id: str) -> dict:
    service = _require_assessment(assessment_id)
    return levels_view(service, DATA_DIR)


@app.get("/assessments/{assessment_id}/indicative-content")
def get_assessment_indicative_content(assessment_id: str) -> dict:
    service = _require_assessment(assessment_id)
    return indicative_content_view(service)


@app.get("/assessments/{assessment_id}/candidates")
def list_candidates(assessment_id: str) -> dict:
    _require_assessment(assessment_id)
    return {"candidates": candidates_list_view(DATA_DIR, assessment_id)}


@app.get("/assessments/{assessment_id}/candidates/{candidate_id}")
def get_candidate(assessment_id: str, candidate_id: str) -> dict:
    _require_assessment(assessment_id)
    try:
        return candidate_detail_view(DATA_DIR, assessment_id, candidate_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Candidate not found: {candidate_id}") from None


@app.post("/marking-sessions")
def post_marking_session(body: CreateMarkingSessionRequest) -> dict:
    reject_if_study_mode()
    session = _judgement_store().create_session(body.examiner_id, body.label)
    return session


@app.get("/marking-sessions/{marking_session_id}")
def get_marking_session(marking_session_id: str, request: Request) -> dict:
    return _require_session(request, marking_session_id)


@app.get(
    "/marking-sessions/{marking_session_id}/assessments/{assessment_id}/candidates/{candidate_id}/judgement"
)
def get_judgement(
    marking_session_id: str, assessment_id: str, candidate_id: str, request: Request
) -> dict:
    service, _record, state, _store = _load_judgement_context(
        request,
        marking_session_id,
        assessment_id,
        candidate_id,
    )
    return judgement_view(state, service, DATA_DIR)


def _require_study_marking_open(marking_session_id: str) -> None:
    from app.dependencies import study_service

    try:
        study_service().assert_trial_marking_open(marking_session_id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None


@app.post(
    "/marking-sessions/{marking_session_id}/assessments/{assessment_id}/candidates/{candidate_id}/judgement/codings"
)
def post_judgement_coding(
    marking_session_id: str,
    assessment_id: str,
    candidate_id: str,
    request: Request,
    body: CreateCodingRequest,
) -> dict:
    _require_study_marking_open(marking_session_id)
    examiner = _examiner_id(request, marking_session_id)
    service, record, _state, store = _load_judgement_context(
        request,
        marking_session_id,
        assessment_id,
        candidate_id,
    )
    response_id = record["response_id"]

    def mutator(state: dict) -> None:
        create_coding(
            state,
            record,
            service,
            start_char=body.start_char,
            end_char=body.end_char,
            text=body.text,
            criterion_id=body.criterion_id,
            examiner_id=examiner,
            relation=body.relation,
        )

    try:
        return _mutate_judgement_view(
            store, marking_session_id, assessment_id, response_id, mutator, service
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Criterion not found: {exc}") from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@app.patch(
    "/marking-sessions/{marking_session_id}/assessments/{assessment_id}/candidates/{candidate_id}/judgement/codings/{coding_id}"
)
def patch_judgement_coding(
    marking_session_id: str,
    assessment_id: str,
    candidate_id: str,
    coding_id: str,
    request: Request,
    body: UpdateCodingRequest,
) -> dict:
    _require_study_marking_open(marking_session_id)
    examiner = _examiner_id(request, marking_session_id)
    service, record, _state, store = _load_judgement_context(
        request,
        marking_session_id,
        assessment_id,
        candidate_id,
    )
    response_id = record["response_id"]

    def mutator(state: dict) -> None:
        update_coding(
            state,
            record,
            service,
            coding_id,
            criterion_id=body.criterion_id,
            start_char=body.start_char,
            end_char=body.end_char,
            text=body.text,
            examiner_id=examiner,
            relation=body.relation,
        )

    try:
        return _mutate_judgement_view(
            store, marking_session_id, assessment_id, response_id, mutator, service
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Coding not found: {coding_id}") from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@app.delete(
    "/marking-sessions/{marking_session_id}/assessments/{assessment_id}/candidates/{candidate_id}/judgement/codings/{coding_id}"
)
def delete_judgement_coding(
    marking_session_id: str,
    assessment_id: str,
    candidate_id: str,
    coding_id: str,
    request: Request,
) -> dict:
    _require_study_marking_open(marking_session_id)
    examiner = _examiner_id(request, marking_session_id)
    service, record, _state, store = _load_judgement_context(
        request,
        marking_session_id,
        assessment_id,
        candidate_id,
    )
    response_id = record["response_id"]

    def mutator(state: dict) -> None:
        remove_coding(state, coding_id, examiner_id=examiner)

    try:
        return _mutate_judgement_view(
            store, marking_session_id, assessment_id, response_id, mutator, service
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Coding not found: {coding_id}") from None


@app.put(
    "/marking-sessions/{marking_session_id}/assessments/{assessment_id}/candidates/{candidate_id}/judgement/tentative-level"
)
def put_tentative_level(
    marking_session_id: str,
    assessment_id: str,
    candidate_id: str,
    body: TentativeLevelRequest,
    request: Request,
) -> dict:
    _require_study_marking_open(marking_session_id)
    examiner = _examiner_id(request, marking_session_id)
    service, record, _state, store = _load_judgement_context(
        request,
        marking_session_id,
        assessment_id,
        candidate_id,
    )
    response_id = record["response_id"]
    levels = levels_view(service, DATA_DIR)["levels"]

    def mutator(state: dict) -> None:
        set_tentative_level(
            state,
            levels,
            body.level,
            examiner_id=examiner,
        )

    try:
        return _mutate_judgement_view(
            store, marking_session_id, assessment_id, response_id, mutator, service
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@app.get(
    "/marking-sessions/{marking_session_id}/assessments/{assessment_id}/candidates/{candidate_id}/ai-interpretations"
)
def list_ai_interpretations(
    marking_session_id: str,
    assessment_id: str,
    candidate_id: str,
    request: Request,
) -> dict:
    _require_session(request, marking_session_id)
    service, record, state, _store = _load_judgement_context(
        request,
        marking_session_id,
        assessment_id,
        candidate_id,
    )
    payload = _ai_store().load(marking_session_id, record["response_id"])
    interpretations = [
        public_interpretation(item)
        for item in active_interpretations(payload, state)
    ]
    level_interpretation = active_level_interpretation(payload, state)
    return {
        "marking_session_id": marking_session_id,
        "assessment_id": assessment_id,
        "interpretations": interpretations,
        "level_interpretation": (
            public_interpretation(level_interpretation) if level_interpretation else None
        ),
    }


@app.post(
    "/marking-sessions/{marking_session_id}/assessments/{assessment_id}/candidates/{candidate_id}/judgement/codings/{coding_id}/ai-check"
)
def post_ai_check(
    marking_session_id: str,
    assessment_id: str,
    candidate_id: str,
    coding_id: str,
    request: Request,
    body: AiCheckRequest,
) -> dict:
    _require_session(request, marking_session_id)
    service, record, state, _store = _load_judgement_context(
        request,
        marking_session_id,
        assessment_id,
        candidate_id,
    )
    stage, stage_source = resolve_stage(state, body.stage, body.last_action)
    try:
        interpretation = run_evidence_check(
            classifier=_evidence_classifier(),
            graph_service=service,
            record=record,
            judgement_state=state,
            coding_id=coding_id,
            stage=stage,
            stage_source=stage_source,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Coding not found: {coding_id}") from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    ai_store = _ai_store()

    def _add(payload: dict) -> dict:
        ai_store.add(payload, interpretation)
        return interpretation

    ai_store.update(marking_session_id, record["response_id"], _add)
    result = public_interpretation(interpretation)
    _record_call(
        "evidence_check",
        endpoint=_candidate_endpoint(
            "POST",
            marking_session_id,
            assessment_id,
            candidate_id,
            f"judgement/codings/{coding_id}/ai-check",
        ),
        request={
            "coding_id": coding_id,
            "stage": body.stage,
            "last_action": body.last_action,
        },
        response=result,
        marking_session_id=marking_session_id,
        assessment_id=assessment_id,
        candidate_id=candidate_id,
        response_id=record["response_id"],
        stage=stage,
        state=state,
        coding_id=coding_id,
    )
    return result


@app.post(
    "/marking-sessions/{marking_session_id}/assessments/{assessment_id}/candidates/{candidate_id}/judgement/tentative-level/ai-check"
)
def post_level_ai_check(
    marking_session_id: str,
    assessment_id: str,
    candidate_id: str,
    request: Request,
    body: AiCheckRequest,
) -> dict:
    _require_session(request, marking_session_id)
    service, record, state, _store = _load_judgement_context(
        request,
        marking_session_id,
        assessment_id,
        candidate_id,
    )
    if state.get("tentative_level") is None:
        raise HTTPException(status_code=422, detail="Tentative level must be set before level check.")
    stage, stage_source = resolve_stage(state, body.stage, body.last_action)
    ai_store = _ai_store()
    payload = ai_store.load(marking_session_id, record["response_id"])
    try:
        interpretation = run_level_check(
            classifier=_level_classifier(),
            evidence_classifier=_evidence_classifier(),
            graph_service=service,
            record=record,
            judgement_state=state,
            ai_payload=payload,
            data_dir=str(DATA_DIR),
            stage=stage,
            stage_source=stage_source,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    _fresh_service, _fresh_record, fresh_state, _fresh_store = _load_judgement_context(
        request,
        marking_session_id,
        assessment_id,
        candidate_id,
    )
    fresh_payload = ai_store.load(marking_session_id, record["response_id"])
    if judgement_fingerprint(fresh_state, fresh_payload, data_dir=DATA_DIR) != interpretation.get(
        "judgement_fingerprint"
    ):
        return {"stale": True, "level": interpretation.get("level")}

    def _add_level(stored: dict) -> dict:
        if interpretation.get("status") != "error":
            ai_store.add_level(stored, interpretation)
        else:
            stored.setdefault("level_interpretations", []).append(interpretation)
        return interpretation

    ai_store.update(marking_session_id, record["response_id"], _add_level)
    result = public_interpretation(interpretation)
    _record_call(
        "level_check",
        endpoint=_candidate_endpoint(
            "POST",
            marking_session_id,
            assessment_id,
            candidate_id,
            "judgement/tentative-level/ai-check",
        ),
        request={"stage": body.stage, "last_action": body.last_action},
        response=result,
        marking_session_id=marking_session_id,
        assessment_id=assessment_id,
        candidate_id=candidate_id,
        response_id=record["response_id"],
        stage=stage,
        state=state,
    )
    return result


@app.patch(
    "/marking-sessions/{marking_session_id}/assessments/{assessment_id}/candidates/{candidate_id}/ai-interpretations/{ai_id}"
)
def patch_ai_interpretation(
    marking_session_id: str,
    assessment_id: str,
    candidate_id: str,
    ai_id: str,
    request: Request,
    body: AiInterpretationStatusRequest,
) -> dict:
    _require_session(request, marking_session_id)
    _service, record, state, _store = _load_judgement_context(
        request,
        marking_session_id,
        assessment_id,
        candidate_id,
    )
    ai_store = _ai_store()

    def _set_status(payload: dict) -> dict:
        try:
            return update_interpretation_status(
                payload,
                ai_id,
                body.status,
                state,
                coding_id=body.coding_id,
            )
        except KeyError:
            return update_level_interpretation_status(
                payload,
                ai_id,
                body.status,
                state,
            )

    try:
        interpretation = ai_store.update(marking_session_id, record["response_id"], _set_status)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Interpretation not found: {ai_id}") from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return public_interpretation(interpretation)


@app.get(
    "/marking-sessions/{marking_session_id}/assessments/{assessment_id}/candidates/{candidate_id}/conversation"
)
def get_conversation(
    marking_session_id: str,
    assessment_id: str,
    candidate_id: str,
    request: Request,
) -> dict:
    _require_session(request, marking_session_id)
    _service, record, _state, _store = _load_judgement_context(
        request,
        marking_session_id,
        assessment_id,
        candidate_id,
    )
    payload = _conversation_store().load(marking_session_id, record["response_id"])
    payload["assessment_id"] = assessment_id
    return public_conversation(payload)


@app.post(
    "/marking-sessions/{marking_session_id}/assessments/{assessment_id}/candidates/{candidate_id}/conversation/launch"
)
def post_conversation_launch(
    marking_session_id: str,
    assessment_id: str,
    candidate_id: str,
    request: Request,
    body: ConversationLaunchRequest,
) -> dict:
    _require_session(request, marking_session_id)
    service, record, state, _store = _load_judgement_context(
        request,
        marking_session_id,
        assessment_id,
        candidate_id,
    )
    interpretation = None
    ai_store = None
    ai_payload = None
    if body.source in {"explore_level", "verify_level"}:
        ai_store = _ai_store()
        ai_payload = ai_store.load(marking_session_id, record["response_id"])
        if body.interpretation_id:
            interpretation = next(
                (
                    item
                    for item in ai_payload.get("level_interpretations", [])
                    if item.get("id") == body.interpretation_id
                ),
                None,
            )
        else:
            interpretation = active_level_interpretation(ai_payload, state)
        if interpretation is None:
            raise HTTPException(
                status_code=422,
                detail="No level AI interpretation available. Run the level check first.",
            )
        if interpretation.get("status") == "error" or interpretation.get("verdict") is None:
            reason = interpretation.get("error") or "The level check did not complete successfully."
            raise HTTPException(
                status_code=422,
                detail=f"Level AI interpretation is unavailable for conversation. {reason}",
            )
    elif body.source != "general":
        if not body.coding_id:
            raise HTTPException(status_code=422, detail="coding_id is required for explore/verify launch.")
        from app.interpretation_store import resolve_evidence_interpretation

        ai_store = _ai_store()
        ai_payload = ai_store.load(marking_session_id, record["response_id"])

        try:
            interpretation = resolve_evidence_interpretation(
                ai_payload,
                ai_id=body.interpretation_id,
                coding_id=body.coding_id,
            )
        except KeyError:
            interpretation = None

        if interpretation is None:
            raise HTTPException(
                status_code=422,
                detail="No AI interpretation available for this coding. Run the evidence check first.",
            )
        if interpretation.get("coding_id") != body.coding_id:
            raise HTTPException(status_code=422, detail="Interpretation does not match coding.")
        if interpretation.get("status") == "error" or interpretation.get("jev") is None:
            raise HTTPException(
                status_code=422,
                detail="AI interpretation is unavailable for conversation.",
            )

    if body.source == "explore":
        requested_id = interpretation["id"]

        def _mark_explore(payload: dict) -> dict:
            return update_interpretation_status(
                payload,
                requested_id,
                "explore",
                state,
                coding_id=body.coding_id,
            )

        try:
            interpretation = ai_store.update(
                marking_session_id,
                record["response_id"],
                _mark_explore,
            )
        except KeyError:
            raise HTTPException(
                status_code=404,
                detail=f"Interpretation not found: {requested_id}",
            ) from None
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
    elif body.source == "explore_level":
        level_interp_id = interpretation["id"]

        def _mark_explore_level(payload: dict) -> dict:
            return update_level_interpretation_status(
                payload,
                level_interp_id,
                "explore",
                state,
            )

        try:
            interpretation = ai_store.update(
                marking_session_id,
                record["response_id"],
                _mark_explore_level,
            )
        except KeyError:
            raise HTTPException(
                status_code=404,
                detail=f"Interpretation not found: {level_interp_id}",
            ) from None
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

    stage, stage_source = resolve_stage(state, body.stage, body.last_action)
    pipeline = _evidence_pipeline(assessment_id)
    retrieval_service = pipeline.retrieval_for_response(record["response_id"])
    prior_messages = _prior_messages(marking_session_id, record["response_id"])
    try:
        result = launch_conversation(
            conversation_store=_conversation_store(),
            llm=_conversation_llm(),
            prompt_loader=_prompt_loader(),
            graph_service=service,
            record=record,
            judgement_state=state,
            assessment_id=assessment_id,
            source=body.source,
            coding_id=body.coding_id,
            interpretation=interpretation,
            stage=stage,
            stage_source=stage_source,
            data_dir=str(DATA_DIR),
            classifier=_evidence_classifier(),
            retrieval_service=retrieval_service,
        )
    except KeyError:
        detail = f"Coding not found: {body.coding_id}" if body.coding_id else "Conversation launch failed."
        raise HTTPException(status_code=404, detail=detail) from None
    except FileNotFoundError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None
    _record_conversation_turn(
        "conversation_launch",
        endpoint=_candidate_endpoint(
            "POST",
            marking_session_id,
            assessment_id,
            candidate_id,
            "conversation/launch",
        ),
        request=body.model_dump(),
        response=result,
        prior_messages=prior_messages,
        marking_session_id=marking_session_id,
        assessment_id=assessment_id,
        candidate_id=candidate_id,
        response_id=record["response_id"],
        stage=stage,
        state=state,
        coding_id=body.coding_id,
    )
    return result


@app.post(
    "/marking-sessions/{marking_session_id}/assessments/{assessment_id}/candidates/{candidate_id}/conversation/active"
)
def post_conversation_active(
    marking_session_id: str,
    assessment_id: str,
    candidate_id: str,
    request: Request,
    body: ConversationActivateRequest,
) -> dict:
    _require_session(request, marking_session_id)
    _service, record, _state, _store = _load_judgement_context(
        request,
        marking_session_id,
        assessment_id,
        candidate_id,
    )
    try:
        return activate_conversation_context(
            conversation_store=_conversation_store(),
            marking_session_id=marking_session_id,
            response_id=record["response_id"],
            context_id=body.context_id,
            assessment_id=assessment_id,
        )
    except KeyError:
        raise HTTPException(
            status_code=404,
            detail=f"Context not found: {body.context_id}",
        ) from None


@app.post(
    "/marking-sessions/{marking_session_id}/assessments/{assessment_id}/candidates/{candidate_id}/conversation/contexts"
)
def post_conversation_context(
    marking_session_id: str,
    assessment_id: str,
    candidate_id: str,
    request: Request,
) -> dict:
    _require_session(request, marking_session_id)
    service, record, state, _store = _load_judgement_context(
        request,
        marking_session_id,
        assessment_id,
        candidate_id,
    )
    stage, stage_source = resolve_stage(state, None, None)
    try:
        return open_general_conversation_context(
            conversation_store=_conversation_store(),
            graph_service=service,
            record=record,
            judgement_state=state,
            assessment_id=assessment_id,
            stage=stage,
            stage_source=stage_source,
            data_dir=str(DATA_DIR),
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None


@app.delete(
    "/marking-sessions/{marking_session_id}/assessments/{assessment_id}/candidates/{candidate_id}/conversation/contexts/{context_id}"
)
def delete_conversation_context_route(
    marking_session_id: str,
    assessment_id: str,
    candidate_id: str,
    context_id: str,
    request: Request,
) -> dict:
    _require_session(request, marking_session_id)
    _service, record, _state, _store = _load_judgement_context(
        request,
        marking_session_id,
        assessment_id,
        candidate_id,
    )
    try:
        return delete_conversation_context(
            conversation_store=_conversation_store(),
            marking_session_id=marking_session_id,
            response_id=record["response_id"],
            context_id=context_id,
            assessment_id=assessment_id,
        )
    except KeyError:
        raise HTTPException(
            status_code=404,
            detail=f"Context not found: {context_id}",
        ) from None


@app.post(
    "/marking-sessions/{marking_session_id}/assessments/{assessment_id}/candidates/{candidate_id}/conversation/messages"
)
def post_conversation_message(
    marking_session_id: str,
    assessment_id: str,
    candidate_id: str,
    request: Request,
    body: ConversationMessageRequest,
) -> dict:
    _require_session(request, marking_session_id)
    service, record, state, _store = _load_judgement_context(
        request,
        marking_session_id,
        assessment_id,
        candidate_id,
    )
    pipeline = _evidence_pipeline(assessment_id)
    retrieval_service = pipeline.retrieval_for_response(record["response_id"])
    prior_messages = _prior_messages(marking_session_id, record["response_id"])
    try:
        result = send_conversation_message(
            conversation_store=_conversation_store(),
            llm=_conversation_llm(),
            prompt_loader=_prompt_loader(),
            marking_session_id=marking_session_id,
            response_id=record["response_id"],
            content=body.content.strip(),
            graph_service=service,
            record=record,
            judgement_state=state,
            classifier=_evidence_classifier(),
            retrieval_service=retrieval_service,
            assessment_id=assessment_id,
            data_dir=str(DATA_DIR),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except FileNotFoundError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None
    message_stage = None
    if prior_messages is not None:
        message_stage, _stage_source = resolve_stage(state, None, None)
    _record_conversation_turn(
        "conversation_message",
        endpoint=_candidate_endpoint(
            "POST",
            marking_session_id,
            assessment_id,
            candidate_id,
            "conversation/messages",
        ),
        request={"content": body.content.strip()},
        response=result,
        prior_messages=prior_messages,
        marking_session_id=marking_session_id,
        assessment_id=assessment_id,
        candidate_id=candidate_id,
        response_id=record["response_id"],
        stage=message_stage,
        state=state,
    )
    return result


@app.get("/assessments/{assessment_id}/levels/{level}/context")
def get_level_context(
    assessment_id: str,
    level: int,
    request: Request,
    marking_session_id: str | None = Query(default=None),
    candidate_id: str | None = Query(default=None),
) -> dict:
    service = _require_assessment(assessment_id)
    state = None
    if marking_session_id is not None and candidate_id is not None:
        _require_session(request, marking_session_id)
        try:
            response_id = resolve_response_id(DATA_DIR, assessment_id, candidate_id)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Candidate not found: {candidate_id}") from None
        state = _judgement_store().load(marking_session_id, assessment_id, response_id)
    try:
        return level_context_view(service, DATA_DIR, level, state=state)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@app.get("/responses")
def list_responses(assessment_id: str | None = Query(default=None)) -> dict:
    aid = assessment_id or DEFAULT_ASSESSMENT_ID
    _require_assessment(aid)
    if assessment_id:
        return {"assessment_id": aid, "responses": dev_responses_list(DATA_DIR, aid)}
    pipeline = _evidence_pipeline(DEFAULT_ASSESSMENT_ID)
    return pipeline.list_responses()


@app.get("/responses/{response_id}")
def get_response(response_id: str) -> dict:
    try:
        record = load_response(response_id, responses_dir=RESPONSES_DIR)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Response not found: {response_id}") from None
    assessment_id = record["assessment_id"]
    response_ids = _list_response_ids_for_assessment(
        RESPONSES_DIR,
        assessment_id,
    )
    aliases = candidate_aliases(response_ids)
    candidate_id = aliases.get(response_id)
    if candidate_id is None:
        raise HTTPException(status_code=404, detail=f"Response not found: {response_id}")
    return candidate_view(record, candidate_id, include_dev=True)


@app.post("/responses/{response_id}/candidates")
def post_candidates(response_id: str, body: CandidatesRequest) -> dict:
    reject_if_study_mode()
    try:
        record = load_response(response_id, responses_dir=RESPONSES_DIR)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Response not found: {response_id}") from None
    assessment_id = record["assessment_id"]
    evidence = _resolve_evidence(assessment_id, response_id, body.segment_id, body.start_char, body.end_char)
    try:
        return _evidence_pipeline(assessment_id).candidates(evidence, top_k=body.top_k, scope=body.scope)
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None


@app.get("/criteria/{criterion_id}/context")
def get_criterion_context(criterion_id: str) -> dict:
    try:
        return _evidence_pipeline(DEFAULT_ASSESSMENT_ID).criterion_context(criterion_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Criterion not found: {criterion_id}") from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@app.post("/classify")
def post_classify(body: ClassifyRequest) -> dict:
    reject_if_study_mode()
    try:
        record = load_response(body.response_id, responses_dir=RESPONSES_DIR)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Response not found: {body.response_id}") from None
    evidence = _resolve_evidence(
        record["assessment_id"],
        body.response_id,
        body.segment_id,
        body.start_char,
        body.end_char,
    )
    try:
        return _evidence_pipeline(record["assessment_id"]).classify(
            evidence, body.criterion_id, save=body.save
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Not found: {exc}") from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None


@app.post("/classify-top")
def post_classify_top(body: ClassifyTopRequest) -> dict:
    reject_if_study_mode()
    try:
        record = load_response(body.response_id, responses_dir=RESPONSES_DIR)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Response not found: {body.response_id}") from None
    evidence = _resolve_evidence(
        record["assessment_id"],
        body.response_id,
        body.segment_id,
        body.start_char,
        body.end_char,
    )
    try:
        return _evidence_pipeline(record["assessment_id"]).classify_top(
            evidence,
            top_k=body.top_k,
            scope=body.scope,
            save=body.save,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Not found: {exc}") from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None


@app.get("/responses/{response_id}/hypotheses")
def get_hypotheses(response_id: str) -> dict:
    reject_if_study_mode()
    try:
        record = load_response(response_id, responses_dir=RESPONSES_DIR)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Response not found: {response_id}") from None
    return _evidence_pipeline(record["assessment_id"]).list_hypotheses(response_id)


@app.get("/graph/nodes/{node_id}")
def get_node(node_id: str) -> dict:
    reject_if_study_mode()
    service = _require_assessment(DEFAULT_ASSESSMENT_ID)
    try:
        return service.get_node(node_id)
    except KeyError:
        raise _not_found(node_id) from None


@app.get("/graph/nodes/{node_id}/neighbors")
def get_neighbors(
    node_id: str,
    relation: str | None = Query(default=None),
    kind: EdgeKindFilter = Query(default="all"),
) -> dict:
    reject_if_study_mode()
    service = _require_assessment(DEFAULT_ASSESSMENT_ID)
    try:
        return {"node_id": node_id, "neighbors": service.get_neighbors(node_id, relation=relation, kind=kind)}
    except KeyError:
        raise _not_found(node_id) from None


@app.get("/graph/nodes/{node_id}/context")
def get_context(
    node_id: str,
    include_structural: bool = Query(default=False),
) -> dict:
    reject_if_study_mode()
    service = _require_assessment(DEFAULT_ASSESSMENT_ID)
    try:
        return service.get_context(node_id, include_structural=include_structural)
    except KeyError:
        raise _not_found(node_id) from None


@app.get("/graph/path")
def find_path(
    source: str = Query(...),
    target: str = Query(...),
    relation: str | None = Query(default=None),
    kind: EdgeKindFilter = Query(default="all"),
) -> dict:
    reject_if_study_mode()
    service = _require_assessment(DEFAULT_ASSESSMENT_ID)
    try:
        path = service.find_path(source, target, relation=relation, kind=kind)
    except KeyError as exc:
        raise _not_found(str(exc)) from None
    return {"source": source, "target": target, "path": path}
