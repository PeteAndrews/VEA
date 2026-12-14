#!/usr/bin/env python3
"""Temporary Stage 5A PostgreSQL setup for Azure (vea_dev only).

Runs bootstrap_roles.sql sections via psycopg, then app.db.run_migrations, grants,
and read-only verification. Isolated from the running VEA app (see STAGE5A-SSH.md).

Passwords: prompted with getpass only; never written to disk or logged.
"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
BOOTSTRAP_SQL = SCRIPT_DIR / "bootstrap_roles.sql"
DEFAULT_BACKEND_ROOT = SCRIPT_DIR.parent.parent


def _sql_statements(script: str) -> list[str]:
    """Split SQL on semicolons (dollar-quoted blocks and -- comments)."""
    statements: list[str] = []
    buf: list[str] = []
    index = 0
    dollar: str | None = None
    in_single = False
    while index < len(script):
        char = script[index]
        if dollar is not None:
            if script.startswith(dollar, index):
                buf.append(dollar)
                index += len(dollar)
                dollar = None
                continue
            buf.append(char)
            index += 1
            continue
        if in_single:
            buf.append(char)
            if char == "'" and index + 1 < len(script) and script[index + 1] == "'":
                buf.append("'")
                index += 2
                continue
            if char == "'":
                in_single = False
            index += 1
            continue
        if char == "'":
            in_single = True
            buf.append(char)
            index += 1
            continue
        if char == "$":
            end = script.find("$", index + 1)
            tag = script[index + 1 : end] if end != -1 else ""
            if end != -1 and re.fullmatch(r"[A-Za-z0-9_]*", tag):
                dollar = script[index : end + 1]
                buf.append(dollar)
                index = end + 1
                continue
        if char == "-" and script.startswith("--", index):
            newline = script.find("\n", index)
            index = len(script) if newline == -1 else newline + 1
            continue
        if char == ";":
            text = "".join(buf).strip()
            if text:
                statements.append(text)
            buf = []
            index += 1
            continue
        buf.append(char)
        index += 1
    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


_SECTION_HEADER = re.compile(
    r"^--\s*=+\s*\n--\s*(Section\s+[A-Z](?:\s*\(optional\))?(?:\s+defaults)?\s*[—\-].*)",
    re.MULTILINE,
)


def _section_key(title: str) -> str | None:
    if title.startswith("Section A (optional)"):
        return "A_optional"
    if title.startswith("Section A"):
        return "A"
    if title.startswith("Section B defaults"):
        return "B_defaults"
    if title.startswith("Section B"):
        return "B"
    if title.startswith("Section C"):
        return "C"
    if title.startswith("Section D"):
        return "D"
    return None


def _load_bootstrap_sections(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8")
    matches = list(_SECTION_HEADER.finditer(text))
    sections: dict[str, str] = {}
    for idx, match in enumerate(matches):
        title = match.group(1).strip()
        key = _section_key(title)
        if key is None:
            continue
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        sections[key] = text[start:end]
    return sections


def _connect(host: str, port: int, user: str, password: str, dbname: str):
    import psycopg

    return psycopg.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        dbname=dbname,
        sslmode="require",
        connect_timeout=15,
    )


def _run_script(conn, sql_body: str, *, dry_run: bool) -> int:
    statements = _sql_statements(sql_body)
    if dry_run:
        print(f"  [dry-run] would run {len(statements)} statement(s)")
        return len(statements)
    with conn.cursor() as cur:
        for statement in statements:
            cur.execute(statement)
    conn.commit()
    return len(statements)


def _alter_role_password(cur, role: str, password: str) -> None:
    """ALTER ROLE does not accept bind parameters; use composed Literal."""
    import psycopg.sql as sql

    cur.execute(
        sql.SQL("ALTER ROLE {} WITH PASSWORD {}").format(sql.Identifier(role), sql.Literal(password))
    )


def _set_role_passwords(conn, roles: tuple[str, ...], *, dry_run: bool) -> dict[str, bool]:
    """Return which roles received a new password this run."""
    set_map: dict[str, bool] = {}
    for role in roles:
        pw = getpass.getpass(f"Password for role {role} (Enter to skip setting): ")
        if not pw:
            print(f"  skipped password for {role}")
            set_map[role] = False
            continue
        if dry_run:
            print(f"  [dry-run] would ALTER ROLE {role} WITH PASSWORD …")
            set_map[role] = True
            continue
        with conn.cursor() as cur:
            _alter_role_password(cur, role, pw)
        conn.commit()
        print(f"  set password for {role}")
        set_map[role] = True
    return set_map


def _build_admin_url(host: str, port: int, user: str, password: str, dbname: str) -> str:
    import psycopg.conninfo

    return psycopg.conninfo.make_conninfo(
        host=host,
        port=port,
        user=user,
        password=password,
        dbname=dbname,
        sslmode="require",
    )


def _strip_vea_env() -> None:
    for key in list(os.environ):
        if key.startswith("VEA_"):
            os.environ.pop(key, None)


def _validate_bundle(backend_root: Path) -> list[Path]:
    db_py = backend_root / "app" / "db.py"
    init_py = backend_root / "app" / "__init__.py"
    mig_dir = backend_root / "migrations"
    if not db_py.is_file():
        raise SystemExit(f"missing {db_py}")
    if not init_py.is_file():
        raise SystemExit(f"missing {init_py} (empty file is fine)")
    if not mig_dir.is_dir():
        raise SystemExit(f"missing {mig_dir}")
    migrations = sorted(mig_dir.glob("*.sql"))
    if not migrations:
        raise SystemExit(f"no .sql files in {mig_dir}")
    return migrations


def _planned_steps(command: str, *, transfer_ownership: bool) -> list[str]:
    steps: list[str] = []
    if command in ("bootstrap", "all"):
        steps.extend(
            [
                "bootstrap: Section A on database postgres (server administrator)",
                "bootstrap: ALTER ROLE passwords for vea_admin, vea_app, vea_research",
                f"bootstrap: Section B on vea_dev (server administrator)",
                "bootstrap: Section B defaults on vea_dev (connected as vea_admin)",
            ]
        )
        if transfer_ownership:
            steps.append("bootstrap: optional ownership ALTERs (Section A optional)")
    if command in ("migrate", "all"):
        steps.append("migrate: app.db.run_migrations via VEA_ADMIN_DATABASE_URL as vea_admin")
    if command in ("grants", "all"):
        steps.extend(
            [
                "grants: Section C on vea_dev (server administrator)",
                "grants: Section D on vea_dev (server administrator)",
            ]
        )
    if command in ("verify", "all"):
        steps.append(
            "verify: read-only schema_migrations catalog + has_*_privilege checks as vea_app"
        )
    return steps


def cmd_dry_run_report(args: argparse.Namespace, sections: dict[str, str]) -> None:
    """Validate local bundle and print planned work. No passwords or database I/O."""
    print("== dry-run (bundle check only; no passwords, no database) ==")
    backend = Path(args.backend_root).resolve()
    bootstrap = Path(args.bootstrap_sql).resolve()
    print(f"  backend-root: {backend}")
    print(f"  bootstrap-sql: {bootstrap}")
    print(
        f"  target host: {args.host}:{args.port} "
        f"admin-user={args.admin_user!r} database={args.database!r} sslmode=require"
    )
    _validate_bundle(backend)
    print("  bundle: app/db.py, app/__init__.py, migrations/*.sql present")
    for key in ("A", "B", "B_defaults", "C", "D"):
        count = len(_sql_statements(sections[key]))
        print(f"  bootstrap Section {key}: {count} SQL statement(s)")
    _strip_vea_env()
    root = str(backend)
    if root not in sys.path:
        sys.path.insert(0, root)
    from app.db import _migration_files, latest_migration_version

    migration_files = _migration_files()
    names = [path.name for _version, path in migration_files]
    print(f"  shipped migrations: {names} (latest version {latest_migration_version()})")
    try:
        import psycopg  # noqa: F401
        import psycopg_pool  # noqa: F401

        print("  psycopg + psycopg_pool: import ok")
    except ImportError as exc:
        print(f"  WARN: {exc} (pip install before live run)")

    subcommand = args.command
    print(f"  command: {subcommand}")
    for line in _planned_steps(subcommand, transfer_ownership=args.transfer_ownership):
        print(f"    -> {line}")


def cmd_bootstrap(
    args: argparse.Namespace,
    sections: dict[str, str],
    server_password: str,
    vea_admin_password: str | None,
) -> None:
    print("== bootstrap ==")
    with _connect(args.host, args.port, args.admin_user, server_password, "postgres") as conn:
        n = _run_script(conn, sections["A"], dry_run=False)
        print(f"  Section A on postgres: {n} statement(s)")
        _set_role_passwords(conn, ("vea_admin", "vea_app", "vea_research"), dry_run=False)
        if args.transfer_ownership and "A_optional" in sections:
            optional = sections["A_optional"]
            uncommented = "\n".join(
                line for line in optional.splitlines() if line.strip() and not line.strip().startswith("--")
            )
            if uncommented.strip():
                n = _run_script(conn, uncommented, dry_run=False)
                print(f"  Section A (optional) on postgres: {n} statement(s)")

    with _connect(args.host, args.port, args.admin_user, server_password, args.database) as conn:
        n = _run_script(conn, sections["B"], dry_run=False)
        print(f"  Section B on {args.database}: {n} statement(s)")
        if args.transfer_ownership and "A_optional" in sections:
            schema_lines = [
                line
                for line in sections["A_optional"].splitlines()
                if "ALTER SCHEMA" in line and not line.strip().startswith("--")
            ]
            if schema_lines:
                n = _run_script(conn, "\n".join(schema_lines), dry_run=False)
                print(f"  schema ownership on {args.database}: {n} statement(s)")

    if "B_defaults" not in sections:
        raise SystemExit("missing Section B defaults in bootstrap SQL")

    admin_pw = vea_admin_password
    if not admin_pw:
        admin_pw = getpass.getpass("vea_admin password (for default privileges): ")
    if admin_pw:
        with _connect(args.host, args.port, "vea_admin", admin_pw, args.database) as conn:
            n = _run_script(conn, sections["B_defaults"], dry_run=False)
            print(f"  Section B defaults as vea_admin: {n} statement(s)")
    else:
        print("  WARN: skipped Section B defaults (no vea_admin password)")


def cmd_grants(
    args: argparse.Namespace,
    sections: dict[str, str],
    server_password: str,
) -> None:
    print("== grants (C + D) ==")
    with _connect(args.host, args.port, args.admin_user, server_password, args.database) as conn:
        n = _run_script(conn, sections["C"], dry_run=False)
        print(f"  Section C: {n} statement(s)")
        n = _run_script(conn, sections["D"], dry_run=False)
        print(f"  Section D: {n} statement(s)")


def cmd_migrate(args: argparse.Namespace, vea_admin_password: str) -> dict:
    print("== db-migrate ==")
    _strip_vea_env()
    backend = Path(args.backend_root).resolve()
    if str(backend) not in sys.path:
        sys.path.insert(0, str(backend))
    os.environ["VEA_ADMIN_DATABASE_URL"] = _build_admin_url(
        args.host,
        args.port,
        "vea_admin",
        vea_admin_password,
        args.database,
    )
    from app.db import run_migrations

    return run_migrations()


def _require_privilege(cur, label: str, ok: bool) -> None:
    if not ok:
        raise SystemExit(f"  FAIL: {label}")


def cmd_verify(
    args: argparse.Namespace,
    vea_admin_password: str,
    vea_app_password: str,
) -> None:
    """Read-only checks: migration catalog and has_*_privilege only."""
    print("== verify (read-only) ==")
    _strip_vea_env()
    backend = Path(args.backend_root).resolve()
    if str(backend) not in sys.path:
        sys.path.insert(0, str(backend))
    from app.db import _migration_files, latest_migration_version

    expected_files = _migration_files()
    expected_versions = {version for version, _path in expected_files}
    expected_max = latest_migration_version()

    with _connect(args.host, args.port, "vea_admin", vea_admin_password, args.database) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT EXISTS (SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = 'public' AND table_name = 'schema_migrations')"
            )
            if not cur.fetchone()[0]:
                raise SystemExit("  FAIL: schema_migrations table missing (run migrate)")
            cur.execute("SELECT version, name FROM schema_migrations ORDER BY version")
            rows = cur.fetchall()
            applied_versions = {row[0] for row in rows}
            max_applied = max(applied_versions) if applied_versions else None
            print(f"  schema_migrations rows: {len(rows)}, max version: {max_applied}")
            if applied_versions != expected_versions:
                missing = expected_versions - applied_versions
                extra = applied_versions - expected_versions
                raise SystemExit(
                    f"  FAIL: migration set mismatch (missing={sorted(missing)}, extra={sorted(extra)})"
                )
            if max_applied != expected_max:
                raise SystemExit(f"  FAIL: max version {max_applied} != expected {expected_max}")
            for version, path in expected_files:
                names = [r[1] for r in rows if r[0] == version]
                if path.name not in names:
                    raise SystemExit(f"  FAIL: version {version} name mismatch (expected {path.name})")
    print(f"  all shipped migrations recorded ({expected_max})")

    with _connect(args.host, args.port, "vea_app", vea_app_password, args.database) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT has_schema_privilege(current_user, 'public', 'CREATE')")
            _require_privilege(cur, "vea_app has CREATE on public", cur.fetchone()[0] is False)

            cur.execute("SELECT to_regclass('public.schema_migrations') IS NOT NULL")
            if cur.fetchone()[0]:
                for priv, allowed in (
                    ("SELECT", True),
                    ("INSERT", False),
                    ("UPDATE", False),
                    ("DELETE", False),
                ):
                    cur.execute(
                        "SELECT has_table_privilege(current_user, 'public.schema_migrations', %s)",
                        (priv,),
                    )
                    ok = cur.fetchone()[0] is allowed
                    _require_privilege(
                        cur, f"schema_migrations {priv} for vea_app (want {allowed})", ok
                    )
                print("  schema_migrations privileges for vea_app (ok)")

            cur.execute("SELECT to_regclass('public.interaction_events') IS NOT NULL")
            if cur.fetchone()[0]:
                for priv, allowed in (
                    ("SELECT", True),
                    ("INSERT", True),
                    ("UPDATE", False),
                    ("DELETE", False),
                ):
                    cur.execute(
                        "SELECT has_table_privilege(current_user, 'public.interaction_events', %s)",
                        (priv,),
                    )
                    ok = cur.fetchone()[0] is allowed
                    _require_privilege(
                        cur, f"interaction_events {priv} for vea_app (want {allowed})", ok
                    )
                print("  interaction_events privileges for vea_app (ok)")

    print("== verify OK ==")
    print("  idempotency: re-run `migrate` manually; applied list should be empty")


def _prompt_server_password() -> str:
    pw = getpass.getpass("Server administrator password: ")
    if not pw:
        raise SystemExit("password required")
    return pw


def _prompt_vea_admin_password() -> str:
    pw = getpass.getpass("vea_admin password: ")
    if not pw:
        raise SystemExit("password required")
    return pw


def _prompt_vea_app_password() -> str:
    pw = getpass.getpass("vea_app password (for verify): ")
    if not pw:
        raise SystemExit("password required")
    return pw


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 5A Azure PostgreSQL setup (vea_dev)")
    parser.add_argument("--host", required=True, help="e.g. vea-postgres.postgres.database.azure.com")
    parser.add_argument("--port", type=int, default=5432)
    parser.add_argument(
        "--admin-user",
        default="veaadmin",
        help="Server administrator login (use user@server form if required by Azure)",
    )
    parser.add_argument("--database", default="vea_dev", help="Target database (Stage 5A: vea_dev only)")
    parser.add_argument(
        "--backend-root",
        default=str(DEFAULT_BACKEND_ROOT),
        help="Path to backend/ (contains app/db.py and migrations/)",
    )
    parser.add_argument(
        "--bootstrap-sql",
        default=str(BOOTSTRAP_SQL),
        help="Path to bootstrap_roles.sql",
    )
    parser.add_argument("--transfer-ownership", action="store_true", help="Run optional ownership ALTERs")
    parser.add_argument(
        "command",
        choices=("bootstrap", "migrate", "grants", "verify", "all"),
        help="bootstrap | migrate | grants | verify | all",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate bundle and list planned steps only (no passwords, no database)",
    )
    args = parser.parse_args()

    if args.database != "vea_dev":
        raise SystemExit("Stage 5A script is restricted to vea_dev only")

    bootstrap_path = Path(args.bootstrap_sql)
    if not bootstrap_path.is_file():
        raise SystemExit(f"bootstrap SQL not found: {bootstrap_path}")

    sections = _load_bootstrap_sections(bootstrap_path)
    for key in ("A", "B", "B_defaults", "C", "D"):
        if key not in sections:
            raise SystemExit(f"missing section {key} in {bootstrap_path}")

    if args.dry_run:
        cmd_dry_run_report(args, sections)
        print("dry-run ok")
        return 0

    needs_server = args.command in ("bootstrap", "grants", "all")
    server_password = _prompt_server_password() if needs_server else ""

    vea_admin_password = ""
    if args.command in ("migrate", "verify", "all"):
        vea_admin_password = _prompt_vea_admin_password()

    if args.command in ("bootstrap", "all"):
        cmd_bootstrap(
            args,
            sections,
            server_password,
            vea_admin_password if args.command == "all" else None,
        )

    if args.command in ("migrate", "all"):
        result = cmd_migrate(args, vea_admin_password)
        if result:
            print(f"  applied: {result.get('applied')}")
            print(f"  schema_version: {result.get('schema_version')}")

    if args.command in ("grants", "all"):
        cmd_grants(args, sections, server_password)

    if args.command in ("verify", "all"):
        vea_app_password = _prompt_vea_app_password()
        cmd_verify(args, vea_admin_password, vea_app_password)

    print("done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())