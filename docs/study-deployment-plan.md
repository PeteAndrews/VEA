# Study deployment readiness — staged implementation plan

Status: plan only. Do not modify code or infrastructure as part of preparing this document.

Goal: run the VEA study with 20–30+ concurrent examiners on Azure, with no lost or overwritten data and with participant data protected, while keeping the local workflow (`uvicorn` + Vite) and the existing GitHub Actions deployment.

Guiding constraints:
- Keep the architecture straightforward. Add as few dependencies as possible: `psycopg` 3 and `psycopg_pool` only. Uvicorn is already a dependency and serves the app on Azure. No ORM, no migration framework, no blob storage, no Docker and no local database server.
- Schema changes are applied by an explicit admin step (`db-migrate`), never by the running app. The app connects with a restricted role and only checks the schema version.
- Automated tests stay minimal and local only. They live under `backend/tests/`, which is already gitignored, and run with the existing `pytest` dev dependency. There is no GitHub Actions test job. A tracked checklist, `docs/local-verification-checklist.md`, makes the verification repeatable.
- Deployment verification is a single lightweight `verify-study` command run in CI and on startup.
- Security, participant data protection, backups and a basic export of all research-critical data are completed before the pilot.

## 1. Where we are today

- Study state (participants, assignments, sessions, trials, final marks, questionnaires, walkthrough flags) is in one SQLite file via raw `sqlite3` in [backend/app/study/store.py](../backend/app/study/store.py). A second raw `sqlite3` read is in [backend/app/representation/instance.py](../backend/app/representation/instance.py).
- Marking state is JSON files on local disk:
  - marking sessions and judgements (spans, codings, tentative level, `events[]` audit trail): [backend/app/judgement.py](../backend/app/judgement.py), under `data/judgements/`
  - AI interpretations: [backend/app/interpretation_store.py](../backend/app/interpretation_store.py), under `data/ai_interpretations/`
  - assistant conversations: [backend/app/conversation.py](../backend/app/conversation.py), under `data/conversations/`
  - interaction recordings (optional, env-gated): [backend/app/interaction_recorder.py](../backend/app/interaction_recorder.py), under `data/recordings/`
- Locking: `JudgementStore.save` has no read-modify-write lock, so the last writer wins. The AI and conversation stores use in-process `threading.Lock`, which does not coordinate across workers or instances.
- Isolation gap: the `/marking-sessions/...` routes in [backend/app/api.py](../backend/app/api.py) do not check the study cookie. `_require_study_marking_open` only checks that the trial is open, not that it belongs to the caller. `POST /marking-sessions`, `/classify`, `/responses/...` and the `/graph/...` routes are also unauthenticated.
- Participant tokens are short and guessable (`bio-001a`), and they are committed in plaintext in [backend/config/studies/pilot-study-participants.json](../backend/config/studies/pilot-study-participants.json) in a public GitHub repository.
- Azure: App Service local disk is not durable across redeploys and is not shared between instances.
- CI ([.github/workflows/main_vea-backend-prototype.yml](../.github/workflows/main_vea-backend-prototype.yml)) ingests only `B-JUN24-84612H-09_1` before zipping `backend/`. The sandbox workflow is the same but manually triggered.

## 2. Target architecture

- **PostgreSQL is the only store for mutable data** in every environment. There is no Docker and no local database install. One Azure Database for PostgreSQL Flexible Server holds a development database and a study database. The local FastAPI process and the deployed app differ only by connection string. The SQLite runtime path is removed so there is one backend to maintain.
- **Marking documents stay JSON-shaped** in Postgres `JSONB` rows keyed by `(marking_session_id, response_id)`. Existing mutation functions (`create_coding`, `add_evidence`, conversation mutators and so on) keep working on Python dicts; only the store classes change.
- **Concurrency rule:** each read-modify-write is one transaction: `SELECT ... FOR UPDATE` the row, apply the mutator, write it back. Slow LLM or classifier calls run before the locked section, never inside it.
- **Interaction log:** one append-only table replaces `data/recordings/` files.
- **Assessment materials remain files**, built immutably in CI (`ingest-assessment --all`) and shipped in the deployment package. The runtime data directory is read-only.
- **Participants:** only token digests are stored, in Postgres. Plaintext tokens never live in the repository.
- **Data access:** a single small `backend/app/db.py` module provides a connection pool, a `transaction()` helper, a migration runner that applies numbered `.sql` files, and a schema-version check. There is no repository or interface layer beyond the existing store classes.
- **One server, two databases.** `vea_dev` is used by local development and by the sandbox App Service. `vea_study` is used only by the study App Service. Extra databases on the same server do not add compute cost. The gitignored tests use a third empty database, `vea_test`, so they never truncate `vea_dev`.
- **Two connection strings, each naming a database:**
  - `VEA_DATABASE_URL` uses the restricted app role (DML only) and is used by the running app. Locally it names `vea_dev`; on the study App Service it names `vea_study`.
  - `VEA_ADMIN_DATABASE_URL` uses the admin role and is used only by `db-migrate` and maintenance. It is never set in App Service.
  - `VEA_TEST_DATABASE_URL` names `vea_test` and is only read by the gitignored tests.

