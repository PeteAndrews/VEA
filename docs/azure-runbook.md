# Azure runbook — PostgreSQL and backend cutover

Operational guide for AQA’s VEA study stack.

- **No Postgres access from personal computers** (no home/office IPs on the firewall).
- **Admin work runs on `vea-backend-sandbox`** — same App Service used for verification; its **outbound IPs** are listed in the Portal and are the allow list for Postgres (no laptop, no one-shot containers, no NAT Gateway).
- **`vea_test` is local only.** Azure has **`vea_dev`** (verification) and **`vea_study`** (pilot, later).
- **Do not enable Postgres on `vea-backend-prototype`** until sandbox checks pass. Basic B1 has **no deployment slots**.

Code: `python -m app.cli db-migrate`, `backend/migrations/`, `backend/scripts/azure/bootstrap_roles.sql`.

---

## Databases

| Database | Where | Purpose |
|----------|--------|---------|
| Local + `vea_test` | Developer PC | Dev and gitignored tests |
| **`vea_dev`** | `vea-postgres` | Azure verification |
| **`vea_study`** | `vea-postgres` | Pilot (create when needed) |

- **`VEA_DATABASE_URL`** — `vea_app`, `sslmode=require`, `vea_dev` or `vea_study` (App Service runtime only).
- **`VEA_ADMIN_DATABASE_URL`** — `vea_admin`; for one-off migrate/bootstrap sessions only, **not** a saved App Service setting.
- **`VEA_TEST_DATABASE_URL`** — local only.

---

## Roles and ownership (Azure PostgreSQL 16 Flexible Server)

| Role | Use |
|------|-----|
| **Server administrator** | Bootstrap Sections A and B (`psql` as the login created with the server) |
| **`vea_admin`** | **`db-migrate`** (always connect as this role, not the server admin) |
| **`vea_app`** | Runtime DML |
| **`vea_research`** | Optional read-only exports |

Custom roles are not superusers. Only the **server administrator** (or the current owner) can run `ALTER DATABASE … OWNER` / `ALTER SCHEMA … OWNER`.

**Required for migrations:** Section B grants `vea_admin` **ALL** on schema `public` (including **CREATE**). Run **`db-migrate` as `vea_admin`** so new tables are owned by `vea_admin` and default privileges apply.

**Optional:** Section A (optional) in `bootstrap_roles.sql` transfers database/schema ownership to `vea_admin`. Skip it if grants are enough for your policy; do not fail bootstrap if ownership transfer is undesirable on Azure.

After each **`db-migrate`**, run bootstrap **Section C** then **Section D** (`schema_migrations` SELECT-only for `vea_app`; `interaction_events` INSERT+SELECT only).

---

## Firewall

Allow **every outbound IPv4** shown under **`vea-backend-sandbox`** → **Properties** → **Outbound IP addresses**. Add **`vea-backend-prototype`** outbound IPs when you are ready for production cutover.

No `0.0.0.0/0`, no “any Azure service”, no personal IPs. TLS: `sslmode=require`.

---

## Approved administration: `vea-backend-sandbox` SSH

Use the **sandbox App Service** for bootstrap SQL and `db-migrate`. Egress uses the sandbox outbound IPs above.

Flexible Server has **no** relied-on Portal query editor. From sandbox:

1. **SSH** — App Service → **Development Tools** → **SSH** (Linux).
2. **`psql`** — If missing: `apt-get update && apt-get install -y postgresql-client` (same session; sandbox image is Debian-based).
3. **Code** — Deploy the backend to sandbox (workflow or manual) so `backend/migrations` and `app.cli` exist under the site root, **or** upload only what you need via Kudu; production prototype can stay on the old build.

**Bootstrap SQL** (server administrator connection string, session env only):

- Section **A** on database `postgres`
- Section **B** on `vea_dev` (and `vea_study` later)
- Set passwords: `ALTER ROLE vea_admin|vea_app|vea_research WITH PASSWORD '…'`
- Section **A (optional)** only if you want ownership transfer

**Migrate** (as `vea_admin`):

```bash
cd /home/site/wwwroot   # or your deployed backend path
export VEA_ADMIN_DATABASE_URL='postgresql://vea_admin@<server>.postgres.database.azure.com:5432/vea_dev?sslmode=require'
python -m app.cli db-migrate
```

Then **`psql`** again on `vea_dev`: Section **C**, Section **D**.

**Verify app DB** (later on sandbox): set **`VEA_DATABASE_URL`** for `vea_app` → `vea_dev` in sandbox settings only; `GET /health` should show database ready.

GitHub Actions: **no** database URLs, **no** `db-migrate`.

---

## Stage 5A checklist (no production cutover)

1. Firewall: **sandbox** outbound IPs only (add prototype later).
2. PITR on (≥ 14 days retention).
3. `vea_dev` exists.
4. Sandbox SSH: Sections A + B (+ optional ownership); role passwords.
5. `db-migrate` on `vea_dev` as **`vea_admin`**.
6. Sections C + D; smoke-test `vea_app` (no DDL; no write to `schema_migrations`; no `UPDATE` on `interaction_events`).
7. **`vea-backend-prototype`**: no `VEA_DATABASE_URL` yet.
8. Repeat migrate path for **`vea_study`** when preparing the pilot.

---

## Stage 5B

Procedure, `/tmp` smoke, cutover and rollback: [stage-5b.md](stage-5b.md).

Do not set `VEA_DATABASE_URL` on `vea-backend-prototype` until that smoke and a private-port `/health` succeed. The public process on port 8000 stays as it is during the smoke.

---

## Rollback (short)

| Issue | Action |
|-------|--------|
| Bad prototype deploy | Redeploy previous build via `workflow_dispatch`. |
| Bad schema on empty `vea_dev` | PITR or drop objects and re-bootstrap. |
| Postgres enabled too early | Remove `VEA_DATABASE_URL` on prototype if the running build still works without DB. |

---

## Sign-off log

| Step | Date | Who | Notes |
|------|------|-----|-------|
| Firewall (sandbox outbound IPs) | | | |
| Bootstrap A + B on `vea_dev` | | | |
| `db-migrate` + C + D | | | |
| Sandbox `/health` | | | |
| Prototype cutover | | | |
| `vea_study` | | | |

---

## Related docs

[study-deployment-plan.md](study-deployment-plan.md) · [study-data-handling.md](study-data-handling.md) · [local-verification-checklist.md](local-verification-checklist.md)