"""Study configuration loading."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

EXPERIENCE_BY_CONDITION = {
    "vea": "vea_marking",
    "control": "control_placeholder",
    "baseline": "control_placeholder",
}


def config_root(project_root: str | Path | None = None) -> Path:
    root = Path(project_root or Path.cwd())
    return root / "config" / "studies"


def load_study_config(study_id: str, project_root: str | Path | None = None) -> dict[str, Any]:
    path = config_root(project_root) / f"{study_id}.json"
    if not path.is_file():
        raise FileNotFoundError(f"Study config not found: {path}")
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def participants_path(study_id: str, project_root: str | Path | None = None) -> Path:
    return config_root(project_root) / f"{study_id}-participants.json"


def tokens_path(study_id: str, project_root: str | Path | None = None) -> Path:
    return config_root(project_root) / f"{study_id}-tokens.json"


def load_participants_config(study_id: str, project_root: str | Path | None = None) -> dict[str, Any]:
    path = participants_path(study_id, project_root)
    if not path.is_file():
        raise FileNotFoundError(f"Participants file not found: {path}")
    with path.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    if payload.get("study_id") and payload["study_id"] != study_id:
        raise ValueError(
            f"Participants file study_id mismatch: {payload['study_id']} != {study_id}"
        )
    return payload


def load_tokens_config(study_id: str, project_root: str | Path | None = None) -> dict[str, Any]:
    path = tokens_path(study_id, project_root)
    if not path.is_file():
        return {"study_id": study_id, "participants": []}
    with path.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    if payload.get("study_id") and payload["study_id"] != study_id:
        raise ValueError(f"Tokens file study_id mismatch: {payload['study_id']} != {study_id}")
    return payload


def _token_map(payload: dict[str, Any]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for entry in payload.get("participants", []):
        participant_id = str(entry.get("participant_id") or "").strip()
        token = str(entry.get("token") or "").strip()
        if participant_id and token:
            mapping[participant_id] = token
    return mapping


def token_by_participant_id(study_id: str, project_root: str | Path | None = None) -> dict[str, str]:
    return _token_map(load_tokens_config(study_id, project_root))


def token_map_from_file(path: str | Path, study_id: str) -> dict[str, str]:
    """Load participant_id to token from an explicit file. Does not log token values."""
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"Tokens file not found: {file_path}")
    with file_path.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    if payload.get("study_id") and payload["study_id"] != study_id:
        raise ValueError(f"Tokens file study_id mismatch: {payload['study_id']} != {study_id}")
    return _token_map(payload)


def find_participant_by_token(
    token: str,
    project_root: str | Path | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Return (study_id, participant entry) using gitignored tokens + assignments files."""
    cleaned = token.strip()
    if not cleaned:
        return None

    for path in sorted(config_root(project_root).glob("*-participants.json")):
        study_id = path.name.removesuffix("-participants.json")
        with path.open(encoding="utf-8") as handle:
            payload = json.load(handle)
        study_id = payload.get("study_id") or study_id
        entries = {str(item.get("participant_id")): item for item in payload.get("participants", [])}
        tokens_payload = load_tokens_config(study_id, project_root)
        for token_entry in tokens_payload.get("participants", []):
            entry_token = str(token_entry.get("token") or "").strip()
            if entry_token != cleaned:
                continue
            participant_id = str(token_entry.get("participant_id") or "").strip()
            base = entries.get(participant_id)
            if base is None:
                continue
            return study_id, base

        for entry in payload.get("participants", []):
            entry_token = str(entry.get("token") or "").strip()
            if entry_token == cleaned:
                return study_id, entry
    return None


def subject_assessment_order(
    study_config: dict[str, Any],
    subject: str,
) -> list[str] | None:
    subjects = study_config.get("subjects") or {}
    entry = subjects.get(subject) or subjects.get(subject.strip().lower())
    if not entry:
        return None
    order = entry.get("assessment_order")
    if order is None:
        return None
    return list(order)


def experience_for_condition(condition: str, study_config: dict[str, Any] | None = None) -> str:
    profiles = (study_config or {}).get("condition_profiles") or EXPERIENCE_BY_CONDITION
    experience = profiles.get(condition)
    if experience is None:
        raise ValueError(f"Unknown condition: {condition}")
    return experience
