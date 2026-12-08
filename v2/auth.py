"""SQLite-backed identity, password, session, and login-throttle primitives."""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import smtplib
import ssl
import sqlite3
import time
from email.message import EmailMessage
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from v2.sqlite_store import DB_LOCK, SQLITE_BUSY_TIMEOUT_MS, ClosingSQLiteConnection

PASSWORD_MIN_LENGTH = 12
ADMIN_PASSWORD_MIN_LENGTH = 12
PASSWORD_MAX_BYTES = 1024
SESSION_TTL_SECONDS = 7 * 24 * 60 * 60
AUTH_BUSY_TIMEOUT_MS = 2_500
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_FAILURE_LIMIT = 5
LOGIN_ACCOUNT_FAILURE_LIMIT = 20
PASSWORD_RESET_TTL_SECONDS = 30 * 60
PASSWORD_RESET_WINDOW_SECONDS = 15 * 60
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# Keep Argon2id within OWASP's recommended minimum profile so authentication
# stays responsive on the small production VM while remaining memory-hard.
_PASSWORD_HASHER = PasswordHasher(time_cost=2, memory_cost=19_456, parallelism=1)
_DUMMY_PASSWORD_HASH = _PASSWORD_HASHER.hash(secrets.token_urlsafe(32))


def _connect(
    db_path: Path,
    *,
    busy_timeout_ms: int = SQLITE_BUSY_TIMEOUT_MS,
) -> sqlite3.Connection:
    conn = sqlite3.connect(
        str(db_path), timeout=busy_timeout_ms / 1000, factory=ClosingSQLiteConnection
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
    return conn


def _utc_iso(timestamp: float | None = None) -> str:
    value = time.time() if timestamp is None else timestamp
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()


def _normalize_email(email: str) -> str:
    if not isinstance(email, str):
        raise ValueError("A valid email address is required.")
    normalized = email.strip().lower()
    if len(normalized) > 254 or not _EMAIL_RE.fullmatch(normalized):
        raise ValueError("A valid email address is required.")
    return normalized


def _validate_password(password: str) -> None:
    if not isinstance(password, str):
        raise ValueError("Password must be text.")
    size = len(password.encode("utf-8"))
    if len(password) < PASSWORD_MIN_LENGTH or size > PASSWORD_MAX_BYTES:
        raise ValueError("Password must be at least 12 characters and no more than 1024 UTF-8 bytes.")


def _validate_admin_password(password: str) -> None:
    _validate_password(password)
    if len(password) < ADMIN_PASSWORD_MIN_LENGTH:
        raise ValueError("Administrator passwords must be at least 12 characters.")


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _safe_user(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "email": str(row["email"]),
        "role": str(row["role"]),
        "status": str(row["status"]),
    }


def init_auth_schema(db_path: Path) -> None:
    """Create auth tables and indexes without altering existing application data."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with DB_LOCK, _connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL,
                email_normalized TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('admin', 'user')),
                status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_login_at TEXT
            );

            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                token_hash TEXT NOT NULL UNIQUE,
                csrf_token_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at REAL NOT NULL,
                last_seen_at TEXT NOT NULL,
                revoked_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_sessions_user_active
                ON sessions(user_id, revoked_at, expires_at);

            CREATE TABLE IF NOT EXISTS better_auth_account_links (
                app_user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                better_auth_user_id TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS login_attempts (
                email_key_hash TEXT NOT NULL,
                ip_hash TEXT NOT NULL,
                window_started_at REAL NOT NULL,
                failed_attempts INTEGER NOT NULL DEFAULT 0 CHECK (failed_attempts >= 0),
                updated_at REAL NOT NULL,
                PRIMARY KEY (email_key_hash, ip_hash)
            );
            CREATE INDEX IF NOT EXISTS idx_login_attempts_updated
                ON login_attempts(updated_at);

            CREATE TABLE IF NOT EXISTS login_account_attempts (
                email_key_hash TEXT PRIMARY KEY,
                window_started_at REAL NOT NULL,
                failed_attempts INTEGER NOT NULL DEFAULT 0 CHECK (failed_attempts >= 0),
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS password_reset_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                token_hash TEXT NOT NULL UNIQUE,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                used_at REAL
            );
            CREATE INDEX IF NOT EXISTS idx_password_reset_user_active
                ON password_reset_tokens(user_id, used_at, expires_at);

            CREATE TABLE IF NOT EXISTS password_reset_rate_limits (
                limit_key TEXT PRIMARY KEY,
                window_started_at REAL NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0)
            );

            CREATE TABLE IF NOT EXISTS user_action_rate_limits (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                action TEXT NOT NULL,
                window_started_at INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                updated_at REAL NOT NULL,
                PRIMARY KEY (user_id, action)
            );

            CREATE TABLE IF NOT EXISTS google_oauth_identities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                subject TEXT NOT NULL UNIQUE,
                email_at_link TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_google_oauth_identities_user
                ON google_oauth_identities(user_id);

            CREATE TABLE IF NOT EXISTS clerk_identities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                subject TEXT NOT NULL UNIQUE,
                email_at_link TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_clerk_identities_user
                ON clerk_identities(user_id);

            CREATE TABLE IF NOT EXISTS google_oauth_states (
                state_hash TEXT PRIMARY KEY,
                nonce TEXT NOT NULL,
                code_verifier TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            );
            """
        )


