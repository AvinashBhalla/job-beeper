"""Opt-in, tenant-isolated Telegram job notifications."""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

from v2 import user_preferences
from v2.instahyre_details import ALERT_EXPERIENCE_READY_SQL
from v2.job_requirements import ALERT_EXPERIENCE_COLUMNS, experience_mismatch
from v2.sqlite_store import DB_LOCK, connect as connect_sqlite

API = "https://api.telegram.org"


def _connect(path: Path) -> sqlite3.Connection:
    conn = connect_sqlite(Path(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(value: datetime | None = None) -> str:
    return (value or _now()).isoformat()


def init_schema(db_path: Path) -> None:
    with DB_LOCK, _connect(Path(db_path)) as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS user_notification_settings (
            user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            enabled INTEGER NOT NULL DEFAULT 0,
            enabled_at TEXT,
            gmail_backfill_paused INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS user_notification_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            canonical_opportunity_id INTEGER NOT NULL REFERENCES canonical_opportunities(id) ON DELETE CASCADE,
            candidate_job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            status TEXT NOT NULL DEFAULT 'queued',
            attempt_count INTEGER NOT NULL DEFAULT 0,
            next_attempt_at TEXT,
            claimed_at TEXT,
            sent_at TEXT,
            last_error TEXT,
            backlog_override INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(user_id, canonical_opportunity_id)
        );
        CREATE INDEX IF NOT EXISTS idx_user_notification_due
          ON user_notification_ledger(status, next_attempt_at, created_at);
        """)
        settings_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(user_notification_settings)")
        }
        if "gmail_backfill_paused" not in settings_columns:
            conn.execute(
                "ALTER TABLE user_notification_settings "
                "ADD COLUMN gmail_backfill_paused INTEGER NOT NULL DEFAULT 0"
            )
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(user_notification_ledger)")
        }
        if "backlog_override" not in columns:
            conn.execute(
                "ALTER TABLE user_notification_ledger "
                "ADD COLUMN backlog_override INTEGER NOT NULL DEFAULT 0"
            )


def get_settings(db_path: Path, user_id: int) -> dict[str, Any]:
    with _connect(Path(db_path)) as conn:
        row = conn.execute(
            "SELECT enabled,enabled_at,gmail_backfill_paused,updated_at "
            "FROM user_notification_settings WHERE user_id=?",
            (int(user_id),),
        ).fetchone()
    return {
        "enabled": bool(row["enabled"]),
        "enabled_at": row["enabled_at"],
        "gmail_backfill_paused": bool(row["gmail_backfill_paused"]),
        "updated_at": row["updated_at"],
    } if row else {
        "enabled": False, "enabled_at": None,
        "gmail_backfill_paused": False, "updated_at": None,
    }


def set_enabled(db_path: Path, user_id: int, enabled: bool) -> dict[str, Any]:
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be a boolean.")
    stamp = _stamp()
    with DB_LOCK, _connect(Path(db_path)) as conn:
        current = conn.execute(
            "SELECT enabled,enabled_at FROM user_notification_settings WHERE user_id=?",
            (int(user_id),),
        ).fetchone()
        # Repeated enable requests are idempotent: they must not move the
        # no-backlog boundary forward or silently discard the user's history.
        enabled_at = (
            current["enabled_at"]
            if enabled and current and bool(current["enabled"]) and current["enabled_at"]
            else stamp if enabled else None
        )
        conn.execute("""INSERT INTO user_notification_settings(user_id,enabled,enabled_at,updated_at)
          VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
          enabled=excluded.enabled, enabled_at=excluded.enabled_at, updated_at=excluded.updated_at""",
          (int(user_id), int(enabled), enabled_at, stamp))
        if not enabled:
            conn.execute("UPDATE user_notification_ledger SET status='cancelled',updated_at=? WHERE user_id=? AND status IN ('queued','failed','sending')", (stamp, int(user_id)))
    return get_settings(db_path, user_id)


def set_gmail_backfill_paused(
    db_path: Path,
    user_id: int,
    paused: bool,
) -> dict[str, Any]:
    if not isinstance(paused, bool):
        raise ValueError("paused must be a boolean.")
    stamp = _stamp()
    with DB_LOCK, _connect(Path(db_path)) as conn:
        conn.execute(
            """INSERT INTO user_notification_settings(
                 user_id,enabled,enabled_at,gmail_backfill_paused,updated_at
               ) VALUES(?,0,NULL,?,?)
               ON CONFLICT(user_id) DO UPDATE SET
                 gmail_backfill_paused=excluded.gmail_backfill_paused,
                 updated_at=excluded.updated_at""",
            (int(user_id), int(paused), stamp),
        )
    return get_settings(db_path, user_id)


def retry_gmail_historical_notifications(
    db_path: Path,
    user_id: int,
) -> int:
    """Requeue only historical Gmail delivery rows; delivery checks still apply."""
    stamp = _stamp()
    with DB_LOCK, _connect(Path(db_path)) as conn:
        cursor = conn.execute(
            """UPDATE user_notification_ledger
               SET status='queued',attempt_count=0,next_attempt_at=NULL,
                   claimed_at=NULL,last_error=NULL,updated_at=?
               WHERE user_id=? AND backlog_override=1
                 AND status IN ('failed','dead','cancelled')
                 AND EXISTS (
                   SELECT 1 FROM google_alerts_gmail_opportunities go
                   WHERE go.user_id=user_notification_ledger.user_id
                     AND go.canonical_opportunity_id=
                         user_notification_ledger.canonical_opportunity_id
                     AND go.history_backfill=1
                 )""",
            (stamp, int(user_id)),
        )
    return max(0, int(cursor.rowcount))


def gmail_historical_delivery_summary(
    db_path: Path,
    user_id: int,
) -> dict[str, int]:
    with _connect(Path(db_path)) as conn:
        rows = conn.execute(
            """SELECT l.status,COUNT(*) AS n
               FROM user_notification_ledger l
               JOIN google_alerts_gmail_opportunities go
                 ON go.user_id=l.user_id
                AND go.canonical_opportunity_id=l.canonical_opportunity_id
               WHERE l.user_id=? AND go.history_backfill=1
               GROUP BY l.status""",
            (int(user_id),),
        ).fetchall()
    return {str(row["status"]): int(row["n"]) for row in rows}


def _queue_new_matches(
    conn: sqlite3.Connection,
    user_id: int,
    enabled_at: str,
    matcher_rules_version: int = 3,
) -> int:
    prefs_row = conn.execute(
        "SELECT preferences_json FROM user_preferences WHERE user_id=?",
        (user_id,),
    ).fetchone()
    if not prefs_row:
        return 0
    try:
        prefs = json.loads(prefs_row["preferences_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        prefs = {}
    if not isinstance(prefs, dict):
        prefs = {}
    try:
        threshold = max(0, min(100, int(prefs.get("match_threshold", 55))))
    except (TypeError, ValueError):
        threshold = 55
    expected_fingerprint = user_preferences.preferences_fingerprint(
        {**user_preferences.PREFERENCE_DEFAULTS, **prefs}, matcher_rules_version
    )
    max_age_hours = max(1, min(720, int(prefs.get("max_age_hours", 72))))
    fresh_after = _stamp(_now() - timedelta(hours=max_age_hours))
    stamp = _stamp()
    cursor = conn.execute(
        f"""INSERT OR IGNORE INTO user_notification_ledger
          (user_id,canonical_opportunity_id,candidate_job_id,status,
           backlog_override,created_at,updated_at)
        SELECT ?,j.canonical_opportunity_id,j.id,'queued',
               COALESCE(go.history_backfill,0),?,?
        FROM jobs j
        LEFT JOIN google_alerts_gmail_opportunities go
          ON go.user_id=? AND go.canonical_opportunity_id=j.canonical_opportunity_id
        JOIN user_job_evaluations e ON e.job_id=j.id AND e.user_id=?
        WHERE e.match=1 AND e.alertable=1 AND e.score>=? AND e.preference_fingerprint=?
          AND {ALERT_EXPERIENCE_READY_SQL}
          AND COALESCE(j.source_initial_baseline,0)=0
          AND (j.source_owner_user_id IS NULL OR j.source_owner_user_id=?)
          AND NOT EXISTS (
            SELECT 1 FROM notification_ledger nl
            WHERE nl.canonical_opportunity_id=j.canonical_opportunity_id
              AND COALESCE(nl.baseline_suppressed,0)=1
          )
          AND (j.discovered_at>=? OR COALESCE(go.history_backfill,0)=1)
          AND j.discovered_at>=?
          AND (j.source<>'hackernews' OR julianday(j.source_posted_at)>=julianday(?))
          AND j.canonical_opportunity_id IS NOT NULL
        ORDER BY j.discovered_at,j.id""",
        (
            user_id, stamp, stamp, user_id, user_id, threshold,
            expected_fingerprint, user_id, enabled_at, fresh_after, fresh_after,
        ),
    )
    return max(0, int(cursor.rowcount))


def _claim_one(
    db_path: Path, excluded_chat_id: str | None = None
) -> dict[str, Any] | None:
    stamp = _stamp()
    with DB_LOCK, _connect(Path(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        # Recover claims left behind by a process restart before retrying them.
        stale = _stamp(_now() - timedelta(minutes=5))
        conn.execute("UPDATE user_notification_ledger SET status='queued',claimed_at=NULL,updated_at=? WHERE status='sending' AND claimed_at<?", (stamp, stale))
        # A job can become initial-inventory baseline after its member row was
        # queued. Cancel it explicitly rather than leaving an unclaimable row.
        conn.execute("""UPDATE user_notification_ledger
          SET status='cancelled',claimed_at=NULL,updated_at=?,last_error='initial_source_baseline'
          WHERE status IN ('queued','failed','sending')
            AND candidate_job_id IN (
              SELECT j.id
              FROM jobs j
              LEFT JOIN notification_ledger nl
                ON nl.canonical_opportunity_id=j.canonical_opportunity_id
              WHERE COALESCE(j.source_initial_baseline,0)=1
                 OR COALESCE(nl.baseline_suppressed,0)=1
            )""", (stamp,))
        row = conn.execute(f"""SELECT l.id,l.user_id,l.attempt_count,l.backlog_override,
          l.canonical_opportunity_id,t.chat_id,j.title,j.company,j.location,j.url,
          j.source,j.source_posted_at,j.posted_precision,j.discovered_at,
          j.experience_min_years,j.experience_max_years,j.experience_provenance,
          j.description,j.source_details_json,
          CASE WHEN length(trim(COALESCE(j.description,'')))>0 THEN 1 ELSE 0 END AS has_description,
          e.score,e.reasons_json AS match_reasons_json
          FROM user_notification_ledger l
          JOIN user_notification_settings s ON s.user_id=l.user_id AND s.enabled=1
          JOIN user_telegram_chats t ON t.user_id=l.user_id AND t.chat_type='private'
          JOIN jobs j ON j.id=l.candidate_job_id
          JOIN user_job_evaluations e ON e.user_id=l.user_id AND e.job_id=j.id
          WHERE (l.status='queued' OR (l.status='failed' AND l.next_attempt_at IS NOT NULL AND l.next_attempt_at<=?))
            AND e.alertable=1
            AND {ALERT_EXPERIENCE_READY_SQL}
            AND COALESCE(j.source_initial_baseline,0)=0
            AND (j.source_owner_user_id IS NULL OR j.source_owner_user_id=l.user_id)
            AND (? IS NULL OR t.chat_id<>?)
            AND (l.backlog_override=0 OR COALESCE(s.gmail_backfill_paused,0)=0)
            AND (
              (l.backlog_override=0 AND j.discovered_at>=s.enabled_at)
              OR (
                l.backlog_override=1
                AND EXISTS (
                  SELECT 1 FROM google_alerts_gmail_opportunities go
                  WHERE go.user_id=l.user_id
                    AND go.canonical_opportunity_id=l.canonical_opportunity_id
                    AND go.history_backfill=1
                )
              )
            )
            AND NOT EXISTS (
              SELECT 1
              FROM notification_ledger nl
              WHERE nl.canonical_opportunity_id=l.canonical_opportunity_id
                AND COALESCE(nl.baseline_suppressed,0)=1
            )
ORDER BY l.created_at,l.id LIMIT 1""", (stamp, excluded_chat_id, excluded_chat_id)).fetchone()
        if row is None:
            return None
        conn.execute("UPDATE user_notification_ledger SET status='sending',claimed_at=?,attempt_count=attempt_count+1,updated_at=? WHERE id=?", (stamp, stamp, row["id"]))
        return dict(row)


def _still_deliverable(
    db_path: Path,
    item: dict[str, Any],
    matcher_rules_version: int = 3,
) -> bool:
    """Revalidate opt-in, destination, freshness and current matching before send.

    A queue row can outlive a preference edit or a long evaluation refresh. Never
    send it based only on the fact that it was eligible when it was first queued.
    """
    with _connect(Path(db_path)) as conn:
        row = conn.execute(f"""SELECT l.user_id,l.canonical_opportunity_id,
          l.backlog_override,s.gmail_backfill_paused,s.enabled_at,t.chat_id,j.discovered_at,
          j.source,j.source_posted_at,
          j.source_owner_user_id,e.preference_fingerprint,e.match,e.score,e.alertable,p.preferences_json,
          {ALERT_EXPERIENCE_COLUMNS}
          FROM user_notification_ledger l
          JOIN user_notification_settings s ON s.user_id=l.user_id AND s.enabled=1
          JOIN user_telegram_chats t ON t.user_id=l.user_id AND t.chat_type='private'
          JOIN jobs j ON j.id=l.candidate_job_id
          JOIN user_job_evaluations e ON e.user_id=l.user_id AND e.job_id=j.id
          JOIN user_preferences p ON p.user_id=l.user_id
          WHERE l.id=? AND l.status='sending' AND t.chat_id=?
            AND {ALERT_EXPERIENCE_READY_SQL}
            AND COALESCE(j.source_initial_baseline,0)=0
            AND (j.source_owner_user_id IS NULL OR j.source_owner_user_id=l.user_id)
            AND (l.backlog_override=0 OR COALESCE(s.gmail_backfill_paused,0)=0)
            AND (
              (l.backlog_override=0 AND j.discovered_at>=s.enabled_at)
              OR (
                l.backlog_override=1
                AND EXISTS (
                  SELECT 1 FROM google_alerts_gmail_opportunities go
                  WHERE go.user_id=l.user_id
                    AND go.canonical_opportunity_id=l.canonical_opportunity_id
                    AND go.history_backfill=1
                )
              )
            )
            AND NOT EXISTS (
              SELECT 1
              FROM notification_ledger nl
              WHERE nl.canonical_opportunity_id=l.canonical_opportunity_id
                AND COALESCE(nl.baseline_suppressed,0)=1
            )""",
          (item["id"], item["chat_id"])).fetchone()
    if row is None:
        return False
    if (
        (bool(row["backlog_override"]) and bool(row["gmail_backfill_paused"]))
        or (not bool(row["backlog_override"]) and (
            not row["enabled_at"] or row["discovered_at"] < row["enabled_at"]
        ))
        or not bool(row["match"])
        or not bool(row["alertable"])
    ):
        return False
    try:
        preferences = json.loads(row["preferences_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        preferences = {}
    if not isinstance(preferences, dict):
        preferences = {}
    try:
        threshold = max(0, min(100, int(preferences.get("match_threshold", 55))))
    except (TypeError, ValueError):
        threshold = 55
    try:
        max_age_hours = max(1, min(720, int(preferences.get("max_age_hours", 72))))
    except (TypeError, ValueError):
        max_age_hours = 72
    expected_fingerprint = user_preferences.preferences_fingerprint(
        {**user_preferences.PREFERENCE_DEFAULTS, **preferences}, matcher_rules_version
    )
    if row["preference_fingerprint"] != expected_fingerprint or int(row["score"]) < threshold:
        return False
    low, high = row["experience_min_years"], row["experience_max_years"]
    if experience_mismatch(low, high, {**user_preferences.PREFERENCE_DEFAULTS, **preferences}):
        return False
    if (low, high) != (item.get("experience_min_years"), item.get("experience_max_years")):
        return False
    fresh_after = _stamp(_now() - timedelta(hours=max_age_hours))
    if row["source"] == "hackernews":
        try:
            posted_at = datetime.fromisoformat(str(row["source_posted_at"]).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return False
        if posted_at.tzinfo is None:
            posted_at = posted_at.replace(tzinfo=timezone.utc)
        if posted_at < _now() - timedelta(hours=max_age_hours):
            return False
    return row["discovered_at"] >= fresh_after


def dispatch(
    db_path: Path,
    limit: int = 20,
    matcher_rules_version: int = 3,
    excluded_chat_id: str | None = None,
) -> int:
    token = os.getenv("JOB_RADAR_TELEGRAM_BOT_TOKEN", "")
    batch_limit = max(0, min(int(limit), 100))
    if not token or batch_limit == 0:
        return 0

    # Queue each user's newly matching jobs once per cycle, not once per send.
    # An empty opt-in set is a read-only no-op and never starts a write transaction.
    with DB_LOCK, _connect(Path(db_path)) as conn:
        active = conn.execute(
            "SELECT user_id,enabled_at FROM user_notification_settings "
            "WHERE enabled=1 AND enabled_at IS NOT NULL"
        ).fetchall()
        if not active:
            return 0
        if excluded_chat_id:
            # When the legacy admin delivery is active, it owns this recipient.
            # A second per-user send to the same Telegram chat duplicates every
            # eligible job even though each ledger is internally idempotent.
            conn.execute(
                """UPDATE user_notification_ledger
                   SET status='cancelled',claimed_at=NULL,updated_at=?,
                       last_error='duplicate_global_recipient'
                   WHERE status IN ('queued','failed')
                     AND user_id IN (SELECT user_id FROM user_notification_settings
                                     WHERE enabled=1 AND enabled_at IS NOT NULL)
                     AND user_id IN (SELECT user_id FROM user_telegram_chats
                                     WHERE chat_type='private' AND chat_id=?)""",
                (_stamp(), str(excluded_chat_id)),
            )
        for setting in active:
            _queue_new_matches(
                conn, int(setting["user_id"]), setting["enabled_at"],
                matcher_rules_version,
            )

    sent = 0
    for _ in range(batch_limit):
        item = _claim_one(db_path, excluded_chat_id)
        if item is None:
            break
        if not _still_deliverable(db_path, item, matcher_rules_version):
            with DB_LOCK, _connect(Path(db_path)) as conn:
                conn.execute(
                    "UPDATE user_notification_ledger SET status='cancelled',updated_at=? "
                    "WHERE id=? AND status='sending'",
                    (_stamp(), item["id"]),
                )
            continue

        # Keep member opt-in deliveries byte-for-byte consistent with the
        # system notification template (posted/discovered/experience included).
        # Import lazily because telegram imports radar's database helpers.
        from v2.telegram import format_notification as format_member_notification

        try:
            response = requests.post(
                f"{API}/bot{token}/sendMessage",
                json={"chat_id": item["chat_id"], "text": format_member_notification(item)},
                timeout=15,
            )
            if response.status_code == 429 or response.status_code >= 500:
                raise RuntimeError(f"retryable Telegram HTTP {response.status_code}")
            response.raise_for_status()
            payload = response.json()
            if not payload.get("ok"):
                raise RuntimeError("Telegram rejected the message")
            stamp = _stamp()
            with DB_LOCK, _connect(Path(db_path)) as conn:
                conn.execute(
                    "UPDATE user_notification_ledger SET status='sent',sent_at=?,"
                    "updated_at=?,last_error=NULL WHERE id=? AND status='sending'",
                    (stamp, stamp, item["id"]),
                )
            sent += 1
        except Exception as exc:
            attempt = int(item["attempt_count"]) + 1
            retryable = attempt < 6 and (
                not isinstance(exc, requests.HTTPError)
                or getattr(exc.response, "status_code", 0) >= 500
            )
            stamp = _stamp()
            retry_at = (
                _stamp(_now() + timedelta(seconds=min(3600, 30 * (2 ** max(0, attempt - 1)))))
                if retryable else None
            )
            with DB_LOCK, _connect(Path(db_path)) as conn:
                conn.execute(
                    "UPDATE user_notification_ledger SET status=?,next_attempt_at=?,"
                    "last_error=?,updated_at=? WHERE id=? AND status='sending'",
                    ("failed" if retryable else "dead", retry_at, type(exc).__name__, stamp, item["id"]),
                )
    return sent
