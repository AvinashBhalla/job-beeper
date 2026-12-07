"""Tenant-owned candidate preferences and per-user evaluation storage."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from v2.sqlite_store import DB_LOCK, connect as connect_sqlite

PREFERENCE_DEFAULTS: dict[str, Any] = {
    "target_roles": [],
    "locations": [],
    "skills": [],
    # Off means selected skills contribute to the score; on requires at least
    # one selected skill to be present before a job is considered a match.
    "skills_must_match": False,
    "candidate_experience_years": None,
    "min_experience_years": None,
    # Until the user configures an experience range in the UI, stay permissive.
    # A hidden three-year cap would silently exclude senior roles for new users.
    "max_experience_years": 30.0,
    "match_threshold": 55,
    "title_exclude": [],
    "excluded_role_terms": [],
    "remote_only": False,
    # Remote roles can be global while selected Hybrid/On-site roles continue
    # to use the user's configured locations.
    "remote_worldwide": False,
    "work_mode_locations": {},
    "hybrid_includes_onsite_locations": False,
    "hybrid_excluded_onsite_locations": [],
    "work_modes": [],
    "max_age_hours": 72,
}

_LIST_FIELDS = {
    "target_roles", "locations", "skills", "title_exclude", "excluded_role_terms", "work_modes",
    "hybrid_excluded_onsite_locations",
}
_NUMBER_FIELDS = {
    "candidate_experience_years", "min_experience_years", "max_experience_years"
}
_ALLOWED_FIELDS = set(PREFERENCE_DEFAULTS)
_WORK_MODE_LABELS = {"remote": "Remote", "hybrid": "Hybrid", "on-site": "On-site", "onsite": "On-site"}
_WORK_MODES = ("Remote", "Hybrid", "On-site")
_WORLDWIDE_LOCATION = "Anywhere in the World"


def _legacy_work_mode_locations(preferences: dict[str, Any]) -> dict[str, list[str]]:
    """Map the former shared location list to every selected work mode."""
    locations = preferences.get("locations") or []
    modes = preferences.get("work_modes") or []
    if not locations and not preferences.get("remote_worldwide") and not (
        preferences.get("remote_only") and "Remote" in modes
    ):
        # An empty legacy scope used to mean unrestricted geography. Keep it
        # distinguishable from an explicitly configured per-mode scope.
        return {}
    result = {mode: [] for mode in _WORK_MODES}
    for mode in modes:
        canonical = _WORK_MODE_LABELS.get(str(mode).strip().casefold())
        if not canonical:
            continue
        if canonical == "Remote" and (
            preferences.get("remote_worldwide")
            or (preferences.get("remote_only") and not locations)
        ):
            result[canonical] = [_WORLDWIDE_LOCATION]
        else:
            result[canonical] = list(locations)
    return result


def _unique_location_values(values: list[str]) -> list[str]:
    unique: list[str] = []
    for value in values:
        if value.casefold() not in {item.casefold() for item in unique}:
            unique.append(value)
    return unique


def preferences_complete(preferences: dict[str, Any]) -> bool:
    """Roles and at least one work mode are required; locations are optional."""
    return bool(preferences.get("target_roles") and preferences.get("work_modes"))


def _connect(db_path: Path) -> sqlite3.Connection:
    conn = connect_sqlite(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_preferences(payload: dict[str, Any], require_complete: bool = True) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Preferences must be a JSON object.")
    unknown = set(payload) - _ALLOWED_FIELDS
    if unknown:
        raise ValueError(f"Unsupported preference fields: {', '.join(sorted(unknown))}.")

    result = {**PREFERENCE_DEFAULTS, **payload}
    if not isinstance(result.get("skills_must_match"), bool):
        raise ValueError("skills_must_match must be true or false.")
    if not isinstance(result.get("remote_worldwide"), bool):
        raise ValueError("remote_worldwide must be true or false.")
    if not isinstance(result.get("hybrid_includes_onsite_locations"), bool):
        raise ValueError("hybrid_includes_onsite_locations must be true or false.")
    for field in _LIST_FIELDS:
        value = result.get(field)
        if value is None:
            value = []
        if not isinstance(value, list) or len(value) > 100:
            raise ValueError(f"{field} must be a list containing at most 100 strings.")
        normalized = []
        for item in value:
            if not isinstance(item, str) or not item.strip() or len(item.strip()) > 120:
                raise ValueError(f"{field} must contain only non-empty strings of at most 120 characters.")
            cleaned = item.strip()
            if cleaned.casefold() not in {existing.casefold() for existing in normalized}:
                normalized.append(cleaned)
        result[field] = normalized

    if result["skills_must_match"] and not result["skills"]:
        raise ValueError("Select at least one skill before requiring a skill match.")

    allowed_modes = {"remote": "Remote", "hybrid": "Hybrid", "on-site": "On-site", "onsite": "On-site"}
    normalized_modes = []
    for mode in result["work_modes"]:
        canonical = allowed_modes.get(mode.casefold())
        if canonical is None:
            raise ValueError("work_modes must contain Remote, Hybrid, or On-site.")
        if canonical not in normalized_modes:
            normalized_modes.append(canonical)
    result["work_modes"] = normalized_modes
    if result["remote_worldwide"] and "Remote" not in normalized_modes:
        raise ValueError("remote_worldwide requires Remote to be a selected work mode.")

    has_mode_locations = "work_mode_locations" in payload and payload.get("work_mode_locations") != {}
    raw_mode_locations = payload.get("work_mode_locations")
    if not has_mode_locations:
        mode_locations = _legacy_work_mode_locations(result)
    else:
        if not isinstance(raw_mode_locations, dict):
            raise ValueError("work_mode_locations must map each work mode to a list of locations.")
        mode_locations = {mode: [] for mode in _WORK_MODES}
        for raw_mode, values in raw_mode_locations.items():
            canonical_mode = _WORK_MODE_LABELS.get(str(raw_mode).strip().casefold())
            if canonical_mode is None:
                raise ValueError("work_mode_locations contains an unsupported work mode.")
            if not isinstance(values, list) or len(values) > 100:
                raise ValueError(f"Locations for {canonical_mode} must be a list of at most 100 values.")
            cleaned_values: list[str] = []
            for item in values:
                if not isinstance(item, str) or not item.strip() or len(item.strip()) > 120:
                    raise ValueError(f"Locations for {canonical_mode} must contain short, non-empty strings.")
                cleaned_values.append(item.strip())
            cleaned_values = _unique_location_values(cleaned_values)
            if any(value.casefold() == _WORLDWIDE_LOCATION.casefold() for value in cleaned_values):
                if len(cleaned_values) != 1:
                    raise ValueError(f"Choose either Anywhere in the World or specific {canonical_mode} locations.")
                cleaned_values = [_WORLDWIDE_LOCATION]
            mode_locations[canonical_mode] = cleaned_values

        for mode in normalized_modes:
            if not mode_locations[mode]:
                raise ValueError(f"Choose locations or Anywhere in the World for {mode} jobs.")

        # Keep the former shared fields as compatibility aliases while the UI
        # and older integrations migrate to per-mode scopes.
        result["remote_worldwide"] = "Remote" in normalized_modes and mode_locations["Remote"] == [_WORLDWIDE_LOCATION]
        result["locations"] = _unique_location_values([
            location
            for mode in normalized_modes
            for location in mode_locations[mode]
            if location.casefold() != _WORLDWIDE_LOCATION.casefold()
        ])
    result["work_mode_locations"] = mode_locations
    if result["hybrid_includes_onsite_locations"]:
        if not {"On-site", "Hybrid"}.issubset(normalized_modes):
            raise ValueError("Including On-site locations in Hybrid requires both work modes to be selected.")
        onsite_values = {value.casefold() for value in mode_locations.get("On-site", [])}
        hybrid_values = {value.casefold() for value in mode_locations.get("Hybrid", [])}
        if not onsite_values.intersection(hybrid_values) and not (
            onsite_values and _WORLDWIDE_LOCATION.casefold() in hybrid_values
        ):
            raise ValueError("Keep at least one On-site location selected in Hybrid or turn off location sharing.")
        excluded_values = {value.casefold() for value in result["hybrid_excluded_onsite_locations"]}
        if not excluded_values.issubset(onsite_values) or excluded_values.intersection(hybrid_values):
            raise ValueError("Hybrid location exclusions must be On-site locations removed from Hybrid.")
    else:
        result["hybrid_excluded_onsite_locations"] = []

    for field in _NUMBER_FIELDS:
        value = result.get(field)
        if value is None and field != "max_experience_years":
            continue
        if isinstance(value, bool):
            raise ValueError(f"{field} must be a number or null.")
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{field} must be a number or null.") from None
        maximum = 70 if field == "candidate_experience_years" else 30
        if not 0 <= number <= maximum:
            raise ValueError(f"{field} must be between 0 and {maximum}.")
        result[field] = number

    if result["min_experience_years"] is not None and result["min_experience_years"] > result["max_experience_years"]:
        raise ValueError("Minimum job experience cannot exceed maximum experience.")

    threshold = result.get("match_threshold")
    if isinstance(threshold, bool):
        raise ValueError("match_threshold must be an integer between 0 and 100.")
    if isinstance(threshold, float) and not threshold.is_integer():
        raise ValueError("match_threshold must be an integer between 0 and 100.")
    try:
        threshold = int(threshold)
    except (TypeError, ValueError):
        raise ValueError("match_threshold must be an integer between 0 and 100.") from None
    if not 0 <= threshold <= 100:
        raise ValueError("match_threshold must be an integer between 0 and 100.")
    result["match_threshold"] = threshold

    max_age = result.get("max_age_hours")
    if isinstance(max_age, bool):
        raise ValueError("max_age_hours must be an integer between 1 and 720.")
    if isinstance(max_age, float) and not max_age.is_integer():
        raise ValueError("max_age_hours must be an integer between 1 and 720.")
    try:
        max_age = int(max_age)
    except (TypeError, ValueError):
        raise ValueError("max_age_hours must be an integer between 1 and 720.") from None
    if not 1 <= max_age <= 720:
        raise ValueError("max_age_hours must be an integer between 1 and 720.")
    result["max_age_hours"] = max_age

    if not isinstance(result.get("remote_only"), bool):
        raise ValueError("remote_only must be a boolean.")

    if require_complete:
        if not result["target_roles"]:
            raise ValueError("At least one target role is required before accessing the job feed.")
        if not result["work_modes"]:
            raise ValueError("Choose one or more work modes before accessing the job feed.")
    return result


def _decode_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    try:
        parsed = json.loads(row["preferences_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    preferences = {**PREFERENCE_DEFAULTS, **parsed}
    if "work_mode_locations" not in parsed:
        preferences["work_mode_locations"] = _legacy_work_mode_locations(preferences)
    preferences["onboarding_complete"] = preferences_complete(preferences)
    preferences["version"] = int(row["version"])
    preferences["updated_at"] = row["updated_at"]
    return preferences


def init_preferences_schema(db_path: Path) -> None:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS user_preferences (
                user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                preferences_json TEXT NOT NULL DEFAULT '{}',
                version INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS user_job_evaluations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                preference_fingerprint TEXT NOT NULL,
                evaluated_at TEXT NOT NULL,
                match INTEGER NOT NULL,
                score INTEGER NOT NULL,
                reasons_json TEXT NOT NULL DEFAULT '[]',
                experience_min_years REAL,
                experience_max_years REAL,
                alertable INTEGER NOT NULL DEFAULT 0,
                alertability_reasons_json TEXT NOT NULL DEFAULT '[]',
                relevant INTEGER NOT NULL DEFAULT 0,
                relevance_reasons_json TEXT NOT NULL DEFAULT '[]',
                UNIQUE(user_id, job_id)
            );
            CREATE INDEX IF NOT EXISTS idx_user_job_evaluations_feed
                ON user_job_evaluations(user_id, match, evaluated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_user_job_evaluations_fingerprint
                ON user_job_evaluations(user_id, preference_fingerprint);
            CREATE TABLE IF NOT EXISTS user_job_evaluation_initializations (
                user_id INTEGER PRIMARY KEY REFERENCES user_preferences(user_id) ON DELETE CASCADE,
                preference_fingerprint TEXT NOT NULL,
                initialized_at TEXT NOT NULL
            );
            """
        )
        columns = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(user_job_evaluations)")
        }
        if "relevant" not in columns:
            conn.execute(
                "ALTER TABLE user_job_evaluations ADD COLUMN relevant INTEGER NOT NULL DEFAULT 0"
            )
        if "relevance_reasons_json" not in columns:
            conn.execute(
                "ALTER TABLE user_job_evaluations ADD COLUMN relevance_reasons_json TEXT NOT NULL DEFAULT '[]'"
            )
        conn.execute(
            """CREATE INDEX IF NOT EXISTS idx_user_job_evaluations_relevant
               ON user_job_evaluations(user_id, relevant, preference_fingerprint, evaluated_at DESC)"""
        )
        conn.execute(
            """CREATE INDEX IF NOT EXISTS idx_user_job_evaluations_personalized_feed
               ON user_job_evaluations(user_id, preference_fingerprint, relevant, job_id)"""
        )


