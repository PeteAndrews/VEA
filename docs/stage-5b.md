# Stage 5B — application integration (procedure)

Stage 5A is done: Azure `vea_dev` is at schema version 1, with `vea_app` limited to DML. **Do not change App Service settings, GitHub Actions, or the process listening on port 8000** until the checks below pass and you explicitly cut over.

The live site keeps running the currently deployed build with **no** `VEA_DATABASE_URL`. Stage 5B tests the **new code** from `/tmp` against `vea_dev` and the **existing** assessment files.

---

## What still uses the filesystem

| Data | Store |
|------|--------|
| Participants, sessions, trials, questionnaires, walkthroughs | PostgreSQL |
| Marking sessions, judgements, AI interpretations, conversations | PostgreSQL |
| Interaction log (`VEA_RECORD_INTERACTIONS=1`) | PostgreSQL `interaction_events` (append-only for `vea_app`) |
| Questions, candidate scripts, graphs, **embeddings** (`embeddings.pt`, `graph.pt`), `registry.json` | Files under `data/` shipped with the app |
| Prompts | Files under `prompts/` |
| SQLite `study.db` | **Removed.** No `sqlite3` usage under `backend/app` |

`VEA_RECORD_INTERACTIONS_DIR` is unused. Optional debug dumps (`VEA_DEBUG_LEVEL_JUDGEMENT`) can still write under `data/debug` if that flag is set. Leave it unset on Azure.

GitHub Actions still ingests **one** assessment (`B-JUN24-84612H-09_1`) before deploy. `verify-study` is not in CI yet. Do not change the workflow in this stage.

---

## Isolated check on Azure SSH (one step at a time)

Use the same SSH session that can already reach `vea-postgres` (prototype outbound IPs are allow-listed). Nothing here edits Portal configuration.

### 1. Packages (if `/tmp/vea-pg-packages` is gone after a recycle)

```bash
pip install --target /tmp/vea-pg-packages "psycopg[binary]>=3.2" "psycopg_pool>=3.2"
```

### 2. Upload the new backend source

On your PC, from the repo root:

```powershell
.\backend\scripts\azure\pack_stage5b_bundle.ps1
```

The bundle contains `app/**/*.py`, `migrations/*.sql`, `scripts/azure/stage5b_smoke.py`, and the non-sensitive `config/studies/stage5b-smoke*.json` fixtures (no tokens, pilot study files, `.env`, or other archives). Prompts are not required for the judgement-coding smoke (fake classifiers only).

Upload `backend/scripts/azure/stage5b-bundle.tar.gz` to `/tmp` (Kudu debug console). On SSH:

```bash
cd /tmp
rm -rf vea-stage5b-backend
tar -xzf stage5b-bundle.tar.gz
mv backend vea-stage5b-backend
```

### 3. Start private uvicorn (port 8001 only)

Keep the public site on port **8000** unchanged. In one SSH session:

```bash
cd /tmp/vea-stage5b-backend
export PYTHONPATH="/tmp/vea-pg-packages:/tmp/vea-stage5b-backend"
export VEA_DATA_DIR=/home/site/wwwroot/data
read -s VEA_APP_PW
export VEA_DATABASE_URL="postgresql://vea_app:${VEA_APP_PW}@<server>.postgres.database.azure.com:5432/vea_dev?sslmode=require"
unset VEA_APP_PW
export LEVEL_JUDGEMENT_CLASSIFIER=fake
export LLM_PROVIDER=fake
python3 -m uvicorn app.api:app --host 127.0.0.1 --port 8001
```

### 4. Smoke + authenticated API test (`STAGE5B-*` only)

In a **second** SSH session (uvicorn still running on 8001):

```bash
export PYTHONPATH="/tmp/vea-pg-packages:/tmp/vea-stage5b-backend"
python3 /tmp/vea-stage5b-backend/scripts/azure/stage5b_smoke.py \
  --host <server>.postgres.database.azure.com \
  --data-dir /home/site/wwwroot/data \
  --api-base http://127.0.0.1:8001
```