```mermaid
flowchart LR
  Browser[ExaminerBrowsers] --> SWA[StaticWebApp]
  SWA --> API
  Dev[LocalFastAPI] --> PG
  subgraph appService [AppService]
    API["FastAPI (uvicorn)"]
    Artifacts["Read-only assessment artifacts"]
  end
  API --> Artifacts
  API --> PG[("Azure PostgreSQL: vea_dev and vea_study")]
  API --> LLM["OpenAI and Jev APIs"]
  GHA[GitHubActions] -->|"ingest --all, verify-study, zip, deploy"| appService
```

### Schema (migration `001_init.sql`)

Study tables port one-to-one from `store.py` schema v5, with `TEXT` timestamps changed to `timestamptz` and JSON-in-text columns changed to `jsonb`:

- `participants`, `participant_questions`, `study_sessions` (adds `expires_at` and `revoked_at`), `trials`, `trial_submissions`, `questionnaire_responses`, `walkthrough_completions`, `schema_migrations`

New tables:

- `marking_sessions(marking_session_id PK, participant_id FK NULL, examiner_id, label, created_at)`, which replaces `judgements/{ms}/session.json`
- `judgements(marking_session_id FK, response_id, assessment_id, state jsonb, version int, updated_at)` with PK `(marking_session_id, response_id)`
- `ai_interpretations(marking_session_id FK, response_id, payload jsonb, version int, updated_at)` with the same PK
- `conversations(marking_session_id FK, response_id, payload jsonb, version int, updated_at)` with the same PK
- `interaction_events(id bigserial PK, created_at, marking_session_id, participant_id, kind, endpoint, payload jsonb)`, which is append-only and indexed on `(marking_session_id, created_at)`

Add a foreign key from `trials.marking_session_id` to `marking_sessions`.

### Azure PostgreSQL from a Windows development machine

One Flexible Server serves local development and the deployed study. Nothing is installed on the laptop beyond the existing Python environment.

**Networking.** Public access with a firewall, not a virtual network. A private endpoint would need a VPN or a jump host before the laptop could connect, which is more infrastructure than this study needs. The firewall starts closed. Add the developer's current public IPv4, the outbound IPs of both App Services, and any other admin machines. Do not add `0.0.0.0`–`255.255.255.255`, and do not enable "allow public access from any Azure service", because that allows every Azure tenant. Firewall changes can take a few minutes. A home or office IP that changes will fail with a timeout or `no pg_hba.conf entry` until the rule is updated in the portal. The laptop's network must allow outbound TCP 5432; some university and corporate networks block it, in which case development needs another network. Connections use `sslmode=require`. `psycopg[binary]` bundles the client library, so Windows needs no separate PostgreSQL install.

**Permissions.** Server roles are created once: `vea_admin` owns the schema, `vea_app` has DML only, and `vea_research` is read-only. Each role is granted on `vea_dev`, `vea_study` and `vea_test` separately, so a connection string aimed at one database cannot read another. The laptop's `backend/.env` (gitignored) holds the `vea_dev` app connection string and the admin connection string for `db-migrate`. App Service holds only the `vea_app` string for its own database. Adding a firewall rule needs Contributor or Owner on the Azure resource.

**Cost.** Compute is billed per server, not per database, so `vea_dev`, `vea_study` and `vea_test` share one bill. Burstable B1ms is about $14 a month for compute in UK regions where it is offered, plus storage (32 GB minimum, a few dollars) and backup storage beyond the included allowance. Stopping the server stops compute billing but also stops the deployed study, and storage is still billed, so the server stays running through development and the study. Microsoft's region table currently lists the Burstable tier as unavailable in UK South, while retail price lists still show B1ms there. Check the portal for a UK region that offers Burstable before creating the server. If none does, the smallest General Purpose SKU costs several times more. There is no charge for the laptop connecting, beyond ordinary egress.