def ensure_user_preferences(db_path: Path, user_id: int) -> None:
    """Create empty defaults once, during account provisioning rather than reads."""
    timestamp = _timestamp()
    with DB_LOCK, _connect(Path(db_path)) as conn:
        conn.execute(
            """INSERT INTO user_preferences(user_id, preferences_json, version, created_at, updated_at)
               VALUES (?, '{}', 0, ?, ?) ON CONFLICT(user_id) DO NOTHING""",
            (int(user_id), timestamp, timestamp),
        )


def get_user_preferences(db_path: Path, user_id: int) -> dict[str, Any]:
    """Read preferences without acquiring a SQLite write lock."""
    with _connect(Path(db_path)) as conn:
        row = conn.execute(
            "SELECT preferences_json, version, updated_at FROM user_preferences WHERE user_id=?",
            (int(user_id),),
        ).fetchone()
    if row is None:
        return {
            **PREFERENCE_DEFAULTS,
            "onboarding_complete": False,
            "version": 0,
            "updated_at": None,
        }
    return _decode_row(row)


def save_user_preferences(db_path: Path, user_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    validated = _validate_preferences(payload, require_complete=True)
    serialized = json.dumps(validated, sort_keys=True, ensure_ascii=False)
    timestamp = _timestamp()
    with DB_LOCK, _connect(Path(db_path)) as conn:
        conn.execute(
            """INSERT INTO user_preferences(user_id, preferences_json, version, created_at, updated_at)
               VALUES (?, ?, 1, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET
                 preferences_json=excluded.preferences_json,
                 version=user_preferences.version + 1,
                 updated_at=excluded.updated_at""",
            (int(user_id), serialized, timestamp, timestamp),
        )
        row = conn.execute(
            "SELECT preferences_json, version, updated_at FROM user_preferences WHERE user_id=?",
            (int(user_id),),
        ).fetchone()
    decoded = _decode_row(row)
    if decoded is None:
        raise ValueError("User account does not exist.")
    return decoded


def migrate_first_admin_preferences(db_path: Path, global_config: dict[str, Any]) -> bool:
    """Copy the old global candidate profile to the first admin exactly once."""
    candidate = {key: global_config[key] for key in _ALLOWED_FIELDS if key in global_config}
    # Existing production config is expected to have a complete profile. If it
    # does not, preserve a safe incomplete state rather than inventing a role/location.
    normalized = _validate_preferences(candidate, require_complete=False)
    serialized = json.dumps(normalized, sort_keys=True, ensure_ascii=False)
    timestamp = _timestamp()
    with DB_LOCK, _connect(Path(db_path)) as conn:
        admin = conn.execute(
            "SELECT id FROM users WHERE role='admin' AND status='active' ORDER BY id LIMIT 1"
        ).fetchone()
        if admin is None:
            return False
        existing = conn.execute(
            "SELECT 1 FROM user_preferences WHERE user_id=?", (int(admin["id"]),)
        ).fetchone()
        if existing:
            return False
        conn.execute(
            """INSERT INTO user_preferences(user_id, preferences_json, version, created_at, updated_at)
               VALUES (?, ?, 1, ?, ?)""",
            (int(admin["id"]), serialized, timestamp, timestamp),
        )
    return True



def sync_first_admin_preferences(db_path: Path, global_config: dict[str, Any]) -> bool:
    """Keep the legacy admin config and that admin's preference row aligned."""
    candidate = {key: global_config[key] for key in _ALLOWED_FIELDS if key in global_config}
    normalized = _validate_preferences(candidate, require_complete=False)
    serialized = json.dumps(normalized, sort_keys=True, ensure_ascii=False)
    timestamp = _timestamp()
    with DB_LOCK, _connect(Path(db_path)) as conn:
        admin = conn.execute(
            "SELECT id FROM users WHERE role='admin' AND status='active' ORDER BY id LIMIT 1"
        ).fetchone()
        if admin is None:
            return False
        user_id = int(admin["id"])
        existing = conn.execute(
            "SELECT preferences_json FROM user_preferences WHERE user_id=?", (user_id,)
        ).fetchone()
        if existing is not None and existing["preferences_json"] == serialized:
            return False
        conn.execute(
            """INSERT INTO user_preferences(user_id, preferences_json, version, created_at, updated_at)
               VALUES (?, ?, 1, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET
                 preferences_json=excluded.preferences_json,
                 version=user_preferences.version + 1,
                 updated_at=excluded.updated_at""",
            (user_id, serialized, timestamp, timestamp),
        )
    return True

def preferences_fingerprint(preferences: dict[str, Any], matcher_rules_version: int) -> str:
    payload = {
        "preferences": {key: preferences.get(key, PREFERENCE_DEFAULTS[key]) for key in sorted(_ALLOWED_FIELDS)},
        "matcher_rules_version": int(matcher_rules_version),
    }
    # Runtime role-title aliases are loaded from the taxonomy tables and are
    # intentionally not persisted as editable user preferences. They still
    # affect the user's match results, so include them in that user's cache key.
    matching_context = {
        key: preferences[key]
        for key in (
            "_role_categories",
            "_role_title_mappings",
            "_role_category_signals",
            "_role_category_overrides",
            "_personal_role_title_aliases",
        )
        if key in preferences
    }
    if matching_context:
        payload["role_matching_context"] = matching_context
    serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()
