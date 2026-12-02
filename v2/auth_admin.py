"""Out-of-band Clerk admin bootstrap and password-account provisioning."""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from v2 import auth, user_preferences


def _db_path() -> Path:
    return Path(os.getenv("JOB_RADAR_DB", Path(__file__).resolve().parent / "jobs.db"))


def _legacy_candidate_config(db_path: Path) -> dict:
    configured_path = os.getenv("JOB_RADAR_CONFIG_PATH")
    candidates = [
        Path(configured_path) if configured_path else db_path.parent / "config.json",
        Path(__file__).resolve().parent / "config.json",
    ]
    for path in candidates:
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict):
            return payload
    return {}


def _admin_count(db_path: Path) -> int:
    with closing(sqlite3.connect(str(db_path))) as conn, conn:
        row = conn.execute("SELECT COUNT(*) FROM users WHERE role='admin'").fetchone()
    return int(row[0])


def _prompt_password() -> str:
    password = getpass.getpass("Password (minimum 12 characters): ")
    confirmation = getpass.getpass("Confirm password: ")
    if password != confirmation:
        raise ValueError("Passwords do not match.")
    if len(password) < auth.ADMIN_PASSWORD_MIN_LENGTH:
        raise ValueError("Passwords must be at least 12 characters.")
    return password


def _prompt_admin_password() -> str:
    password = getpass.getpass("New administrator password (minimum 12 characters): ")
    confirmation = getpass.getpass("Confirm administrator password: ")
    if password != confirmation:
        raise ValueError("Passwords do not match.")
    if len(password) < 12:
        raise ValueError("Administrator passwords must be at least 12 characters.")
    return password


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Provision Break-up beta accounts")
    subparsers = parser.add_subparsers(dest="command", required=True)
    admin_parser = subparsers.add_parser("create-admin", help="Create the first administrator account")
    admin_parser.add_argument("--email", required=True)
    clerk_admin_parser = subparsers.add_parser(
        "bootstrap-clerk-admin",
        help="Grant first-admin access to a verified Clerk account by email",
    )
    clerk_admin_parser.add_argument("--email", required=True)
    clerk_admin_parser.add_argument(
        "--clerk-user-id",
        help="Optionally bind the known Clerk user ID immediately",
    )
    user_parser = subparsers.add_parser("create-user", help="Create an ordinary beta user account")
    user_parser.add_argument("--email", required=True)
    set_admin_password_parser = subparsers.add_parser(
        "set-admin-password",
        help="Set or rotate a local password for an active administrator",
    )
    set_admin_password_parser.add_argument("--email", required=True)
    args = parser.parse_args(argv)

    db_path = _db_path()
    auth.init_auth_schema(db_path)
    user_preferences.init_preferences_schema(db_path)
    try:
        if args.command == "create-admin":
            if _admin_count(db_path):
                print("An administrator account already exists; bootstrap is disabled.", file=sys.stderr)
                return 1
            password = _prompt_password()
            user = auth.create_first_admin(db_path, args.email, password)
            # CLI bootstrap can run after the API process has already started;
            # migrate here as well as at startup so the admin feed is ready
            # without requiring a restart. Ordinary users never inherit it.
            user_preferences.migrate_first_admin_preferences(
                db_path, _legacy_candidate_config(db_path)
            )
        elif args.command == "bootstrap-clerk-admin":
            if _admin_count(db_path):
                print("An administrator account already exists; bootstrap is disabled.", file=sys.stderr)
                return 1
            user = auth.create_first_clerk_admin(
                db_path,
                args.email,
                clerk_user_id=args.clerk_user_id,
            )
            user_preferences.migrate_first_admin_preferences(
                db_path, _legacy_candidate_config(db_path)
            )
        elif args.command == "set-admin-password":
            password = _prompt_admin_password()
            user = auth.set_admin_password(db_path, args.email, password)
        else:
            if not _admin_count(db_path):
                print("Create the first administrator before provisioning beta users.", file=sys.stderr)
                return 1
            password = _prompt_password()
            user = auth.create_user(db_path, args.email, password, role="user")
            user_preferences.ensure_user_preferences(db_path, user["id"])
    except (ValueError, sqlite3.Error) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    message = "Updated administrator password for" if args.command == "set-admin-password" else "Created"
    print(f"{message} {user['role']} account: {user['email']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