**Practical effects.** Latency from the UK to a UK region is small and fine for development. The cost is that local work and the live study share one burstable vCPU and its CPU credits. Do not run the load smoke or large test runs against `vea_study`, and avoid heavy work on `vea_dev` while a study session is in progress. The gitignored tests use `vea_test` for that reason. Both App Services and the laptop also share the server's connection limit, which a small pool per process stays well inside. Backups, restore and `pg_dump` cover all three databases together.

## 3. Stages

Stages 1–6 are **essential before the pilot**. Stage 7 is **before the main study**.

### Stage 1 — Postgres foundation and local workflow (pilot)

No Docker and no local Postgres install. The local workflow stays `uvicorn` plus Vite, with `backend/.env` pointing at `vea_dev`.

Files:
- new `backend/app/db.py`:
  - a pool built from `VEA_DATABASE_URL`
  - a `transaction()` context manager
  - `run_migrations()`, which connects with `VEA_ADMIN_DATABASE_URL`, holds `pg_advisory_lock`, and records each applied file in `schema_migrations`
  - `check_schema()`, which compares `MAX(schema_migrations.version)` with the highest migration file shipped
- new `backend/migrations/001_init.sql`. It creates the tables and grants DML on them to the app role (`vea_app`). The grants are conditional, so the file also runs locally where the role may not exist.
- [backend/app/cli.py](../backend/app/cli.py): add a `db-migrate` command, which is the only path that applies DDL
- [backend/requirements.txt](../backend/requirements.txt) and [backend/pyproject.toml](../backend/pyproject.toml): add `psycopg[binary]` and `psycopg_pool`
- [backend/.env.example](../backend/.env.example): replace `VEA_STUDY_DB` with placeholders for `VEA_DATABASE_URL` (database `vea_dev`, app role), `VEA_ADMIN_DATABASE_URL` (admin role, local only) and `VEA_TEST_DATABASE_URL` (`vea_test`). All use `sslmode=require` and the Azure hostname. No real passwords in the example.
- local setup in `docs/local-verification-checklist.md`: put the connection strings in `backend/.env`, run `python -m app.cli db-migrate`, then start `uvicorn` and Vite as before

Tasks:
- Open and close the pool in the FastAPI lifespan.
- At startup, run `check_schema()` only. If the schema is behind, log a clear error and report `/health` as unhealthy with "run db-migrate", rather than migrating.
- Add a `SELECT 1` check to `/health`.

Acceptance:
- With `backend/.env` pointing at `vea_dev`, `db-migrate` and a backend start produce all tables and a healthy `/health`. Nothing is installed locally apart from the Python dependencies.
- Starting the app against an un-migrated database reports the schema as behind and makes no changes.
- Running `db-migrate` twice is a no-op the second time.
- The local frontend workflow is unchanged.

### Stage 2 — Port study data to Postgres (pilot)

Depends on Stage 1.

Files:
- [backend/app/study/store.py](../backend/app/study/store.py): rewrite internals on `db.transaction()` and keep the public method signatures so that [backend/app/study/service.py](../backend/app/study/service.py) and [backend/app/study/trials.py](../backend/app/study/trials.py) barely change. Delete the SQLite migration helpers.
- [backend/app/dependencies.py](../backend/app/dependencies.py): build `StudyStore` from the pool instead of a file path
- [backend/app/representation/instance.py](../backend/app/representation/instance.py): replace the raw-SQLite `_final_mark_for_session` with a `StudyStore` method
- [backend/app/study/export_questionnaires.py](../backend/app/study/export_questionnaires.py): unchanged through the service; verify it still works

Integrity tasks:
- `submit_trial`: lock the trial row, insert the submission and set the status in one transaction.
- `save_questionnaire_response`: lock the row and keep the existing `updated_at` optimistic check, which returns 409.
- `next_or_resume_trial`: rely on `UNIQUE(participant_id, assessment_id, response_id)`; on conflict, re-read the open trial. This handles double-clicks on "Start next question".
- `replace_participant_questions`: run the delete and insert in one transaction, and skip it when the assignments are unchanged.