def create_user(
    db_path: Path,
    email: str,
    password: str,
    role: str = "user",
) -> dict[str, Any]:
    normalized_email = _normalize_email(email)
    _validate_password(password)
    if role not in {"admin", "user"}:
        raise ValueError("Role must be 'admin' or 'user'.")

    timestamp = _utc_iso()
    password_hash = _PASSWORD_HASHER.hash(password)
    try:
        with DB_LOCK, _connect(Path(db_path)) as conn:
            cursor = conn.execute(
                """INSERT INTO users
                   (email, email_normalized, password_hash, role, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'active', ?, ?)""",
                (normalized_email, normalized_email, password_hash, role, timestamp, timestamp),
            )
            row = conn.execute(
                "SELECT id, email, role, status FROM users WHERE id=?", (cursor.lastrowid,)
            ).fetchone()
    except sqlite3.IntegrityError as exc:
        raise ValueError("An account with that email already exists.") from exc
    return _safe_user(row)


def create_first_admin(db_path: Path, email: str, password: str) -> dict[str, Any]:
    """Atomically bootstrap the first administrator; concurrent attempts cannot create two."""
    normalized_email = _normalize_email(email)
    _validate_password(password)
    timestamp = _utc_iso()
    password_hash = _PASSWORD_HASHER.hash(password)
    try:
        with DB_LOCK, _connect(Path(db_path)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            admin_count = conn.execute(
                "SELECT COUNT(*) FROM users WHERE role='admin'"
            ).fetchone()[0]
            if admin_count:
                raise ValueError("An administrator account already exists; bootstrap is disabled.")
            cursor = conn.execute(
                """INSERT INTO users
                   (email, email_normalized, password_hash, role, status, created_at, updated_at)
                   VALUES (?, ?, ?, 'admin', 'active', ?, ?)""",
                (normalized_email, normalized_email, password_hash, timestamp, timestamp),
            )
            row = conn.execute(
                "SELECT id, email, role, status FROM users WHERE id=?", (cursor.lastrowid,)
            ).fetchone()
    except sqlite3.IntegrityError as exc:
        raise ValueError("An account with that email already exists.") from exc
    return _safe_user(row)


def set_admin_password(db_path: Path, email: str, password: str) -> dict[str, Any]:
    """Set a local password for an active administrator and revoke existing sessions."""
    normalized_email = _normalize_email(email)
    _validate_admin_password(password)
    password_hash = _PASSWORD_HASHER.hash(password)
    timestamp = _utc_iso()
    now = time.time()
    with DB_LOCK, _connect(Path(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id,email,role,status FROM users WHERE email_normalized=?",
            (normalized_email,),
        ).fetchone()
        if row is None or row["role"] != "admin" or row["status"] != "active":
            raise ValueError("An active administrator account was not found.")
        user_id = int(row["id"])
        conn.execute(
            "UPDATE users SET password_hash=?,updated_at=? WHERE id=?",
            (password_hash, timestamp, user_id),
        )
        conn.execute(
            "UPDATE sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL",
            (timestamp, user_id),
        )
        conn.execute(
            "UPDATE password_reset_tokens SET used_at=? WHERE user_id=? AND used_at IS NULL",
            (now, user_id),
        )
        updated = conn.execute(
            "SELECT id,email,role,status FROM users WHERE id=?", (user_id,)
        ).fetchone()
    return _safe_user(updated)


def create_or_link_google_user(db_path: Path, email: str, subject: str) -> dict[str, Any]:
    """Link a verified Google identity or create a normal user, never an admin."""
    normalized_email = _normalize_email(email)
    if not isinstance(subject, str) or not subject.strip() or len(subject) > 255:
        raise ValueError("Google identity is invalid.")

    timestamp = _utc_iso()
    try:
        with DB_LOCK, _connect(Path(db_path)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            identity = conn.execute(
                "SELECT user_id FROM google_oauth_identities WHERE subject=?",
                (subject,),
            ).fetchone()
            if identity:
                row = conn.execute(
                    "SELECT id, email, role, status FROM users WHERE id=?",
                    (int(identity["user_id"]),),
                ).fetchone()
                if row is None or row["status"] != "active":
                    raise ValueError("This Google account is not linked to an active account.")
                if row["email"].strip().lower() != normalized_email:
                    raise ValueError("This Google identity is already linked to another account.")
                return _safe_user(row)

            existing = conn.execute(
                "SELECT id, email, role, status FROM users WHERE email_normalized=?",
                (normalized_email,),
            ).fetchone()
            if existing and existing["status"] != "active":
                raise ValueError("This account is disabled.")
            if existing:
                user_id = int(existing["id"])
                row = existing
            else:
                password_hash = _PASSWORD_HASHER.hash(secrets.token_urlsafe(48))
                cursor = conn.execute(
                    """INSERT INTO users
                       (email, email_normalized, password_hash, role, status, created_at, updated_at)
                       VALUES (?, ?, ?, 'user', 'active', ?, ?)""",
                    (normalized_email, normalized_email, password_hash, timestamp, timestamp),
                )
                user_id = int(cursor.lastrowid)
                row = conn.execute(
                    "SELECT id, email, role, status FROM users WHERE id=?",
                    (user_id,),
                ).fetchone()

            conn.execute(
                """INSERT INTO google_oauth_identities(user_id, subject, email_at_link, created_at)
                   VALUES (?, ?, ?, ?)""",
                (user_id, subject, normalized_email, timestamp),
            )
            return _safe_user(row)
    except sqlite3.IntegrityError as exc:
        raise ValueError("This Google identity is already linked to another account.") from exc


def get_clerk_user(
    db_path: Path,
    *,
    subject: str,
    email: str,
    email_verified: bool,
) -> dict[str, Any] | None:
    """Return an active local account already linked to a verified Clerk identity."""
    normalized_email = _normalize_email(email)
    if not email_verified:
        raise ValueError("A verified Clerk email is required.")
    if not isinstance(subject, str) or not subject.strip() or len(subject) > 255:
        raise ValueError("Clerk identity is invalid.")

    # This is a read-only check. SQLite WAL supports readers alongside the
    # collectors' writes, so do not queue authentication behind the process-wide
    # writer mutex while a large ingestion transaction is running.
    with _connect(Path(db_path)) as conn:
        row = conn.execute(
            """SELECT u.id,u.email,u.role,u.status,ci.email_at_link
               FROM clerk_identities ci JOIN users u ON u.id=ci.user_id
               WHERE ci.subject=?""",
            (subject.strip(),),
        ).fetchone()
    if row is None or str(row["email_at_link"]).strip().lower() != normalized_email:
        return None
    if row["status"] != "active":
        raise ValueError("This account is disabled.")
    return _safe_user(row)


def resolve_clerk_user(
    db_path: Path,
    *,
    subject: str,
    email: str,
    email_verified: bool,
) -> tuple[dict[str, Any], bool]:
    """Link a verified Clerk identity or create a member account, never an admin."""
    normalized_email = _normalize_email(email)
    if not email_verified:
        raise ValueError("A verified Clerk email is required.")
    normalized_subject = subject.strip() if isinstance(subject, str) else ""
    if not normalized_subject or len(normalized_subject) > 255:
        raise ValueError("Clerk identity is invalid.")

    timestamp = _utc_iso()
    try:
        with DB_LOCK, _connect(Path(db_path)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            identity = conn.execute(
                "SELECT user_id FROM clerk_identities WHERE subject=?",
                (normalized_subject,),
            ).fetchone()
            if identity:
                row = conn.execute(
                    "SELECT id,email,role,status FROM users WHERE id=?",
                    (int(identity["user_id"]),),
                ).fetchone()
                if row is None or row["status"] != "active":
                    raise ValueError("This Clerk identity is not linked to an active account.")
                conn.execute(
                    "UPDATE clerk_identities SET email_at_link=? WHERE subject=?",
                    (normalized_email, normalized_subject),
                )
                return _safe_user(row), False

            existing = conn.execute(
                "SELECT id,email,role,status FROM users WHERE email_normalized=?",
                (normalized_email,),
            ).fetchone()
            if existing and existing["status"] != "active":
                raise ValueError("This account is disabled.")
            created = existing is None
            if existing:
                user_id = int(existing["id"])
                row = existing
            else:
                password_hash = _PASSWORD_HASHER.hash(secrets.token_urlsafe(48))
                cursor = conn.execute(
                    """INSERT INTO users
                       (email,email_normalized,password_hash,role,status,created_at,updated_at)
                       VALUES (?,?,?,'user','active',?,?)""",
                    (normalized_email, normalized_email, password_hash, timestamp, timestamp),
                )
                user_id = int(cursor.lastrowid)
                row = conn.execute(
                    "SELECT id,email,role,status FROM users WHERE id=?", (user_id,)
                ).fetchone()

            conn.execute(
                """INSERT INTO clerk_identities(user_id,subject,email_at_link,created_at)
                   VALUES (?,?,?,?)""",
                (user_id, normalized_subject, normalized_email, timestamp),
            )
            return _safe_user(row), created
    except sqlite3.IntegrityError as exc:
        raise ValueError("This Clerk identity is already linked to another account.") from exc


def verify_user(db_path: Path, email: str, password: str) -> dict[str, Any] | None:
    """Verify credentials with a dummy Argon2 hash for unknown email addresses."""
    try:
        normalized_email = _normalize_email(email)
    except ValueError:
        normalized_email = "invalid-email"

    # This lookup is read-only. WAL allows it to run beside collector writes,
    # and it should not queue behind unrelated work under the process mutex.
    with _connect(Path(db_path)) as conn:
        row = conn.execute(
            "SELECT id, email, password_hash, role, status FROM users WHERE email_normalized=?",
            (normalized_email,),
        ).fetchone()

    encoded_hash = row["password_hash"] if row else _DUMMY_PASSWORD_HASH
    try:
        verified = _PASSWORD_HASHER.verify(encoded_hash, password if isinstance(password, str) else "")
    except (VerificationError, InvalidHashError, TypeError, ValueError):
        verified = False
    if not verified or row is None or row["status"] != "active":
        return None
    return _safe_user(row)


def rehash_user_password(db_path: Path, user_id: int, password: str) -> bool:
    """Upgrade a verified legacy hash after login, without delaying its response."""
    with _connect(Path(db_path)) as conn:
        row = conn.execute(
            "SELECT password_hash FROM users WHERE id=? AND status='active'",
            (int(user_id),),
        ).fetchone()
    if row is None or not _PASSWORD_HASHER.check_needs_rehash(row["password_hash"]):
        return False

    old_hash = row["password_hash"]
    new_hash = _PASSWORD_HASHER.hash(password)
    try:
        with DB_LOCK, _connect(Path(db_path)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                """UPDATE users SET password_hash=?,updated_at=?
                   WHERE id=? AND status='active' AND password_hash=?""",
                (new_hash, _utc_iso(), int(user_id), old_hash),
            )
        return cursor.rowcount == 1
    except sqlite3.OperationalError:
        # A rehash is an optimization, not a reason to undo a successful login.
        return False


def create_session(
    db_path: Path,
    user_id: int,
    ttl_seconds: int = SESSION_TTL_SECONDS,
    *,
    previous_session_token: str = "",
    login_email: str | None = None,
) -> tuple[str, str, str]:
    if not isinstance(ttl_seconds, int) or ttl_seconds <= 0:
        raise ValueError("Session lifetime must be a positive number of seconds.")
    session_token = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(32)
    now = time.time()
    expires_at = now + ttl_seconds
    created_at = _utc_iso(now)
    with DB_LOCK, _connect(Path(db_path), busy_timeout_ms=AUTH_BUSY_TIMEOUT_MS) as conn:
        conn.execute("BEGIN IMMEDIATE")
        user = conn.execute(
            "SELECT id FROM users WHERE id=? AND status='active'", (user_id,)
        ).fetchone()
        if user is None:
            raise ValueError("An active user is required to create a session.")
        if previous_session_token:
            conn.execute(
                "UPDATE sessions SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL",
                (created_at, _token_hash(previous_session_token)),
            )
        if login_email:
            email_key_hash = _token_hash(_normalize_email(login_email))
            conn.execute("DELETE FROM login_attempts WHERE email_key_hash=?", (email_key_hash,))
            conn.execute(
                "DELETE FROM login_account_attempts WHERE email_key_hash=?",
                (email_key_hash,),
            )
        conn.execute("UPDATE users SET last_login_at=? WHERE id=?", (created_at, user_id))
        conn.execute(
            """INSERT INTO sessions
               (user_id, token_hash, csrf_token_hash, created_at, expires_at, last_seen_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (user_id, _token_hash(session_token), _token_hash(csrf_token), created_at, expires_at, created_at),
        )
    return session_token, csrf_token, _utc_iso(expires_at)


def get_session_user(db_path: Path, session_token: str) -> dict[str, Any] | None:
    if not isinstance(session_token, str) or not session_token:
        return None
    # Session validation is read-only; let WAL provide reader/writer
    # concurrency so collector writes cannot stall every authenticated API.
    with _connect(Path(db_path)) as conn:
        row = conn.execute(
            """SELECT u.id, u.email, u.role, u.status
               FROM sessions s JOIN users u ON u.id=s.user_id
               WHERE s.token_hash=? AND s.revoked_at IS NULL
                 AND s.expires_at>? AND u.status='active'""",
            (_token_hash(session_token), time.time()),
        ).fetchone()
    return _safe_user(row) if row else None


def resolve_better_auth_user(
    db_path: Path,
    *,
    email: str,
    better_auth_user_id: str,
    display_name: str = "",
) -> tuple[dict[str, Any], bool]:
    """Map a verified Better Auth session to the app's stable numeric user ID."""
    normalized_email = _normalize_email(email)
    provider_id = str(better_auth_user_id or "").strip()
    if not provider_id or len(provider_id) > 255:
        raise ValueError("The Better Auth identity is invalid.")

    timestamp = _utc_iso()
    password_hash = _PASSWORD_HASHER.hash(secrets.token_urlsafe(48))
    with DB_LOCK, _connect(Path(db_path), busy_timeout_ms=AUTH_BUSY_TIMEOUT_MS) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id,email,role,status FROM users WHERE email_normalized=?",
            (normalized_email,),
        ).fetchone()
        created = row is None
        if row is None:
            cursor = conn.execute(
                """INSERT INTO users
                   (email,email_normalized,password_hash,role,status,created_at,updated_at)
                   VALUES (?,?,?,'user','active',?,?)""",
                (normalized_email, normalized_email, password_hash, timestamp, timestamp),
            )
            row = conn.execute(
                "SELECT id,email,role,status FROM users WHERE id=?", (cursor.lastrowid,)
            ).fetchone()
        elif row["status"] != "active":
            raise ValueError("This account is disabled.")

        existing = conn.execute(
            "SELECT better_auth_user_id FROM better_auth_account_links WHERE app_user_id=?",
            (int(row["id"]),),
        ).fetchone()
        if existing and str(existing["better_auth_user_id"]) != provider_id:
            raise ValueError("This account is already linked to another sign-in identity.")
        conn.execute(
            """INSERT INTO better_auth_account_links(app_user_id,better_auth_user_id,created_at)
               VALUES (?,?,?) ON CONFLICT(app_user_id) DO NOTHING""",
            (int(row["id"]), provider_id, timestamp),
        )
        user = _safe_user(row)

    if created:
        from v2 import candidate_profile, user_preferences

        candidate_profile.ensure_profile(
            Path(db_path), user["id"], display_name=display_name.strip(), required=True
        )
        user_preferences.ensure_user_preferences(Path(db_path), user["id"])
    return user, created


def revoke_session(db_path: Path, session_token: str) -> bool:
    if not isinstance(session_token, str) or not session_token:
        return False
    with DB_LOCK, _connect(Path(db_path), busy_timeout_ms=AUTH_BUSY_TIMEOUT_MS) as conn:
        cursor = conn.execute(
            "UPDATE sessions SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL",
            (_utc_iso(), _token_hash(session_token)),
        )
    return cursor.rowcount == 1


def validate_csrf(db_path: Path, session_token: str, csrf_token: str) -> bool:
    if not isinstance(session_token, str) or not session_token:
        return False
    if not isinstance(csrf_token, str) or not csrf_token:
        return False
    # CSRF validation only reads session state; WAL permits concurrent reads.
    with _connect(Path(db_path)) as conn:
        row = conn.execute(
            """SELECT s.csrf_token_hash
               FROM sessions s JOIN users u ON u.id=s.user_id
               WHERE s.token_hash=? AND s.revoked_at IS NULL
                 AND s.expires_at>? AND u.status='active'""",
            (_token_hash(session_token), time.time()),
        ).fetchone()
    return bool(row and hmac.compare_digest(row["csrf_token_hash"], _token_hash(csrf_token)))


def _rate_limit_identity(email: str, client_ip: str) -> tuple[str, str]:
    if not isinstance(email, str):
        raise ValueError("An email value is required for login throttling.")
    # Hash even malformed email values so invalid-address attempts are throttled
    # too, without storing a plaintext identifier for accounts that do not exist.
    normalized_email = email.strip().lower()[:254] or "<empty>"
    if not isinstance(client_ip, str) or not client_ip.strip():
        raise ValueError("A client IP address is required for login throttling.")
    return _token_hash(normalized_email), _token_hash(client_ip.strip())


def check_login_rate_limit(db_path: Path, email: str, client_ip: str) -> bool:
    email_key_hash, ip_hash = _rate_limit_identity(email, client_ip)
    now = time.time()
    with DB_LOCK, _connect(Path(db_path)) as conn:
        pair_row = conn.execute(
            """SELECT window_started_at, failed_attempts FROM login_attempts
               WHERE email_key_hash=? AND ip_hash=?""",
            (email_key_hash, ip_hash),
        ).fetchone()
        account_row = conn.execute(
            """SELECT window_started_at, failed_attempts FROM login_account_attempts
               WHERE email_key_hash=?""",
            (email_key_hash,),
        ).fetchone()
    pair_limited = bool(
        pair_row is not None
        and now - pair_row["window_started_at"] < LOGIN_WINDOW_SECONDS
        and pair_row["failed_attempts"] >= LOGIN_FAILURE_LIMIT
    )
    account_limited = bool(
        account_row is not None
        and now - account_row["window_started_at"] < LOGIN_WINDOW_SECONDS
        and account_row["failed_attempts"] >= LOGIN_ACCOUNT_FAILURE_LIMIT
    )
    return pair_limited or account_limited


def record_login_attempt(db_path: Path, email: str, client_ip: str, success: bool) -> None:
    email_key_hash, ip_hash = _rate_limit_identity(email, client_ip)
    now = time.time()
    with DB_LOCK, _connect(Path(db_path), busy_timeout_ms=AUTH_BUSY_TIMEOUT_MS) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if success:
            # A successful account login clears failed attempts across all source IPs.
            conn.execute("DELETE FROM login_attempts WHERE email_key_hash=?", (email_key_hash,))
            conn.execute("DELETE FROM login_account_attempts WHERE email_key_hash=?", (email_key_hash,))
            return

        pair_row = conn.execute(
            """SELECT window_started_at FROM login_attempts
               WHERE email_key_hash=? AND ip_hash=?""",
            (email_key_hash, ip_hash),
        ).fetchone()
        if pair_row is None or now - pair_row["window_started_at"] >= LOGIN_WINDOW_SECONDS:
            conn.execute(
                """INSERT INTO login_attempts
                   (email_key_hash, ip_hash, window_started_at, failed_attempts, updated_at)
                   VALUES (?, ?, ?, 1, ?)
                   ON CONFLICT(email_key_hash, ip_hash) DO UPDATE SET
                     window_started_at=excluded.window_started_at,
                     failed_attempts=1,
                     updated_at=excluded.updated_at""",
                (email_key_hash, ip_hash, now, now),
            )
        else:
            conn.execute(
                """UPDATE login_attempts SET failed_attempts=failed_attempts+1, updated_at=?
                   WHERE email_key_hash=? AND ip_hash=?""",
                (now, email_key_hash, ip_hash),
            )

        account_row = conn.execute(
            "SELECT window_started_at FROM login_account_attempts WHERE email_key_hash=?",
            (email_key_hash,),
        ).fetchone()
        if account_row is None or now - account_row["window_started_at"] >= LOGIN_WINDOW_SECONDS:
            conn.execute(
                """INSERT INTO login_account_attempts
                   (email_key_hash, window_started_at, failed_attempts, updated_at)
                   VALUES (?, ?, 1, ?)
                   ON CONFLICT(email_key_hash) DO UPDATE SET
                     window_started_at=excluded.window_started_at,
                     failed_attempts=1,
                     updated_at=excluded.updated_at""",
                (email_key_hash, now, now),
            )
        else:
            conn.execute(
                """UPDATE login_account_attempts SET failed_attempts=failed_attempts+1, updated_at=?
                   WHERE email_key_hash=?""",
                (now, email_key_hash),
            )


def begin_login_attempt(db_path: Path, email: str, client_ip: str) -> bool:
    """Atomically reserve per-IP and account-wide login attempts.

    Each email/IP pair gets five attempts and each account gets twenty attempts
    across all IPs per 15-minute window. Successful verification clears both scopes.
    """
    email_key_hash, ip_hash = _rate_limit_identity(email, client_ip)
    now = time.time()
    with DB_LOCK, _connect(Path(db_path), busy_timeout_ms=AUTH_BUSY_TIMEOUT_MS) as conn:
        conn.execute("BEGIN IMMEDIATE")
        pair_row = conn.execute(
            """SELECT window_started_at, failed_attempts FROM login_attempts
               WHERE email_key_hash=? AND ip_hash=?""",
            (email_key_hash, ip_hash),
        ).fetchone()
        account_row = conn.execute(
            """SELECT window_started_at, failed_attempts FROM login_account_attempts
               WHERE email_key_hash=?""",
            (email_key_hash,),
        ).fetchone()

        pair_active = pair_row is not None and now - pair_row["window_started_at"] < LOGIN_WINDOW_SECONDS
        account_active = account_row is not None and now - account_row["window_started_at"] < LOGIN_WINDOW_SECONDS
        if pair_active and pair_row["failed_attempts"] >= LOGIN_FAILURE_LIMIT:
            return True
        if account_active and account_row["failed_attempts"] >= LOGIN_ACCOUNT_FAILURE_LIMIT:
            return True

        if pair_active:
            conn.execute(
                """UPDATE login_attempts SET failed_attempts=failed_attempts+1, updated_at=?
                   WHERE email_key_hash=? AND ip_hash=?""",
                (now, email_key_hash, ip_hash),
            )
        else:
            conn.execute(
                """INSERT INTO login_attempts
                   (email_key_hash, ip_hash, window_started_at, failed_attempts, updated_at)
                   VALUES (?, ?, ?, 1, ?)
                   ON CONFLICT(email_key_hash, ip_hash) DO UPDATE SET
                     window_started_at=excluded.window_started_at,
                     failed_attempts=1,
                     updated_at=excluded.updated_at""",
                (email_key_hash, ip_hash, now, now),
            )

        if account_active:
            conn.execute(
                """UPDATE login_account_attempts SET failed_attempts=failed_attempts+1, updated_at=?
                   WHERE email_key_hash=?""",
                (now, email_key_hash),
            )
        else:
            conn.execute(
                """INSERT INTO login_account_attempts
                   (email_key_hash, window_started_at, failed_attempts, updated_at)
                   VALUES (?, ?, 1, ?)
                   ON CONFLICT(email_key_hash) DO UPDATE SET
                     window_started_at=excluded.window_started_at,
                     failed_attempts=1,
                     updated_at=excluded.updated_at""",
                (email_key_hash, now, now),
            )
    return False


def consume_user_action(
    db_path: Path,
    user_id: int,
    action: str,
    limit: int,
    window_seconds: int,
) -> bool:
    """Atomically consume one per-user action quota in a fixed time window."""
    if not isinstance(user_id, int) or user_id <= 0:
        raise ValueError("A valid user ID is required for action throttling.")
    if not isinstance(action, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", action):
        raise ValueError("A valid action name is required for throttling.")
    if not isinstance(limit, int) or not 1 <= limit <= 10000:
        raise ValueError("The action limit must be between 1 and 10000.")
    if not isinstance(window_seconds, int) or not 1 <= window_seconds <= 86400:
        raise ValueError("The action window must be between 1 and 86400 seconds.")

    now = time.time()
    window_start = int(now // window_seconds) * window_seconds
    with DB_LOCK, _connect(Path(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """INSERT INTO user_action_rate_limits
                   (user_id, action, window_started_at, attempts, updated_at)
               VALUES (?, ?, ?, 1, ?)
               ON CONFLICT(user_id, action) DO UPDATE SET
                   attempts=CASE
                       WHEN user_action_rate_limits.window_started_at=excluded.window_started_at
                       THEN MIN(user_action_rate_limits.attempts+1, ?)
                       ELSE 1
                   END,
                   window_started_at=excluded.window_started_at,
                   updated_at=excluded.updated_at""",
            (user_id, action, window_start, now, limit + 1),
        )
        row = conn.execute(
            "SELECT attempts FROM user_action_rate_limits WHERE user_id=? AND action=?",
            (user_id, action),
        ).fetchone()
    return bool(row and int(row["attempts"]) <= limit)


def password_reset_email_configured() -> bool:
    host = os.getenv("JOB_BEEPER_SMTP_HOST", "").strip()
    sender = os.getenv("JOB_BEEPER_SMTP_FROM", "").strip()
    username = os.getenv("JOB_BEEPER_SMTP_USERNAME", "").strip()
    password = os.getenv("JOB_BEEPER_SMTP_PASSWORD", "")
    try:
        port = int(os.getenv("JOB_BEEPER_SMTP_PORT", "587"))
    except ValueError:
        return False
    return bool(host and sender and 0 < port < 65536 and bool(username) == bool(password))


def allow_password_reset_request(db_path: Path, email: str, client_ip: str) -> bool:
    """Limit reset emails to five per account and thirty per IP per 15 minutes."""
    normalized = email.strip().lower()[:254] if isinstance(email, str) else ""
    ip = client_ip.strip()[:255] if isinstance(client_ip, str) else ""
    now = time.time()
    limits = (
        (_token_hash(f"password-reset-email:{normalized}"), 5),
        (_token_hash(f"password-reset-ip:{ip or 'unknown'}"), 30),
    )
    with DB_LOCK, _connect(Path(db_path), busy_timeout_ms=AUTH_BUSY_TIMEOUT_MS) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "DELETE FROM password_reset_rate_limits WHERE window_started_at < ?",
            (now - 24 * 60 * 60,),
        )
        rows = {
            key: conn.execute(
                "SELECT window_started_at,attempts FROM password_reset_rate_limits WHERE limit_key=?",
                (key,),
            ).fetchone()
            for key, _limit in limits
        }
        for key, limit in limits:
            row = rows[key]
            if (
                row is not None
                and now - float(row["window_started_at"]) < PASSWORD_RESET_WINDOW_SECONDS
                and int(row["attempts"]) >= limit
            ):
                return False
        for key, _limit in limits:
            row = rows[key]
            if row is not None and now - float(row["window_started_at"]) < PASSWORD_RESET_WINDOW_SECONDS:
                conn.execute(
                    "UPDATE password_reset_rate_limits SET attempts=attempts+1 WHERE limit_key=?",
                    (key,),
                )
            else:
                conn.execute(
                    """INSERT INTO password_reset_rate_limits(limit_key,window_started_at,attempts)
                       VALUES(?,?,1) ON CONFLICT(limit_key) DO UPDATE SET
                         window_started_at=excluded.window_started_at,attempts=1""",
                    (key, now),
                )
    return True


def create_password_reset_token(db_path: Path, email: str) -> tuple[str, str] | None:
    try:
        normalized_email = _normalize_email(email)
    except ValueError:
        return None
    now = time.time()
    token = secrets.token_urlsafe(32)
    with DB_LOCK, _connect(Path(db_path), busy_timeout_ms=AUTH_BUSY_TIMEOUT_MS) as conn:
        conn.execute("BEGIN IMMEDIATE")
        user = conn.execute(
            "SELECT id,email FROM users WHERE email_normalized=? AND status='active'",
            (normalized_email,),
        ).fetchone()
        if user is None:
            return None
        user_id = int(user["id"])
        conn.execute(
            "UPDATE password_reset_tokens SET used_at=? WHERE user_id=? AND used_at IS NULL",
            (now, user_id),
        )
        conn.execute(
            """INSERT INTO password_reset_tokens(user_id,token_hash,created_at,expires_at)
               VALUES(?,?,?,?)""",
            (user_id, _token_hash(token), now, now + PASSWORD_RESET_TTL_SECONDS),
        )
    return str(user["email"]), token


def discard_password_reset_token(db_path: Path, token: str) -> None:
    if not isinstance(token, str) or not token:
        return
    with DB_LOCK, _connect(Path(db_path), busy_timeout_ms=AUTH_BUSY_TIMEOUT_MS) as conn:
        conn.execute(
            "UPDATE password_reset_tokens SET used_at=? WHERE token_hash=? AND used_at IS NULL",
            (time.time(), _token_hash(token)),
        )


def complete_password_reset(db_path: Path, token: str, password: str) -> bool:
    if not isinstance(token, str) or not token or len(token) > 256:
        return False
    _validate_password(password)
    password_hash = _PASSWORD_HASHER.hash(password)
    now = time.time()
    timestamp = _utc_iso(now)
    with DB_LOCK, _connect(Path(db_path), busy_timeout_ms=AUTH_BUSY_TIMEOUT_MS) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """SELECT t.user_id FROM password_reset_tokens t
               JOIN users u ON u.id=t.user_id
               WHERE t.token_hash=? AND t.used_at IS NULL AND t.expires_at>?
                 AND u.status='active'""",
            (_token_hash(token), now),
        ).fetchone()
        if row is None:
            return False
        user_id = int(row["user_id"])
        conn.execute(
            "UPDATE users SET password_hash=?,updated_at=? WHERE id=?",
            (password_hash, timestamp, user_id),
        )
        conn.execute(
            "UPDATE sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL",
            (timestamp, user_id),
        )
        conn.execute(
            "UPDATE password_reset_tokens SET used_at=? WHERE user_id=? AND used_at IS NULL",
            (now, user_id),
        )
    return True


def send_password_reset_email(email: str, reset_url: str) -> None:
    """Send a one-time reset link using the configured SMTP relay."""
    if not password_reset_email_configured():
        raise RuntimeError("Password reset email is not configured.")
    host = os.environ["JOB_BEEPER_SMTP_HOST"].strip()
    port = int(os.getenv("JOB_BEEPER_SMTP_PORT", "587"))
    message = EmailMessage()
    message["Subject"] = "Reset your Break-up password"
    message["From"] = os.environ["JOB_BEEPER_SMTP_FROM"].strip()
    message["To"] = email
    message.set_content(
        "We received a request to reset your Break-up password.\n\n"
        f"Use this one-time link within 30 minutes:\n{reset_url}\n\n"
        "If you did not request this, you can ignore this email."
    )
    context = ssl.create_default_context()
    server_type = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
    server_options = {"timeout": 10}
    if port == 465:
        server_options["context"] = context
    with server_type(host, port, **server_options) as server:
        if port != 465:
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
        username = os.getenv("JOB_BEEPER_SMTP_USERNAME", "").strip()
        if username:
            server.login(username, os.getenv("JOB_BEEPER_SMTP_PASSWORD", ""))
        server.send_message(message)
