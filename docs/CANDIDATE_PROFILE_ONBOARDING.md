# Candidate profile and first-run onboarding

## Member flow

1. Members use Clerk for Google or verified email sign-in.
2. A newly created member, including a new Google member, completes first-run setup before job APIs are available. Existing accounts are grandfathered and continue to the dashboard.
3. Choosing **Cancel setup** signs the member out and leaves the profile incomplete. On the next sign-in, setup opens again; the member can continue or cancel again.
4. Resume upload (PDF or DOCX, up to the parser limit) is required and parsing starts as soon as the file is selected. LinkedIn's official profile export ZIP or supported CSV is optional and imports automatically on selection. Suggestions from both files are combined.
5. Parsers return bounded role-category, skill, certification, name, and phone suggestions. The member reviews and edits them before saving. Locations and total experience are entered by the member; neither is inferred or prefilled. Location is optional, and selected locations scope remote work geographically. Work modes are required.
6. Only the accepted structured profile fields and preferences are stored. Uploaded documents, raw extracted text, and raw work-history entries are not retained. Position titles may be used internally to classify job categories and extract skills, but work history is not displayed or saved.
7. A completed profile is scoped to its account and can be edited later through Preferences. The existing dashboard and job evaluation flow are reused.

## Current parser limits

Resume and LinkedIn suggestions use deterministic extraction for a finite skill vocabulary, supported LinkedIn export files, and position-title evidence for role-category classification. LinkedIn archive processing is restricted to supported CSV files and does not retain raw work history. Name and phone are editable suggestions. Neither parser infers locations or total experience; members enter these themselves. Extraction may miss details, so all suggestions remain editable.

## Account recovery

- Password reset uses a one-time token stored only as a hash, expires after 30 minutes, is rate-limited by email/IP, and revokes existing sessions when used.
- Configure outbound SMTP before enabling recovery in a hosted environment. See `docs/PASSWORD_RESET_SETUP.md`.
- Signup reports duplicate email addresses and directs the user to sign in or reset the password. This intentionally reveals account existence to give the requested recovery guidance; keep signup rate limiting enabled.

## Before public production signup

- Configure and test outbound email for address verification and recovery. Email/password signup currently creates an immediately usable account; do not expose that mode publicly without email verification controls.
- Review the consent and retention language for phone numbers and structured career history.
- Add operational monitoring and abuse controls for public signup and uploads. Signup currently has an IP-based rate limit; upload formats and sizes are bounded.
- Decide whether newly registered accounts should receive Telegram alerts only after they explicitly connect Telegram and enable alerts.

See `docs/CLERK_AUTH_SETUP.md` for Clerk setup and account-linking behavior. New identity sign-ins require a verified email; local account roles and profile data remain authoritative.
