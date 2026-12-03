"""Small user-owned profile and first-run onboarding persistence layer."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from v2 import career_evidence
from v2.sqlite_store import DB_LOCK, SQLITE_BUSY_TIMEOUT_MS, connect as connect_sqlite

PROFILE_FIELDS = {"certifications", "linkedin_profile_imported"}
ONBOARDING_TTL_SECONDS = 60 * 60


def _connect(path: Path) -> sqlite3.Connection:
    conn = connect_sqlite(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
    return conn


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_schema(db_path: Path) -> None:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS candidate_profiles (
                user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                display_name TEXT NOT NULL DEFAULT '',
                phone TEXT NOT NULL DEFAULT '',
                profile_json TEXT NOT NULL DEFAULT '{}',
                onboarding_required INTEGER NOT NULL DEFAULT 0 CHECK (onboarding_required IN (0,1)),
                resume_processed_at REAL,
                completed_at TEXT,
                skipped_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS signup_attempts (
                ip_hash TEXT PRIMARY KEY,
                window_started_at REAL NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_signup_attempts_updated ON signup_attempts(updated_at);
            """
        )
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(candidate_profiles)")}
        if "skipped_at" not in columns:
            conn.execute("ALTER TABLE candidate_profiles ADD COLUMN skipped_at TEXT")
    career_evidence.init_schema(path)


def allow_signup_attempt(db_path: Path, client_ip: str, limit: int = 5) -> bool:
    """Reserve one of five signup attempts per IP in a 15-minute window."""
    key = hashlib.sha256((client_ip or "unknown").encode("utf-8")).hexdigest()
    now = time.time()
    with DB_LOCK, _connect(Path(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM signup_attempts WHERE updated_at<?", (now - 86400,))
        row = conn.execute("SELECT window_started_at, attempts FROM signup_attempts WHERE ip_hash=?", (key,)).fetchone()
        if row is None or now - float(row["window_started_at"]) >= 900:
            conn.execute(
                "INSERT INTO signup_attempts(ip_hash,window_started_at,attempts,updated_at) VALUES(?,?,1,?) "
                "ON CONFLICT(ip_hash) DO UPDATE SET window_started_at=excluded.window_started_at,attempts=1,updated_at=excluded.updated_at",
                (key, now, now),
            )
            return True
        if int(row["attempts"]) >= limit:
            return False
        conn.execute("UPDATE signup_attempts SET attempts=attempts+1,updated_at=? WHERE ip_hash=?", (now, key))
        return True


def ensure_profile(
    db_path: Path,
    user_id: int,
    *,
    display_name: str = "",
    required: bool = False,
) -> None:
    timestamp = _timestamp()
    clean_name = str(display_name or "").strip()[:120]
    with DB_LOCK, _connect(Path(db_path)) as conn:
        conn.execute(
            """INSERT INTO candidate_profiles
                   (user_id,display_name,onboarding_required,created_at,updated_at)
               VALUES (?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
                 display_name=CASE WHEN excluded.display_name<>'' AND candidate_profiles.display_name='' THEN excluded.display_name ELSE candidate_profiles.display_name END,
                 updated_at=excluded.updated_at""",
            (int(user_id), clean_name, int(bool(required)), timestamp, timestamp),
        )


def skip_onboarding(db_path: Path, user_id: int) -> None:
    """Persist a member's choice to leave first-run setup and use the dashboard."""
    timestamp = _timestamp()
    with DB_LOCK, _connect(Path(db_path)) as conn:
        conn.execute(
            """UPDATE candidate_profiles SET skipped_at=?,updated_at=?
               WHERE user_id=? AND onboarding_required=1
                 AND completed_at IS NULL AND skipped_at IS NULL""",
            (timestamp, timestamp, int(user_id)),
        )


def onboarding_state(db_path: Path, user_id: int) -> dict[str, Any]:
    with _connect(Path(db_path)) as conn:
        row = conn.execute("SELECT * FROM candidate_profiles WHERE user_id=?", (int(user_id),)).fetchone()
    if row is None:
        return {"required": False, "complete": True, "profile": {}}
    try:
        profile = json.loads(row["profile_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        profile = {}
    if not isinstance(profile, dict):
        profile = {}
    profile = {key: value for key, value in profile.items() if key in PROFILE_FIELDS}
    required = bool(row["onboarding_required"])
    completed = bool(row["completed_at"])
    skipped = bool(row["skipped_at"])
    return {
        "required": required and not completed,
        "complete": completed or not required,
        "skipped": skipped,
        "profile": {
            "name": row["display_name"],
            "phone": row["phone"],
            **profile,
        },
    }


def mark_resume_processed(db_path: Path, user_id: int) -> None:
    with DB_LOCK, _connect(Path(db_path)) as conn:
        conn.execute(
            "UPDATE candidate_profiles SET resume_processed_at=?,updated_at=? WHERE user_id=? AND onboarding_required=1 AND completed_at IS NULL",
            (time.time(), _timestamp(), int(user_id)),
        )


def resume_is_recently_processed(db_path: Path, user_id: int) -> bool:
    with _connect(Path(db_path)) as conn:
        row = conn.execute(
            "SELECT resume_processed_at FROM candidate_profiles WHERE user_id=? AND onboarding_required=1 AND completed_at IS NULL",
            (int(user_id),),
        ).fetchone()
    return bool(row and row["resume_processed_at"] and time.time() - float(row["resume_processed_at"]) <= ONBOARDING_TTL_SECONDS)


def complete_onboarding(
    db_path: Path,
    user_id: int,
    *,
    display_name: str,
    phone: str,
    profile: dict[str, Any],
    career_evidence_items: list[dict[str, str]] | None = None,
) -> None:
    serializable = {key: profile[key] for key in PROFILE_FIELDS if key in profile}
    timestamp = _timestamp()
    with DB_LOCK, _connect(Path(db_path)) as conn:
        cursor = conn.execute(
            """UPDATE candidate_profiles SET display_name=?,phone=?,profile_json=?,
                      onboarding_required=0,completed_at=?,skipped_at=NULL,updated_at=?
               WHERE user_id=? AND onboarding_required=1 AND completed_at IS NULL""",
            (display_name[:120], phone[:40], json.dumps(serializable, ensure_ascii=False), timestamp, timestamp, int(user_id)),
        )
        if cursor.rowcount != 1:
            raise ValueError("This account is not awaiting first-run setup.")
        if career_evidence_items is not None:
            career_evidence.replace_all_in_connection(conn, int(user_id), career_evidence_items)