Acceptance:
- The full study flow works locally on Postgres.
- The questionnaire export has the same columns as before.
- No `sqlite3` imports remain in `backend/app`.

### Stage 3 — Marking sessions, judgements, AI, conversations, interaction log (pilot)

Depends on Stage 1. Can run in parallel with Stage 2.

Files:
- [backend/app/judgement.py](../backend/app/judgement.py): `JudgementStore` uses `marking_sessions` and `judgements`. Add `update(marking_session_id, assessment_id, response_id, mutator)`, which locks, mutates, saves and bumps `version`.
- [backend/app/interpretation_store.py](../backend/app/interpretation_store.py): same pattern; delete `_FILE_LOCKS`
- [backend/app/conversation.py](../backend/app/conversation.py): `merge_and_save` uses a row lock; delete `_FILE_LOCKS`; route the direct `save()` calls (around lines 931, 965 and 995) through `merge_and_save`
- [backend/app/api.py](../backend/app/api.py): convert the judgement write routes from load, mutate, `_save_and_view` into `store.update(...)`; replace the stray `ai_store.save(ai_payload)` (around line 1004); confirm that no LLM, classifier or embedding call runs inside a mutator
- [backend/app/interaction_recorder.py](../backend/app/interaction_recorder.py): insert slimmed records into `interaction_events`; remove file output
- Walkthrough replay recordings in `frontend/src/walkthrough/recordings/` stay as static content.

Acceptance:
- Codings, AI checks, chats and events survive an App Service restart or redeploy.
- Nothing is written under `VEA_DATA_DIR` at runtime.

### Stage 4 — Session isolation, security and participant data protection (pilot)

Depends on Stages 2 and 3.

Files: [backend/app/api.py](../backend/app/api.py), [backend/app/dependencies.py](../backend/app/dependencies.py), [backend/app/routes/study.py](../backend/app/routes/study.py), [backend/app/study/service.py](../backend/app/study/service.py), [backend/app/study/config.py](../backend/app/study/config.py), [backend/app/cli.py](../backend/app/cli.py), [.gitignore](../.gitignore), [backend/config/studies/pilot-study-participants.json](../backend/config/studies/pilot-study-participants.json)

Isolation:
- Add one dependency, `require_marking_access(request, marking_session_id)`. It resolves the study cookie to a participant and requires `marking_sessions.participant_id` to match. Apply it to every `/marking-sessions/{id}/...` route, both reads and writes.
- Set `marking_sessions.participant_id` when trials and walkthrough sessions are created.
- The server derives `examiner_id` from the session; client-supplied values are ignored.
- With `VEA_STUDY_MODE=1`, return 404 for the developer routes: `POST /marking-sessions`, `/classify`, `/classify-top`, `POST /responses/{id}/candidates`, `/responses/{id}/hypotheses`, and `/graph/...`.

Authentication and sessions:
- Participant tokens: generate strong random tokens (`StudyStore.generate_token()`, 32 bytes) for the pilot and email each one to its participant. The study team sends the emails; the app does not. Raise the `StudySessionRequest.token` minimum length accordingly.
- Remove plaintext tokens from git. The committed participants file keeps assignments only. Tokens live in a gitignored local file (`config/studies/*-tokens.json`) and are loaded into Postgres as digests with `import-participants`, run locally against the Azure database or from the App Service SSH console. In study mode, login looks up the digest in Postgres only and no longer scans the config files.
- Study sessions get an expiry (for example 12 hours, sliding on use). A new login revokes that participant's earlier sessions.
- Cookie: `HttpOnly`, `Secure`, and `SameSite=None` on Azure (already behind `VEA_CROSS_SITE_COOKIES`).
- Basic login throttling: a short delay on failed token attempts, kept in memory per worker. This is sufficient alongside strong tokens.

Transport and configuration:
- App Service set to HTTPS only and minimum TLS 1.2. CORS stays restricted to the Static Web App origin plus localhost.
- Secrets live only in App Service settings: `VEA_DATABASE_URL`, OpenAI and Jev keys. `.env.production` contains only the public API base URL.
- Debug and capture flags are off in production (`VEA_DEBUG_LEVEL_JUDGEMENT` unset). Application logs never include questionnaire answers, response text or tokens.

