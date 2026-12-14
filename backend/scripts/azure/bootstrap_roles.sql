-- VEA Azure PostgreSQL role and database permissions (no passwords in this file).
--
-- Run from an approved Azure-hosted admin path only (see docs/azure-runbook.md).
-- Do not run from personal laptops against AQA's server.
--
-- Prerequisites:
--   - Azure Database for PostgreSQL Flexible Server (PostgreSQL 16).
--   - Server administrator login (the account created with the server). Custom roles
--     such as vea_admin are not superusers and cannot run ownership transfer themselves.
--   - Databases vea_dev and (when preparing the pilot) vea_study already exist.
--   - vea_test is local-only and is not provisioned on this server.
--
-- Passwords: set separately after creating roles, e.g.
--   ALTER ROLE vea_admin WITH PASSWORD '<stored-in-key-vault>';
-- Store connection strings in App Service / Key Vault; never commit them.
--
-- Order:
--   1. Section A on database postgres (server administrator only).
--   2. Section B on each application database (server administrator).
--   3. Section B defaults on each application database (connect as vea_admin).
--   4. Section A (optional) ownership, if used (server administrator).
--   5. db-migrate per database (vea_admin).
--   6. Section C then Section D (server administrator; repeat D after later migrates).

-- =============================================================================
-- Section A — server-wide roles (connect to database: postgres)
-- Run as the Flexible Server administrator, not as vea_admin.
-- =============================================================================

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'vea_admin') THEN
        CREATE ROLE vea_admin WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE INHERIT;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'vea_app') THEN
        CREATE ROLE vea_app WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE INHERIT;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'vea_research') THEN
        CREATE ROLE vea_research WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE INHERIT;
    END IF;
END $$;

-- Database connect: repeat for each Azure-hosted app database (not vea_test).
GRANT CONNECT ON DATABASE vea_dev TO vea_admin, vea_app, vea_research;

-- When creating vea_study for the pilot, also run:
-- GRANT CONNECT ON DATABASE vea_study TO vea_admin, vea_app, vea_research;

-- =============================================================================
-- Section A (optional) — ownership transfer on PostgreSQL 16 / Azure Flexible Server
-- Requires the Flexible Server administrator (or current owner). Custom roles cannot
-- run these themselves. NOT required for migrations if Section B is applied and
-- db-migrate connects as vea_admin (objects are then owned by vea_admin).
-- Uncomment only if your policy wants vea_admin named as database/schema owner.
-- =============================================================================
-- ALTER DATABASE vea_dev OWNER TO vea_admin;
-- ALTER DATABASE vea_study OWNER TO vea_admin;
-- (on vea_dev / vea_study connection:)
-- ALTER SCHEMA public OWNER TO vea_admin;

-- =============================================================================
-- Section B — per-database schema rights (connect to: vea_dev or vea_study)
-- Run as server administrator on each application database. This section is required.
-- =============================================================================

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT ALL ON SCHEMA public TO vea_admin;

GRANT USAGE ON SCHEMA public TO vea_app;
GRANT USAGE ON SCHEMA public TO vea_research;

REVOKE CREATE ON SCHEMA public FROM vea_app;
REVOKE CREATE ON SCHEMA public FROM vea_research;

-- =============================================================================
-- Section B defaults — default privileges (connect to vea_dev or vea_study as vea_admin)
-- ALTER DEFAULT PRIVILEGES FOR ROLE vea_admin must run as vea_admin (or a superuser).
-- =============================================================================

ALTER DEFAULT PRIVILEGES FOR ROLE vea_admin IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO vea_app;
ALTER DEFAULT PRIVILEGES FOR ROLE vea_admin IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO vea_app;
ALTER DEFAULT PRIVILEGES FOR ROLE vea_admin IN SCHEMA public
    GRANT SELECT ON TABLES TO vea_research;

-- =============================================================================
-- Section C — after db-migrate (connect to same application database)
-- Re-apply grants on existing tables if roles were created before first migrate.
-- Run Section D immediately after.
-- =============================================================================

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'vea_app') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO vea_app;
        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO vea_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'vea_research') THEN
        GRANT SELECT ON ALL TABLES IN SCHEMA public TO vea_research;
    END IF;
END $$;

-- =============================================================================
-- Section D — least-privilege overrides for vea_app (after Section C; repeat after
-- every db-migrate that adds tables). App reads schema version only; interaction log
-- is append-only at the database layer.
-- =============================================================================

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = 'schema_migrations'
    ) THEN
        REVOKE ALL ON TABLE schema_migrations FROM vea_app;
        GRANT SELECT ON TABLE schema_migrations TO vea_app;
    END IF;
    IF EXISTS (
        SELECT 1 FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = 'interaction_events'
    ) THEN
        REVOKE ALL ON TABLE interaction_events FROM vea_app;
        GRANT SELECT, INSERT ON TABLE interaction_events TO vea_app;
    END IF;
END $$;