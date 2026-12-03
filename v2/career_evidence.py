"""Private, user-scoped career evidence extracted from resume and LinkedIn files."""
from __future__ import annotations

import re
import sqlite3
import json
import os
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from v2.sqlite_store import connect as connect_sqlite

MAX_EVIDENCE_ITEMS = 120
MAX_EVIDENCE_TEXT_CHARS = 1_800
MAX_EVIDENCE_TOTAL_CHARS = 120_000
SOURCES = {"resume", "linkedin"}
KINDS = {"experience", "project", "education", "certification", "skill", "achievement", "summary", "other"}
ENCRYPTION_KEY_ENV = "JOB_RADAR_CAREER_EVIDENCE_ENCRYPTION_KEY"


class CareerEvidenceKeyError(RuntimeError):
    """Private evidence storage is unavailable because encryption is not configured."""


def _connect(path: Path) -> sqlite3.Connection:
    conn = connect_sqlite(path)
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_schema(db_path: Path) -> None:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(path) as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS candidate_career_evidence (
                evidence_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                source TEXT NOT NULL CHECK (source IN ('resume','linkedin')),
                payload_ciphertext BLOB NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, source, payload_ciphertext)
            )"""
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_candidate_career_evidence_user "
            "ON candidate_career_evidence(user_id, source, evidence_id)"
        )


def normalize_items(source: str, items: Any) -> list[dict[str, str]]:
    if source not in SOURCES:
        raise ValueError("Career evidence source must be resume or linkedin.")
    if not isinstance(items, list) or len(items) > MAX_EVIDENCE_ITEMS:
        raise ValueError(f"Career evidence must contain at most {MAX_EVIDENCE_ITEMS} items.")
    normalized: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    total = 0
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Career evidence items must be objects.")
        kind = str(item.get("kind") or "other").strip().casefold()
        if kind not in KINDS:
            raise ValueError("Career evidence contains an unsupported category.")
        content = item.get("text")
        source_ref = item.get("source_ref", "")
        if not isinstance(content, str) or not isinstance(source_ref, str):
            raise ValueError("Career evidence text and source must be text.")
        content = "\n".join(part.strip() for part in content.replace("\x00", " ").splitlines() if part.strip())
        content = re.sub(r"[\x01-\x08\x0b\x0c\x0e-\x1f\x7f]", "", content).strip()
        content = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[email]", content)
        source_ref = re.sub(r"[\x00-\x1f\x7f]", "", source_ref).strip()[:100]
        if not content:
            continue
        if len(content) > MAX_EVIDENCE_TEXT_CHARS:
            raise ValueError(f"Each career evidence item must be {MAX_EVIDENCE_TEXT_CHARS} characters or fewer.")
        total += len(content)
        if total > MAX_EVIDENCE_TOTAL_CHARS:
            raise ValueError("Career evidence exceeds the supported total size.")
        key = (kind, content.casefold(), source_ref.casefold())
        if key in seen:
            continue
        seen.add(key)
        normalized.append({"source": source, "kind": kind, "content": content, "source_ref": source_ref})
    return normalized


def normalize_sources(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, dict) or set(value) - SOURCES:
        raise ValueError("Career evidence must be grouped by resume or linkedin source.")
    normalized = [
        item
        for source in ("resume", "linkedin")
        for item in normalize_items(source, value.get(source, []))
    ]
    if len(normalized) > MAX_EVIDENCE_ITEMS or sum(len(item["content"]) for item in normalized) > MAX_EVIDENCE_TOTAL_CHARS:
        raise ValueError("Career evidence exceeds the supported profile limit.")
    return normalized


def _fernet() -> Fernet:
    key = os.getenv(ENCRYPTION_KEY_ENV, "").strip()
    if not key:
        raise CareerEvidenceKeyError("Career evidence encryption is not configured.")
    try:
        return Fernet(key.encode("ascii"))
    except (UnicodeEncodeError, ValueError):
        raise CareerEvidenceKeyError("Career evidence encryption is not configured correctly.") from None


def ensure_encryption_configured() -> None:
    _fernet()


def _encrypted_payload(item: dict[str, str], cipher: Fernet) -> bytes:
    payload = json.dumps(
        {key: item[key] for key in ("kind", "content", "source_ref")},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return cipher.encrypt(payload.encode("utf-8"))


def replace_all_in_connection(conn: sqlite3.Connection, user_id: int, items: list[dict[str, str]]) -> None:
    cipher = _fernet() if items else None
    encrypted = [
        (int(user_id), item["source"], _encrypted_payload(item, cipher))
        for item in items
    ]
    conn.execute("DELETE FROM candidate_career_evidence WHERE user_id=?", (int(user_id),))
    conn.executemany(
        "INSERT INTO candidate_career_evidence(user_id,source,payload_ciphertext) VALUES(?,?,?)",
        encrypted,
    )


def replace_source(db_path: Path, user_id: int, source: str, items: Any) -> int:
    normalized = normalize_items(source, items)
    cipher = _fernet() if normalized else None
    encrypted = [
        (int(user_id), source, _encrypted_payload(item, cipher))
        for item in normalized
    ]
    with _connect(Path(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM candidate_career_evidence WHERE user_id=? AND source=?", (int(user_id), source))
        conn.executemany(
            "INSERT INTO candidate_career_evidence(user_id,source,payload_ciphertext) VALUES(?,?,?)",
            encrypted,
        )
    return len(normalized)


def list_for_user(db_path: Path, user_id: int) -> list[dict[str, Any]]:
    with _connect(Path(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT evidence_id,source,payload_ciphertext,created_at
               FROM candidate_career_evidence WHERE user_id=?
               ORDER BY source,evidence_id""",
            (int(user_id),),
        ).fetchall()
    if not rows:
        return []
    cipher = _fernet()
    items: list[dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(cipher.decrypt(bytes(row["payload_ciphertext"])).decode("utf-8"))
        except (InvalidToken, UnicodeDecodeError, json.JSONDecodeError, TypeError):
            raise CareerEvidenceKeyError("Saved career evidence could not be decrypted.") from None
        items.append({"evidence_id": row["evidence_id"], "source": row["source"], **payload, "created_at": row["created_at"]})
    return items


def clear_for_user(db_path: Path, user_id: int) -> int:
    with _connect(Path(db_path)) as conn:
        cursor = conn.execute("DELETE FROM candidate_career_evidence WHERE user_id=?", (int(user_id),))
        return max(0, int(cursor.rowcount))