Participant data protection:
- Data is pseudonymous: participant IDs only, no names or emails stored. The background questionnaire already asks participants not to enter identifying details.
- Database access uses separate roles:
  - `vea_app`: DML on app tables only, no DDL. It is the only role whose connection string is in App Service.
  - `vea_admin`: owns the schema and runs `db-migrate` and maintenance from an allow-listed admin IP or the App Service SSH console with a temporary environment variable.
  - `vea_research`: read-only, optional, used for exports.
- Exports are generated by the researcher locally with `export-study` (Stage 5) and are not served over HTTP.
- A short data handling note in `docs/` covers what is stored, where (UK region), who has access, retention, and how to delete a participant's data on request (one SQL script keyed by `participant_id`).

Acceptance:
- Examiner A gets 403 on any route that uses examiner B's `marking_session_id`.
- Developer routes return 404 in study mode.
- No plaintext tokens appear in the repository or its history going forward. Note that the old tokens remain in git history, so they are rotated rather than reused.
- Expired or revoked sessions get 401.
- The app's database role cannot run DDL.

### Stage 5 — Azure deployment, ingestion, backups and verify-study (pilot)

Depends on Stages 1–4.

Infrastructure (manual, documented in `docs/azure-runbook.md`):
- One Azure Database for PostgreSQL Flexible Server, Postgres 16, TLS required, in a UK region. Databases: `vea_dev`, `vea_study` and `vea_test`. See the networking and cost notes below before choosing the SKU. Firewall: the developer's current public IP, the study and sandbox App Service outbound IPs, and named admin IPs. No rule for `0.0.0.0`.
- **Backups (before the pilot):** automated backups with point-in-time restore, with retention set to at least 14 days. Before the pilot, run one tested restore to a scratch server and record it in the runbook. Take a manual `pg_dump` after each pilot session day and store it in restricted storage.
- Study App Service settings: `VEA_DATABASE_URL` naming `vea_study` (app role, `sslmode=require`), `VEA_STUDY_MODE=1`, `VEA_CROSS_SITE_COOKIES=1`, `VEA_USE_REGISTRY=1`, `VEA_RECORD_INTERACTIONS=1`, `VEA_EMBED_DEVICE=cpu`, `HF_HOME=/home/hf-cache`, OpenAI and Jev keys. `VEA_ADMIN_DATABASE_URL` is not set here. The sandbox App Service uses the same settings with `VEA_DATABASE_URL` naming `vea_dev`.

Startup command and memory:
- Start with a single Uvicorn process, a configuration App Service supports directly for FastAPI: `python -m uvicorn app.api:app --host 0.0.0.0 --port 8000 --workers 1 --timeout-keep-alive 75`. Set `WEBSITES_PORT=8000` if needed. Sync routes run in Uvicorn's threadpool, so one process still serves many examiners concurrently.
- Do not assume more workers fit. B1 has about 1.75 GB RAM, and one process with torch plus BGE-large may use most of it. Before the pilot:
  - measure resident memory after startup and after a warm-up that triggers model loading (App Service metrics and `ps` in the SSH console)
  - measure it again during the load smoke in Stage 6
- Decision rule:
  - If peak memory exceeds about 70% of the plan, move up a plan (B2 or B3, or P1v3) before adding workers.
  - Only raise `--workers` when measured memory per process times the number of workers stays under about 70%.
  - Record the measured figures and the chosen plan and worker count in the runbook.
- In-memory login throttling is per process. That is acceptable at one worker; if workers are added later it is weaker but still adequate with strong tokens.
- Use a single instance for the pilot.

Deploy sequence:
1. Run `db-migrate` with the admin connection string. Run it from an allow-listed admin machine, or from the App Service SSH console with the variable set only for that command.
2. Deploy through GitHub Actions.
3. Check that `/health` reports the database, schema and assessments as ready.

Migrations are additive, so step 1 can safely run before the new code is live. The CI runner never needs database access or admin credentials.

Research data export (before the pilot):
- A new `python -m app.cli export-study --study-id pilot-study --out <dir>` command, run locally with the read-only or admin connection string. It writes one timestamped folder containing:
  - `participants.csv`: participant ID, study, subject, condition order, interface labels and created time. No token digests.
  - `assignments.csv`
  - `trials.csv`: trials joined with final marks and submission times
  - `walkthrough_completions.csv`
  - `questionnaires.csv` and `questionnaires.json`, reusing the existing `export_questionnaire_rows` and its formula-safe CSV cells
  - `judgements.jsonl`: one line per marking session and response, with the full state including `events[]`
  - `ai_interpretations.jsonl`
  - `conversations.jsonl`
  - `interaction_events.jsonl`
  - `manifest.json`: export time, schema version, row counts per file, and the git commit of the deployed build
