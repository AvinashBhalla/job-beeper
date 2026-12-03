# Candidate profile and first-run onboarding

## Member flow

1. Members use Clerk for Google or verified email sign-in.
2. A newly created member, including a new Google member, completes first-run setup before job APIs are available. Existing accounts are grandfathered and continue to the dashboard.
3. Choosing **Cancel setup** signs the member out and leaves the profile incomplete. On the next sign-in, setup opens again; the member can continue or cancel again.
4. Resume upload (PDF or DOCX, up to the parser limit) is required and parsing starts as soon as the file is selected. LinkedIn's official profile export ZIP or supported CSV is optional and imports automatically on selection. Suggestions from both files are combined.
5. Parsers return bounded role-category, skill, certification, name, and phone suggestions. The member reviews and edits them before saving. Locations and total experience are entered by the member; neither is inferred or prefilled. Location is optional, and selected locations scope remote work geographically. Work modes are required.
6. Uploaded documents and the full extracted document text are discarded after parsing. On the review step, members may select individual source-backed career details and explicitly opt in to save them for future resume tailoring. Saved evidence is private to the account, can be reviewed under **Resume**, and can be deleted there. If consent is not selected, no career evidence is stored.
7. A completed profile is scoped to its account and can be edited later through Preferences. The existing dashboard and job evaluation flow are reused.

## Current parser limits

Resume and LinkedIn suggestions use deterministic extraction for a finite skill vocabulary, supported LinkedIn export files, and position-title evidence for role-category classification. The optional career evidence list captures bounded text snippets from recognized resume sections and structured LinkedIn positions, projects, education, certifications, and skills. LinkedIn archive processing is restricted to supported CSV files; the ZIP and complete raw work history are not retained. Name and phone are editable suggestions. Neither parser infers locations or total experience; members enter these themselves. Extraction may miss details, so all suggestions remain editable.

Resume profile evidence is scoped to the authenticated account and stored in `candidate_career_evidence`. Upload parsing is deterministic and does not call the hosted job-description LLM providers. Tailored document generation, missing-skill questions, and template selection are not part of the current release; see `docs/RESUME_TAILORING.md` for the staged design.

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
