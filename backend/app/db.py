"""PostgreSQL access: pool, transactions, migrations, schema check.

The running app uses VEA_DATABASE_URL (restricted role) and never applies DDL.
db-migrate uses VEA_ADMIN_DATABASE_URL.
"""

from __future__ import annotations

import logging
import os
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

logger = logging.getLogger("app.db")

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
_MIGRATION_NAME = re.compile(r"^(\d+)_.*\.sql$")
_ADVISORY_LOCK = 84611031

_pool: ConnectionPool | None = None
_schema_status: dict[str, Any] | None = None


def database_url() -> str:
    return os.getenv("VEA_DATABASE_URL", "").strip()


def admin_database_url() -> str:
    return os.getenv("VEA_ADMIN_DATABASE_URL", "").strip() or database_url()


def latest_migration_version() -> int:
    versions = [version for version, _path in _migration_files()]
    return max(versions) if versions else 0


def open_pool() -> None:
    """Open the app pool when VEA_DATABASE_URL is set. Does not migrate."""
    global _pool
    url = database_url()
    if not url or _pool is not None:
        return
    _pool = ConnectionPool(
        conninfo=url,
        min_size=0,
        max_size=10,
        timeout=5,
        reconnect_timeout=5,
        kwargs={"row_factory": dict_row, "connect_timeout": 5},
        open=True,
    )


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


def get_pool() -> ConnectionPool:
    if _pool is None:
        open_pool()
    if _pool is None:
        raise RuntimeError("VEA_DATABASE_URL is not set")
    return _pool


@contextmanager
def transaction() -> Iterator[psycopg.Connection]:
    with get_pool().connection() as conn:
        with conn.transaction():
            yield conn


def check_schema() -> dict[str, Any]:
    """Compare the database schema version with the shipped migration files.

    Never applies migrations. Caches the last result for /health.
    """
    global _schema_status
    if not database_url():
        _schema_status = {
            "configured": False,
            "connected": False,
            "ok": True,
            "schema_version": None,
            "expected_version": latest_migration_version(),
            "detail": "not configured",
        }
        return dict(_schema_status)

    expected = latest_migration_version()
    try:
        open_pool()
        with get_pool().connection() as conn:
            conn.execute("SELECT 1")
            present = conn.execute(
                """
                SELECT 1 AS present
                FROM information_schema.tables
                WHERE table_schema = 'public' AND table_name = 'schema_migrations'
                """
            ).fetchone()
            current = None
            if present:
                version_row = conn.execute(
                    "SELECT MAX(version) AS version FROM schema_migrations"
                ).fetchone()
                current = version_row["version"] if version_row else None
    except Exception as exc:
        logger.error("Database check failed: %s", exc)
        _schema_status = {
            "configured": True,
            "connected": False,
            "ok": False,
            "schema_version": None,
            "expected_version": expected,
            "detail": "database unavailable",
        }
        return dict(_schema_status)

    if current is None or int(current) < expected:
        detail = "schema is behind; run db-migrate"
        ok = False
    else:
        detail = "ready"
        ok = True
    _schema_status = {
        "configured": True,
        "connected": True,
        "ok": ok,
        "schema_version": int(current) if current is not None else None,
        "expected_version": expected,
        "detail": detail,
    }
    if not ok:
        logger.error("Database schema is not ready: %s", detail)
    return dict(_schema_status)


def schema_status() -> dict[str, Any]:
    if _schema_status is None:
        return check_schema()
    return dict(_schema_status)


def run_migrations() -> dict[str, Any]:
    """Apply pending SQL files with the admin connection. Safe to run twice."""
    url = admin_database_url()
    if not url:
        raise RuntimeError("VEA_ADMIN_DATABASE_URL or VEA_DATABASE_URL is not set")

    applied: list[str] = []
    with psycopg.connect(url, autocommit=False) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TIMESTAMPTZ NOT NULL
            )
            """
        )
        conn.commit()
        conn.execute("SELECT pg_advisory_lock(%s)", (_ADVISORY_LOCK,))
        try:
            rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
            done = {row[0] for row in rows}
            for version, path in _migration_files():
                if version in done:
                    continue
                for statement in _sql_statements(path.read_text(encoding="utf-8")):
                    conn.execute(statement)
                conn.execute(
                    """
                    INSERT INTO schema_migrations (version, name, applied_at)
                    VALUES (%s, %s, %s)
                    """,
                    (version, path.name, datetime.now(timezone.utc)),
                )
                conn.commit()
                applied.append(path.name)
            current = conn.execute("SELECT MAX(version) AS version FROM schema_migrations").fetchone()
            current_version = current[0] if current else None
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (_ADVISORY_LOCK,))
            conn.commit()

    return {
        "applied": applied,
        "schema_version": current_version,
        "expected_version": latest_migration_version(),
    }


def _sql_statements(script: str) -> list[str]:
    """Split a migration file on semicolons, keeping dollar-quoted blocks intact."""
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


def _migration_files() -> list[tuple[int, Path]]:
    if not MIGRATIONS_DIR.is_dir():
        return []
    found: list[tuple[int, Path]] = []
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        match = _MIGRATION_NAME.match(path.name)
        if match:
            found.append((int(match.group(1)), path))
    return found