- It replaces running [backend/app/study/export_questionnaires.py](../backend/app/study/export_questionnaires.py) on its own; that module stays as a thin wrapper.
- Run it after each pilot session day alongside `pg_dump`, and store both in restricted storage. The export is the analysis-ready copy; the dump is the restore copy.
- Acceptance: row counts in `manifest.json` match `SELECT count(*)` for each table, and a test participant's codings, AI checks, chat turns, final marks and questionnaire answers can be traced end to end in the export.

verify-study (lightweight):
- A new `python -m app.cli verify-study --study-id pilot-study` command checks that:
  - every assessment in [backend/config/studies/pilot-study.json](../backend/config/studies/pilot-study.json) `assessment_order` and the practice items has a ready registry version
  - the response manifests and baseline marking materials resolve
  - every assessment referenced in the participants file exists
- It exits non-zero on failure. With `--db`, it also checks the database connection and that the schema version is current.
- CI runs it after ingestion. The app runs the file checks at startup and reports the result in `/health`.

CI ([main_vea-backend-prototype.yml](../.github/workflows/main_vea-backend-prototype.yml) and [main_vea-backend-sandbox.yml](../.github/workflows/main_vea-backend-sandbox.yml)):
- Replace the single-assessment ingest with `python -m app.cli ingest-assessment --all`.
- Add a `verify-study` step after ingestion, so the build fails if materials are missing.
- Ensure the gitignored local token files and tests are never in the upload artifact. They are not tracked, so a clean checkout already excludes them.
- Optionally cache the Hugging Face model directory. No test job is added.

One-off data move (only if existing Azure or sandbox data must be kept): a `backend/app/tools/import_legacy.py` script that loads `study.db` and the JSON trees into Postgres idempotently.

Acceptance:
- A push to `main` builds, ingests all assessments, passes `verify-study`, and deploys.
- After `db-migrate`, the app starts as `vea_app`, and `/health` shows the database, schema version and every study assessment as ready.
- Memory under load has been measured, and the plan and worker count are recorded in the runbook.
- `export-study` produces a complete, count-verified export from the Azure database.
- The full study flow works from the Static Web App against the Azure API.
- A restart or redeploy loses no data.
- The restore test is documented.

### Stage 6 — Minimal local testing (pilot)

Depends on Stages 2–5.

Approach:
- Use `pytest` (already a dev dependency) against `vea_test` on the Azure server, via `VEA_TEST_DATABASE_URL`. Files go under `backend/tests/`, which stays gitignored.
- One `conftest.py` checks it is connected to `vea_test` and refuses to run otherwise, runs `db-migrate` against it, and truncates tables between tests. It never connects to `vea_dev` or `vea_study`.
- New tracked file `docs/local-verification-checklist.md`. It is short and step by step, so anyone can repeat the same verification before each deploy, with or without the gitignored test files:
  1. **Setup:** confirm `backend/.env` points at `vea_dev` with `sslmode=require`, run `python -m app.cli db-migrate`, then start the backend and frontend. No Docker.
  2. **Readiness:** `python -m app.cli verify-study --study-id pilot-study --db` passes, and `/health` shows everything ready.
  3. **Automated tests (if present locally):** `pytest backend/tests -q` passes.
  4. **Concurrent examiners:** log in as two test participants in two browsers and mark the same candidate script at the same time. Each sees only their own codings.
  5. **Session isolation:** paste participant A's marking URL into participant B's browser and confirm a 403. Log in as A again in a new browser and confirm the old session gets a 401.
  6. **Data integrity:** double-click "Start next question" and confirm only one trial is created. Submit a mark, then confirm resubmitting a different mark is rejected. Edit a questionnaire in two tabs and confirm the second save gets a conflict message.
  7. **Persistence:** stop and restart the backend mid-trial, then confirm codings, AI checks, chat and progress are intact.
  8. **Export:** run `export-study` and confirm the manifest counts match and the test participant's data is present.
  9. **Load smoke (sandbox, before a release):** run `load_smoke.py` with 30 users and note p95 latency, errors and memory.
  10. **Sign-off:** record the date, commit, result and initials at the bottom of the checklist or in the runbook.
