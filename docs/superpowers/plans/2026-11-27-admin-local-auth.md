# Dedicated Admin Sign-In Implementation Plan

> **For agentic workers:** Use the existing workspace and execute each task in order.

**Goal:** Add a separate local admin sign-in and session-only admin workspace while leaving member sign-in on Clerk.

**Architecture:** Reuse the existing Argon2 password hashes, SQLite sessions, CSRF cookies, and login throttles. Serve a dedicated no-Clerk login page at `/admin/login` and the existing workspace at `/admin`; require local admin sessions for every `require_admin` API.

**Tech Stack:** FastAPI, SQLite, Argon2, vanilla JavaScript and HTML.

**Spec:** `docs/superpowers/specs/2026-11-27-admin-local-auth-design.md`

## Global Constraints

- Members continue to authenticate through Clerk at `/`.
- Only active `admin` rows may create or use an admin session.
- Admin APIs reject Clerk bearer tokens.
- Keep same-origin validation, rate limiting, Argon2, CSRF validation, and secure cookie settings.
- Admin password setup is a hidden-prompt CLI action; never accept passwords as CLI arguments.

## Review Focus

- Member credentials submitted to the admin route receive a generic authentication failure.
- Clerk-authenticated admin sessions are routed to `/admin/login` and cannot call privileged APIs.
- An expired or disabled admin session cannot load `/admin` or mutate privileged APIs.
- A member cookie session cannot access privileged APIs even if it has a forged bearer header.
- Mutating requests from the admin workspace retain the CSRF cookie/header contract.

## Files

- Modify `v2/auth.py` and `v2/auth_admin.py` for hidden-prompt admin password setup and session revocation.
- Modify `v2/radar.py` for admin login, admin-only route guards, and `/admin` route serving.
- Modify `dashboard/auth.js`, `dashboard/app.js`, and `dashboard/index.html` for Clerk-admin redirection and cookie-only admin mode.
- Create `dashboard/admin-login.html` and `dashboard/admin-login.js` for the isolated sign-in screen.

## Tasks

### Task 1: Provision a local admin password

- Add a transaction-safe `auth.set_admin_password(db_path, email, password)` that accepts active admins only, requires at least 12 characters, updates the Argon2 hash, and revokes existing sessions/reset tokens.
- Add `set-admin-password --email ...` to `v2.auth_admin`; prompt for and confirm the password without echoing it or placing it in argv.

### Task 2: Require local sessions for admin access

- Add `/api/admin/auth/login` using same-origin validation and existing login attempt reservation. Verify password, require `role='admin'`, and use `_issue_user_session`; return one generic 401 for all invalid attempts.
- Make `require_admin` reject `request.state.auth_method == 'clerk'` before checking role.
- Make `/api/auth/me` return a specific admin-login-required error for Clerk admins so the client can redirect to `/admin/login`.
- Serve `/admin/login` from the standalone page. Serve `/admin` only when its session cookie resolves to an active admin; otherwise redirect to `/admin/login`.

### Task 3: Isolate the admin workspace from Clerk

- Add the standalone login form; submit only to `/api/admin/auth/login`, show generic errors, and navigate to `/admin` after success.
- On `/admin`, skip Clerk initialization and use the existing cookie-backed `auth.js` client.
- Route valid admin session requests from `/` to `/admin` so Clerk does not override the admin cookie.

### Task 4: Document and inspect

- Document the route and CLI command in `v2/README.md`.
- Inspect the changed auth paths and compile the Python modules; do not add or run tests unless requested.
