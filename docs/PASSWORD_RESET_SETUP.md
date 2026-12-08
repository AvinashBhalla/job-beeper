# Password reset email setup

The password recovery page is available for email/password accounts. The API sends a one-use link only when an active account exists, while returning the same success response for known and unknown addresses. The reset token is random, stored only as a SHA-256 digest, expires in 30 minutes, and is invalidated after one use. Completing a reset revokes the account's existing sessions. Requests are limited to five per account and thirty per IP per 15 minutes.

Configure these environment variables on the application service:

| Variable | Required | Meaning |
| --- | --- | --- |
| `JOB_BEEPER_SMTP_HOST` | Yes | SMTP server hostname |
| `JOB_BEEPER_SMTP_PORT` | No | `587` for STARTTLS (default) or `465` for implicit TLS |
| `JOB_BEEPER_SMTP_FROM` | Yes | Verified sender address, optionally with a display name |
| `JOB_BEEPER_SMTP_USERNAME` | No | SMTP login username |
| `JOB_BEEPER_SMTP_PASSWORD` | No | SMTP login password or provider app password |
| `JOB_BEEPER_PUBLIC_ORIGIN` | Production | Public HTTPS origin used to build reset links |

Keep SMTP credentials in the VM's secret environment or deployment secret store. Do not add them to `config.json`, source control, browser code, or logs. Port 587 always uses STARTTLS; port 465 uses TLS from connection start. Other ports are treated as STARTTLS.

If SMTP is not configured, the reset request endpoint returns a clear service-configuration error and sends no link. After configuring variables, restart the application and verify delivery using a dedicated test account and mailbox before relying on account recovery in production.
