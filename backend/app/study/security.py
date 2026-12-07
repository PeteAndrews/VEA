"""Study mode flags and login throttling."""

from __future__ import annotations

import os
import time
from threading import Lock

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FAIL_LOCK = Lock()
_FAIL_COUNTS: dict[str, tuple[int, float]] = {}
_MAX_FAILURES_BEFORE_DELAY = 3
_BASE_DELAY_SECONDS = 0.5
_MAX_DELAY_SECONDS = 3.0


def study_mode_enabled() -> bool:
    return os.getenv("VEA_STUDY_MODE", "").strip().lower() in _TRUTHY


def study_session_ttl_hours() -> int:
    raw = os.getenv("VEA_STUDY_SESSION_HOURS", "12").strip()
    try:
        hours = int(raw)
    except ValueError:
        hours = 12
    return max(1, min(hours, 168))


def study_session_cookie_max_age() -> int:
    return study_session_ttl_hours() * 3600


def min_study_token_length() -> int:
    if study_mode_enabled():
        return 24
    return 8


def record_failed_login(client_key: str) -> None:
    now = time.monotonic()
    with _FAIL_LOCK:
        count, _window = _FAIL_COUNTS.get(client_key, (0, now))
        _FAIL_COUNTS[client_key] = (count + 1, now)


def login_delay_seconds(client_key: str) -> float:
    with _FAIL_LOCK:
        count, _window = _FAIL_COUNTS.get(client_key, (0, time.monotonic()))
    if count < _MAX_FAILURES_BEFORE_DELAY:
        return 0.0
    extra = min(count - _MAX_FAILURES_BEFORE_DELAY + 1, 6)
    return min(_BASE_DELAY_SECONDS * extra, _MAX_DELAY_SECONDS)


def clear_login_failures(client_key: str) -> None:
    with _FAIL_LOCK:
        _FAIL_COUNTS.pop(client_key, None)


def client_key_for_request(*, host: str | None, client: str | None) -> str:
    return f"{host or 'unknown'}:{client or 'unknown'}"