- No new test libraries. For load, a small `backend/tests/load_smoke.py` uses `httpx` (already a dependency) with `asyncio` instead of Locust.

Essential tests only:
- **Concurrent examiners:**
  - Twenty parallel coding writes to one judgement keep every coding and produce a contiguous `events[].seq`.
  - Parallel AI-status updates and chat turns on the same response lose nothing.
  - Double "Start next question" creates one trial.
- **Data integrity:**
  - Trial submit is idempotent: the same mark is accepted and a different mark is rejected.
  - A stale questionnaire `updated_at` returns 409.
  - One participant can run the end-to-end flow to study completion.
- **Session isolation:**
  - Every marking route returns 403 for another participant's marking session.
  - Developer routes return 404 in study mode.
  - Expired or revoked sessions return 401.
- **Persistence:** restart the backend process mid-trial, then confirm that codings, AI checks, chat and the final mark are intact.
- **Load smoke:** 30 simulated examiners for about 10 minutes against the sandbox, with fake LLM providers, using the loop login, open trial, codings, AI check, chat turn, submit.
  - Record p95 latency, error count and App Service peak memory. Use the memory figure for the plan and worker decision in Stage 5.
  - Pass criteria: zero 5xx, zero lost writes, and p95 under 500 ms for non-AI routes.
  - Follow with a brief run against the real providers to check rate limits.

Acceptance:
- All local tests pass before the pilot build is deployed.
- The local verification checklist has been completed and signed off for the pilot commit.
- The load-smoke results, including memory, are noted in the runbook.
- The pilot go/no-go is agreed.

### Stage 7 — Before the main study

- **Monitoring:** Application Insights and alerts on 5xx rate, database CPU and storage, and App Service memory.
- **AI resilience:** timeouts, retries with backoff, and a per-worker cap on concurrent outbound LLM calls.
- **Scale-out tuning:** a larger plan, more workers or a second instance if the pilot shows pressure, guided by the measured memory figures. No code changes are needed because no state is local. Check whether runtime embedding can be avoided.
- **Richer research exports:** extend the pilot `export-study` with analysis-friendly flattening, for example one row per coding or event, if the research team needs it.
- **Main-study participant onboarding:** a fresh token set, provisioned with the same gitignored-file and `import-participants` process.
- **Review:** revisit retention once the study protocol is finalised, and repeat the restore drill before the main study begins.

## 4. Pilot versus main study

Essential before the pilot:
- Postgres everywhere (Stages 1–2)
- marking, AI, chat and interaction data in Postgres with row locks (Stage 3)
- isolation, strong tokens out of git, session expiry, HTTPS and secrets handling, least-privilege database roles with admin-only migrations, and a data handling note (Stage 4)
- Azure Postgres with point-in-time restore and a tested restore, daily dumps plus `export-study` during the pilot, all assessments ingested, `verify-study` in CI and `/health`, and measured memory with a recorded plan and worker count (Stage 5)
- minimal gitignored local tests for concurrency, integrity, isolation and persistence, a tracked local verification checklist, and one 30-user load smoke (Stage 6)

Before the main study:
- monitoring and alerts
- LLM retry and back-pressure
- scale-out tuning
- richer research export flattening
- a new participant token set
- a retention review and a repeat restore drill

## 5. Order and dependencies

```mermaid
flowchart TD
  S1[Stage1_PostgresFoundation] --> S2[Stage2_StudyData]
  S1 --> S3[Stage3_MarkingData]
  S2 --> S4[Stage4_IsolationSecurity]
  S3 --> S4
  S4 --> S5[Stage5_AzureBackupsVerify]
  S5 --> S6[Stage6_LocalTests]
  S6 --> Pilot[PilotGoNoGo]
  Pilot --> S7[Stage7_MainStudy]
```

## 6. Open points to verify during implementation

- **Embedding model at runtime:** confirm whether request paths call `SentenceTransformer` when registry artifacts exist (`retrieval.py` `_get_model`). This largely determines process memory and so the plan and worker count.
- **Long AI requests:** sync FastAPI routes run in Uvicorn's threadpool (about 40 threads by default). Confirm in the load smoke that one process handles 30 examiners with slow LLM calls. If threads saturate, raise the threadpool size before adding workers.
- **Provider rate limits:** check the OpenAI and Jev limits for 30 simultaneous examiners.
- **Token delivery (agreed):** the study team emails each participant their strong token directly. The app never sends email, and tokens are not printed or shared through the repository.
