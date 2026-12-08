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

## Local OCI Email Delivery

For the local Windows Better Auth trial, run `powershell -ExecutionPolicy Bypass -File .\scripts\configure-local-smtp.ps1` and enter the Oracle-generated SMTP username and password at the prompts. The password is entered as a secure string, then saved with Windows DPAPI in `%LOCALAPPDATA%\BreakUpRadarLocal\oci-smtp.credential.xml`; the file is restricted to the current Windows user. The local runner decrypts it in memory and supplies it to the Python and Better Auth services. Run the app as the same Windows user that configured the credential.

The local runner uses OCI Mumbai (`smtp.email.ap-mumbai-1.oci.oraclecloud.com`, port `587`) and the registered sender `noreply@notification.ap-mumbai-1.oci.oraclecloud.com`. The credential file is outside the repository. Remove it to disable local SMTP. Do not share the SMTP credential or add it to source control.
