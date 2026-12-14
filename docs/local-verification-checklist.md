# Local verification checklist

Run this before a pilot deploy. Later stages add the examiner, isolation, export and load checks. The automated tests under `backend/tests/` stay local and are not in git.

Local development uses PostgreSQL 16 on this PC, port 5433. This machine does not connect to the Azure study database.

## Setup

1. In `backend/.env` (gitignored), point `VEA_DATABASE_URL` and `VEA_ADMIN_DATABASE_URL` at `postgresql://postgres:<password>@127.0.0.1:5433/vea`. Create the `vea` database in the local server first.
2. From `backend/`: `python -m app.cli db-migrate`
3. From `backend/`: `python -m uvicorn app.api:app --host 127.0.0.1 --port 8000`
4. Start the frontend as usual (`npm run dev` in `frontend/`).

Running `db-migrate` a second time applies nothing new. The app never changes the schema itself.

## Readiness

`GET http://127.0.0.1:8000/health` returns `"status": "ok"` and `"database": {"ok": true, "detail": "ready"}`.

If the database has not been migrated, the same URL returns HTTP 503 with `"detail": "schema is behind; run db-migrate"` and the app does not change the schema.

## Stage 2 (study data on Postgres)

From `backend/`:

`python -m pytest tests/test_study_stage2.py tests/test_study_concurrency.py tests/test_stage3_marking.py tests/test_stage4_isolation.py -v` (gitignored).

Issue rotated tokens (once per environment): `python -m app.cli issue-study-tokens --study-id pilot-study` then `import-participants`.

Manual spot-check: log in with a pilot token, submit background, complete walkthrough, start and submit one trial.

## Stage 3 (marking documents on Postgres)

Judgements, AI interpretations, conversations and interaction events (when `VEA_RECORD_INTERACTIONS=1`) are stored in PostgreSQL, not under `data/judgements` or `data/recordings` at runtime.

Same pytest command includes `tests/test_stage3_marking.py`.

`python -m app.cli verify-study --study-id pilot-study --db` is added in a later stage.
