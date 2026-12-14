# Stage 5A — Azure SSH procedure (`vea_dev` only)

Uses **`stage5a_admin.py`**, **`bootstrap_roles.sql`**, and **`backend/migrations/`** from a **`/tmp`** tree. Does not modify App Service configuration or `wwwroot` startup.

---

## Python packages (`app.db` only)

On the App Service SSH session (once per machine / after recycle):

```bash
pip install --target /tmp/vea-pg-packages "psycopg[binary]>=3.2" "psycopg_pool>=3.2"
export PYTHONPATH="/tmp/vea-pg-packages:/tmp/vea-stage5a-backend"
```

`run_migrations` imports `psycopg` only at runtime; `psycopg_pool` is required because `app/db.py` imports it at module load.

---

## Transfer files to `/tmp`

**From your PC (repo root):**

```powershell
.\backend\scripts\azure\pack_stage5a_bundle.ps1
```

Creates `backend/scripts/azure/stage5a-bundle.tar.gz`. Upload via **Kudu** (`https://<app>.scm.azurewebsites.net` → **Debug console** → drag file to `/tmp`) or another approved channel.

**On Azure SSH:**

```bash
cd /tmp
tar -xzf stage5a-bundle.tar.gz
mv backend vea-stage5a-backend
```

Linux/macOS pack script: `bash backend/scripts/azure/pack_stage5a_bundle.sh`

---

## Commands

Replace `<host>` and use `veaadmin@<server>` if Azure requires it.

### Dry-run (no passwords, no database)

```bash
export PYTHONPATH="/tmp/vea-pg-packages:/tmp/vea-stage5a-backend"
python3 /tmp/vea-stage5a-backend/scripts/azure/stage5a_admin.py \
  --host <host> --admin-user veaadmin \
  --backend-root /tmp/vea-stage5a-backend \
  --dry-run all
```

Checks bundled files and prints planned steps only.

### Bootstrap → migrate → grants → verify

```bash
export PYTHONPATH="/tmp/vea-pg-packages:/tmp/vea-stage5a-backend"
python3 /tmp/vea-stage5a-backend/scripts/azure/stage5a_admin.py \
  --host <host> --admin-user veaadmin \
  --backend-root /tmp/vea-stage5a-backend \
  bootstrap

python3 ... migrate
python3 ... grants
python3 ... verify
```

Or `all` in one run (multiple password prompts).

**Bootstrap order:** Section A (server admin on `postgres`) → set role passwords → Section B (server admin on `vea_dev`) → **Section B defaults as `vea_admin`** → migrate → Sections C + D.

**Verify** is read-only (catalog + `has_*_privilege`). **Idempotency:** run `migrate` a second time; `applied` should be `[]`.

Do not set Portal `VEA_DATABASE_URL` until cutover ([azure-runbook.md](../../../docs/azure-runbook.md)).