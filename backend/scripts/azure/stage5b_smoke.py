#!/usr/bin/env python3
"""Stage 5B smoke against vea_dev as vea_app. No App Service setting changes.

Creates only participant ids starting with STAGE5B-. Prompts for the password;
does not write it to disk or logs. Tokens are generated in memory and never printed.

Run from a /tmp copy of this backend (see docs/stage-5b.md). Point VEA_DATA_DIR
at the existing App Service data directory (read-only materials).
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import secrets
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
PREFIX = "STAGE5B-"


@dataclass
class SmokeContext:
    participant_id: str
    token: str
    marking_session_id: str
    assessment_id: str
    candidate_id: str
    criterion_id: str
    response_id: str
    snippet_start: int
    snippet_end: int
    snippet_text: str


def _refuse_non_dev(database: str) -> None:
    if database != "vea_dev":
        raise SystemExit("This smoke is limited to database vea_dev")


def _connect_url(host: str, port: int, user: str, password: str, database: str) -> str:
    import psycopg.conninfo

    return psycopg.conninfo.make_conninfo(
        host=host,
        port=port,
        user=user,
        password=password,
        dbname=database,
        sslmode="require",
    )


def _prepare_env(url: str, data_dir: Path) -> None:
    for key in list(os.environ):
        if key.startswith("VEA_") and key not in {"VEA_DATA_DIR", "VEA_EMBED_DEVICE"}:
            os.environ.pop(key, None)
    os.environ["VEA_DATABASE_URL"] = url
    os.environ.pop("VEA_ADMIN_DATABASE_URL", None)
    os.environ["VEA_DATA_DIR"] = str(data_dir)
    os.environ["VEA_RECORD_INTERACTIONS"] = "1"
    os.environ["VEA_STUDY_MODE"] = "0"
    os.environ["LEVEL_JUDGEMENT_CLASSIFIER"] = "fake"
    os.environ["LLM_PROVIDER"] = "fake"


def _pick_assessment_materials(data_dir: Path) -> tuple[str, str, str, str, int, int, str]:
    from app.assessment_registry import AssessmentRegistry
    from app.graph import is_codable_criterion
    from app.graph_service import GraphService
    from app.responses import load_response
    from app.views import _artifact_version_for_assessment, candidates_list_view, resolve_response_id

    registry = AssessmentRegistry(data_dir).load()
    assessments = registry.get("assessments") or {}
    if not assessments:
        raise SystemExit("registry has no assessments")
    assessment_id = sorted(assessments)[0]
    candidates = candidates_list_view(data_dir, assessment_id)
    if not candidates:
        raise SystemExit(f"no candidates for {assessment_id}")
    candidate_id = candidates[0]["candidate_id"]
    response_id = resolve_response_id(str(data_dir), assessment_id, candidate_id)
    artifact_version = _artifact_version_for_assessment(data_dir, assessment_id)
    record = load_response(
        response_id,
        responses_dir=data_dir / "responses",
        assessment_id=assessment_id,
        artifact_version=artifact_version,
    )
    text = record.get("text") or ""
    if len(text) < 2:
        raise SystemExit("candidate response text too short for coding probe")
    start, end = 0, min(24, len(text))
    snippet = text[start:end]
    graph = GraphService.from_data_dir(data_dir, assessment_id)
    criterion_id = ""
    for node_id, node in graph.graph.nodes.items():
        if is_codable_criterion(node.get("segment_type")):
            criterion_id = node_id
            break
    if not criterion_id:
        raise SystemExit(f"no codable criterion in graph for {assessment_id}")
    return assessment_id, candidate_id, response_id, criterion_id, start, end, snippet


def provision(data_dir: Path) -> SmokeContext:
    from app.db import check_schema, close_pool
    from app.judgement import JudgementStore
    from app.study.store import StudyStore, hash_token

    status = check_schema()
    print(f"  schema: {status}")
    if not status.get("ok"):
        close_pool()
        raise SystemExit("schema check failed")

    assessment_id, candidate_id, response_id, criterion_id, start, end, snippet = (
        _pick_assessment_materials(data_dir)
    )
    participant_id = f"{PREFIX}{uuid.uuid4().hex[:8]}"
    token = secrets.token_urlsafe(32)
    store = StudyStore()
    store.upsert_participant(
        participant_id=participant_id,
        study_id="stage5b-smoke",
        token_digest=hash_token(token),
        condition="within",
        subject="biology",
        experience="within_subjects",
    )
    marking = JudgementStore().create_session(
        participant_id,
        label="stage5b",
        participant_id=participant_id,
    )
    close_pool()
    print(f"  participant: {participant_id}")
    print(f"  marking_session: {marking['marking_session_id']}")
    print(f"  assessment: {assessment_id} candidate: {candidate_id}")
    return SmokeContext(
        participant_id=participant_id,
        token=token,
        marking_session_id=marking["marking_session_id"],
        assessment_id=assessment_id,
        candidate_id=candidate_id,
        criterion_id=criterion_id,
        response_id=response_id,
        snippet_start=start,
        snippet_end=end,
        snippet_text=snippet,
    )


def check_materials(data_dir: Path) -> None:
    registry = data_dir / "registry.json"
    if not registry.is_file():
        raise SystemExit(f"missing {registry} (assessment registry)")
    payload = json.loads(registry.read_text(encoding="utf-8"))
    assessments = payload.get("assessments") or payload.get("items") or payload
    print(f"  registry: {registry} ({type(assessments).__name__})")
    embeddings = list(data_dir.glob("artifacts/*/*/embeddings.pt"))
    graphs = list(data_dir.glob("artifacts/*/*/graph.pt"))
    print(f"  embeddings.pt files: {len(embeddings)}")
    print(f"  graph.pt files: {len(graphs)}")
    if not embeddings:
        raise SystemExit("no embeddings.pt under data/artifacts (ingest not present on this data dir)")


def exercise_db(ctx: SmokeContext) -> None:
    """Direct DB writes (no HTTP)."""
    from app.conversation import ConversationStore
    from app.db import close_pool
    from app.interaction_recorder import record_interaction
    from app.interpretation_store import AIInterpretationStore
    from app.judgement import JudgementStore
    from app.study.store import StudyStore

    store = StudyStore()
    session = store.create_study_session(ctx.participant_id)
    if store.touch_study_session(session["session_id"]) is None:
        raise SystemExit("session touch failed")
    store.save_questionnaire_response(
        participant_id=ctx.participant_id,
        questionnaire_key="background",
        scope="study",
        version=1,
        answers={"stage5b": "ok"},
        context={},
        status="draft",
        expected_updated_at=None,
    )
    judgements = JudgementStore()

    def mark(state: dict) -> None:
        state["stage5b_marker"] = ctx.participant_id

    judgements.update(ctx.marking_session_id, ctx.assessment_id, ctx.response_id, mark)
    ConversationStore().save(
        {
            "marking_session_id": ctx.marking_session_id,
            "response_id": ctx.response_id,
            "messages": [{"id": "m1", "role": "user", "text": "stage5b"}],
        }
    )
    AIInterpretationStore().save(
        {
            "marking_session_id": ctx.marking_session_id,
            "response_id": ctx.response_id,
            "interpretations": [{"id": "i1", "stage5b": True}],
        }
    )
    event_id = record_interaction(
        "stage5b",
        endpoint="stage5b-smoke",
        request={"participant_id": ctx.participant_id},
        response={"ok": True},
        context={
            "marking_session_id": ctx.marking_session_id,
            "participant_id": ctx.participant_id,
        },
    )
    if event_id is None:
        raise SystemExit("interaction insert failed")
    print(f"  interaction_event id: {event_id}")
    close_pool()


def exercise_api(ctx: SmokeContext, api_base: str, pg_url: str) -> None:
    """HTTP against private uvicorn (e.g. 127.0.0.1:8001). No AI routes."""
    import httpx

    base = api_base.rstrip("/")
    ms = ctx.marking_session_id
    aid = ctx.assessment_id
    cid = ctx.candidate_id
    judgement_url = f"/marking-sessions/{ms}/assessments/{aid}/candidates/{cid}/judgement"
    coding_url = f"{judgement_url}/codings"

    print("== api (isolated) ==")
    with httpx.Client(base_url=base, timeout=90.0) as anon:
        unauth = anon.get("/study/session")
        if unauth.status_code != 401:
            raise SystemExit(f"expected 401 on /study/session, got {unauth.status_code}")
        bad = anon.post("/study/session", json={"token": f"invalid-{uuid.uuid4().hex}"})
        if bad.status_code != 401:
            raise SystemExit(f"expected 401 on bad login, got {bad.status_code}")
        print("  unauthenticated checks ok")

    with httpx.Client(base_url=base, timeout=90.0) as client:
        login = client.post("/study/session", json={"token": ctx.token})
        if login.status_code != 200:
            raise SystemExit(f"login failed: {login.status_code} {login.text[:200]}")
        session = client.get("/study/session")
        if session.status_code != 200:
            raise SystemExit(f"session failed: {session.status_code}")
        body = session.json()
        if body.get("participant", {}).get("participant_id") != ctx.participant_id:
            raise SystemExit("session participant mismatch")
        print("  study login and session ok")

        before = client.get(judgement_url)
        if before.status_code != 200:
            raise SystemExit(f"judgement read failed: {before.status_code}")

        post = client.post(
            coding_url,
            json={
                "start_char": ctx.snippet_start,
                "end_char": ctx.snippet_end,
                "text": ctx.snippet_text,
                "criterion_id": ctx.criterion_id,
                "relation": "SUPPORTS",
            },
        )
        if post.status_code != 200:
            raise SystemExit(f"coding create failed: {post.status_code} {post.text[:300]}")

        after = client.get(judgement_url)
        if after.status_code != 200:
            raise SystemExit(f"judgement re-read failed: {after.status_code}")
        codings = after.json().get("codings") or []
        if not codings:
            raise SystemExit("judgement response has no codings after POST")
        print(f"  judgement coding round-trip ok ({len(codings)} coding(s))")

    _assert_judgement_persisted(pg_url, ctx)
    print("  postgresql judgement row ok")


def examiner_codings_from_state(state: dict) -> list[dict]:
    """Examiner codings stored in judgement JSONB.

    The HTTP judgement payload projects these as ``codings``. The row stores
    ``relations`` (origin ``examiner``) plus ``evidence_spans``, not a
    ``codings`` array.
    """
    spans = {span.get("id"): span for span in state.get("evidence_spans") or []}
    found: list[dict] = []
    for relation in state.get("relations") or []:
        if relation.get("origin") != "examiner":
            continue
        span = spans.get(relation.get("source")) or {}
        found.append(
            {
                "id": relation.get("id"),
                "criterion_id": relation.get("target"),
                "relation": relation.get("relation"),
                "start_char": span.get("start_char"),
                "end_char": span.get("end_char"),
                "text": span.get("text"),
            }
        )
    return found


def _json_object(value: object) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        parsed = json.loads(value)
        if isinstance(parsed, dict):
            return parsed
    raise SystemExit("judgement state is not a JSON object")


def _assert_judgement_persisted(pg_url: str, ctx: SmokeContext) -> None:
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(pg_url, row_factory=dict_row) as conn:
        rows = conn.execute(
            """
            SELECT response_id, assessment_id, version, state
            FROM judgements
            WHERE marking_session_id = %s
            ORDER BY response_id
            """,
            (ctx.marking_session_id,),
        ).fetchall()

    print(
        "  pg lookup "
        f"marking_session_id={ctx.marking_session_id} "
        f"assessment_id={ctx.assessment_id} "
        f"candidate_id={ctx.candidate_id} "
        f"response_id={ctx.response_id} "
        f"rows={len(rows)}"
    )
    parsed_rows: list[tuple[dict, dict]] = []
    for row in rows:
        state = _json_object(row["state"])
        parsed_rows.append((row, state))
        print(
            "  pg row "
            f"assessment_id={row['assessment_id']} "
            f"response_id={row['response_id']} "
            f"version={row['version']} "
            f"examiner_relations={len(examiner_codings_from_state(state))}"
        )

    match = next((item for item in parsed_rows if item[0]["response_id"] == ctx.response_id), None)
    if match is None:
        raise SystemExit(
            "judgements row missing for "
            f"marking_session_id={ctx.marking_session_id} "
            f"response_id={ctx.response_id} "
            f"candidate_id={ctx.candidate_id}"
        )
    row, state = match
    if row["assessment_id"] != ctx.assessment_id or state.get("assessment_id") != ctx.assessment_id:
        raise SystemExit(
            "judgement assessment_id mismatch "
            f"expected={ctx.assessment_id} "
            f"column={row['assessment_id']} "
            f"state={state.get('assessment_id')}"
        )
    if state.get("marking_session_id") not in (None, ctx.marking_session_id):
        raise SystemExit(
            "judgement marking_session_id mismatch "
            f"expected={ctx.marking_session_id} state={state.get('marking_session_id')}"
        )
    if state.get("response_id") not in (None, ctx.response_id):
        raise SystemExit(
            "judgement response_id mismatch "
            f"expected={ctx.response_id} state={state.get('response_id')}"
        )

    matches = [
        coding
        for coding in examiner_codings_from_state(state)
        if coding["criterion_id"] == ctx.criterion_id
        and coding["relation"] == "SUPPORTS"
        and coding["start_char"] == ctx.snippet_start
        and coding["end_char"] == ctx.snippet_end
        and coding["text"] == ctx.snippet_text
    ]
    if not matches:
        elsewhere = [
            item[0]["response_id"]
            for item in parsed_rows
            if item[0]["response_id"] != ctx.response_id and examiner_codings_from_state(item[1])
        ]
        extra = f" coded_response_ids={elsewhere}" if elsewhere else ""
        raise SystemExit(
            "postgresql judgement state has no matching examiner relation "
            f"marking_session_id={ctx.marking_session_id} "
            f"assessment_id={ctx.assessment_id} "
            f"candidate_id={ctx.candidate_id} "
            f"response_id={ctx.response_id} "
            f"criterion_id={ctx.criterion_id} "
            f"state_keys={sorted(state)}{extra}"
        )
    print(
        "  postgresql judgement row ok "
        f"version={row['version']} coding_id={matches[0]['id']}"
    )


def exercise() -> str:
    """Local test helper: provision + DB exercise. Returns participant_id."""
    backend = Path(__file__).resolve().parents[2]
    data_dir = Path(os.environ.get("VEA_DATA_DIR", backend / "data"))
    ctx = provision(data_dir)
    exercise_db(ctx)
    return ctx.participant_id


def cleanup(url: str) -> None:
    """Delete STAGE5B participant rows vea_app is allowed to delete."""
    import psycopg

    with psycopg.connect(url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT participant_id FROM participants WHERE participant_id LIKE %s",
                (PREFIX + "%",),
            )
            ids = [row[0] for row in cur.fetchall()]
            if not ids:
                print("  no STAGE5B participants")
                return
            cur.execute(
                """
                SELECT marking_session_id FROM marking_sessions
                WHERE participant_id = ANY(%s)
                """,
                (ids,),
            )
            sessions = [row[0] for row in cur.fetchall()]
            if sessions:
                for table in ("conversations", "ai_interpretations", "judgements"):
                    cur.execute(
                        f"DELETE FROM {table} WHERE marking_session_id = ANY(%s)",
                        (sessions,),
                    )
            cur.execute(
                """
                DELETE FROM trial_submissions
                WHERE trial_id IN (SELECT trial_id FROM trials WHERE participant_id = ANY(%s))
                """,
                (ids,),
            )
            cur.execute("DELETE FROM trials WHERE participant_id = ANY(%s)", (ids,))
            cur.execute("DELETE FROM questionnaire_responses WHERE participant_id = ANY(%s)", (ids,))
            cur.execute("DELETE FROM walkthrough_completions WHERE participant_id = ANY(%s)", (ids,))
            cur.execute("DELETE FROM study_sessions WHERE participant_id = ANY(%s)", (ids,))
            cur.execute("DELETE FROM participant_questions WHERE participant_id = ANY(%s)", (ids,))
            cur.execute("DELETE FROM marking_sessions WHERE participant_id = ANY(%s)", (ids,))
            cur.execute("DELETE FROM participants WHERE participant_id = ANY(%s)", (ids,))
        conn.commit()
    print(f"  removed participants: {ids}")
    print("  interaction_events rows remain (vea_app is append-only); delete those as vea_admin if required")


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 5B vea_dev smoke as vea_app")
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, default=5432)
    parser.add_argument("--user", default="vea_app")
    parser.add_argument("--database", default="vea_dev")
    parser.add_argument(
        "--data-dir",
        default="/home/site/wwwroot/data",
        help="Existing assessment files (read-only)",
    )
    parser.add_argument(
        "--api-base",
        default="",
        help="Private FastAPI base URL (e.g. http://127.0.0.1:8001) for authenticated API test",
    )
    parser.add_argument(
        "--db-only",
        action="store_true",
        help="Skip API test even if --api-base is set; run direct DB exercise only",
    )
    parser.add_argument("--cleanup", action="store_true", help="Delete STAGE5B-* participant rows")
    args = parser.parse_args()
    _refuse_non_dev(args.database)
    password = getpass.getpass(f"{args.user} password: ")
    if not password:
        raise SystemExit("password required")
    url = _connect_url(args.host, args.port, args.user, password, args.database)
    if args.cleanup:
        cleanup(url)
        print("cleanup done")
        return 0
    data_dir = Path(args.data_dir)
    if not data_dir.is_dir():
        raise SystemExit(f"data dir not found: {data_dir}")
    backend = Path(__file__).resolve().parents[2]
    if str(backend) not in sys.path:
        sys.path.insert(0, str(backend))
    _prepare_env(url, data_dir)

    ctx: SmokeContext | None = None
    try:
        print("== materials ==")
        check_materials(data_dir)
        print("== provision ==")
        ctx = provision(data_dir)
        api_base = args.api_base.strip()
        if api_base and not args.db_only:
            exercise_api(ctx, api_base, url)
        if not api_base or args.db_only:
            print("== database exercise ==")
            exercise_db(ctx)
        print("smoke ok")
        return 0
    finally:
        if ctx is not None:
            print("== cleanup ==")
            cleanup(url)


if __name__ == "__main__":
    raise SystemExit(main())