Password prompt: **`vea_app`**. The script checks materials, provisions a temporary participant (token not printed), verifies `401` on anonymous `/study/session` and invalid login, logs in via `POST /study/session`, saves a judgement coding via HTTP, then reads the `judgements` JSONB row (examiner `relations` and `evidence_spans`, not the HTTP `codings` view) and prints session, assessment, candidate, and response ids before **cleaning up** `STAGE5B-*` rows (including on failure).

Add `--db-only` to run the older direct-DB exercise without HTTP. Omit `--api-base` for DB-only mode.

### 5. Optional health curl

```bash
curl -sS http://127.0.0.1:8001/health
```

Expect `"status": "ok"` and `"database": {"ok": true}`. Stop uvicorn with Ctrl+C when finished. Port **8000** stays on the previous build until cutover.

### 6. Manual cleanup (only if the script aborted before its `finally` block)

```bash
python3 .../stage5b_smoke.py --host <server>.postgres.database.azure.com --cleanup
```

`interaction_events` from smoke may remain until `vea_admin` deletes them.

---

## Local tests (this PC, not Azure)

From `backend/`, with `.env` pointed at **local** PostgreSQL only:

```text
python -m pytest tests/test_stage5b_readiness.py -q
```

The file is gitignored with the rest of `backend/tests/`.

---

## Cutover (later, only after the checks above)

Do this in order. There is no deployment slot on Basic B1.

1. Leave `vea-backend-prototype` on the current build until step 4.
2. Confirm `vea_dev` schema is still version 1 (`db-migrate` is a no-op).
3. Deploy the Postgres build through the **existing** GitHub Action. That workflow ingests the six pilot biology assessments. The new process **still works if `VEA_DATABASE_URL` is unset**: `/health` reports the database as not configured and stays HTTP 200. Study login and marking need the database URL.
4. Set **only** these application settings, then restart:
   - `VEA_DATABASE_URL` = `postgresql://vea_app:<password>@<host>:5432/vea_dev?sslmode=require`
   - Do **not** set `VEA_ADMIN_DATABASE_URL`
   - `VEA_USE_REGISTRY=1` if `/health` and retrieval should use ingested artifacts (already how materials are shipped)
   - `VEA_RECORD_INTERACTIONS=1` when you want the interaction log
   - Leave `VEA_STUDY_MODE` unset or `0` until pilot participants are imported into `vea_dev`
5. `GET /health` on the public URL. Then import participants from SSH. The deployed app is `/home/site/wwwroot` (the backend tree). Assignments are read from `/home/site/wwwroot/config/studies/pilot-study-participants.json`. Put the gitignored tokens file only on a private path such as `/tmp/pilot-study-tokens.json`, not under `wwwroot`:

```bash
cd /home/site/wwwroot
python -m app.cli import-participants --study-id pilot-study --tokens-file /tmp/pilot-study-tokens.json
rm -f /tmp/pilot-study-tokens.json
```

The command stores SHA-256 digests and prints participant ids and question counts. It refuses a tokens path inside the application directory. Do not set `VEA_STUDY_MODE` until that import has succeeded.

`vea_study` and `VEA_STUDY_MODE=1` wait until the pilot database exists.

## Rollback

| Problem | Action |
|---------|--------|
| New build is up but Postgres URL not set yet | Redeploy the previous GitHub Actions artifact. No database rollback. |
| App fails only after `VEA_DATABASE_URL` is set | Remove that setting and restart. The Postgres build treats a missing URL as “database not configured” and does not migrate. |
| Schema or smoke data problem on `vea_dev` | Point-in-time restore, or delete `STAGE5B-%` rows. Do not point production at `vea_study`. |

Importing real pilot tokens is a separate step after cutover looks healthy. Do not reuse tokens that were ever committed to git.
