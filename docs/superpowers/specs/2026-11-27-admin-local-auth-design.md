# Dedicated Admin Sign-In

## Intent

Give administrators a separate local email/password sign-in at `/admin/login`; keep Clerk as the member sign-in at `/`. Admins land in the existing workspace at `/admin`.

## Approved approach

Reuse the app's Argon2 password verification, rate limiting, CSRF-protected cookie sessions, and SQLite user roles. Add no auth dependency. Better Auth would duplicate working session primitives and require a second identity/session migration.

## Behavior

- Admin login accepts active users with `role='admin'` only and returns the same generic credential error for invalid or member accounts.
- `/admin` serves the existing workspace only for an active local admin session. The workspace skips Clerk on this route.
- Every endpoint protected by `require_admin` requires a local session; Clerk bearer tokens cannot access admin APIs.
- A Clerk-authenticated admin visiting the member route is sent to `/admin/login`.
- A hidden-prompt CLI command lets an operator set or rotate a local admin password without transmitting it to Clerk.
- Member Clerk sign-in and member routes remain unchanged.

## Constraints

- Keep existing Argon2 password hashes, account/IP throttling, same-origin checks, cookie policy, and CSRF checks.
- A password reset revokes existing sessions.
- Do not expose whether an email is an admin through the login response.
