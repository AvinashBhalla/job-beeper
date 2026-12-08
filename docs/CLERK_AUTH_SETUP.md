# Legacy Clerk authentication (disabled in production)

Production uses the app's first-party email/password sign-in, Argon2id password
hashes, and cookie-backed sessions. Do not configure Clerk variables in the
production environment. Account recovery uses the app's one-time password reset
flow and requires the SMTP settings in `PASSWORD_RESET_SETUP.md`.

The remaining Clerk integration code is retained only for historical identity
records and older environments; production does not initialize Clerk when its
publishable key is absent.

The dashboard uses Clerk for Google and verified email sign-in when
`CLERK_PUBLISHABLE_KEY` is set. The FastAPI service verifies Clerk session JWTs
against the instance JWKS and checks the `azp` claim against
`CLERK_AUTHORIZED_PARTIES`. Set the latter to the exact browser origins allowed
to use the API, separated by commas. The default is limited to localhost on
port 8001 for development.

The Clerk publishable key is public and is returned by `/api/auth/clerk/config`
for the browser SDK. Never put a Clerk secret key in dashboard code or this
endpoint. JWT signatures are verified with the Clerk instance's public JWKS.

The development instance's session token is configured to include the primary
email, email verification status, and first/last name. Email must be verified
before Job Beeper accepts the session. Existing local accounts are linked on
first Clerk sign-in by the same verified email; their local user ID, role,
preferences, and profile remain authoritative. New Clerk users are created as
members and enter the existing profile onboarding flow. Clerk metadata never
grants administrator access.

On the development dashboard, Clerk sign-in appears in the authentication card
at `/dashboard/` after the development publishable key and exact browser origin
are configured. The Clerk component handles its own password recovery; the
separate local password-reset form is for local-password accounts and requires
the SMTP configuration documented in `PASSWORD_RESET_SETUP.md`.

Clerk is the only sign-in interface. Local password and Google authentication
handlers remain on the server for existing signed sessions, but are not shown
as sign-in choices. Configure the Clerk development key in the development
server environment and set its authorized party to the development origin. The production instance and
production domain are intentionally not configured by this change; before
launch, create/configure Clerk's production instance and set its production
publishable key and exact public origin separately.

Required Python package: `PyJWT[crypto]` (added to `v2/requirements.txt`).

For a local PowerShell server, set the development key and origins before
starting Uvicorn:

```powershell
$env:CLERK_PUBLISHABLE_KEY = "<development publishable key>"
$env:CLERK_AUTHORIZED_PARTIES = "http://127.0.0.1:8001,http://localhost:8001"
python -m uvicorn v2.radar:app --host 127.0.0.1 --port 8001
```

Docker Compose passes these two environment variables through in both the
development and production manifests. Keep the production publishable key and
allowed origin in the production environment only.
