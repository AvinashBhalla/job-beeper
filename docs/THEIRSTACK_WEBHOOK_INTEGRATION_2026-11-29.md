# TheirStack webhook integration — 29 November 2026

## Decision

Use TheirStack's `job.new` webhook as an additive, vendor-provided job feed. It does not replace LinkedIn or the existing ATS/relay collectors. It does not poll TheirStack's search API; webhook events still consume credits according to the account plan. TheirStack documents one job record per event, a stable event ID and job ID, and a Markdown description field that may be absent. When present, the receiver stores the description alongside the employer posting URL, location, seniority/work-mode metadata, and technology slugs, then sends the job through the existing dedupe, evaluation, and notification pipeline.

This is an ingestion integration, not a freshness guarantee. TheirStack's webhook event is sent when a job in a saved search is discovered by TheirStack. Its documentation describes a default scan interval of 10 minutes, while upstream sources can be refreshed on different schedules. It therefore cannot promise discovery within 120 seconds or that it will always beat applicants.

## Current code behavior

- Endpoint: `POST /api/webhooks/theirstack`
- Event subscribed to: `job.new`; other signed event types are acknowledged and ignored.
- Authentication: raw-body HMAC-SHA256 in `X-TheirStack-Signature-256`, compared in constant time. The secret is `THEIRSTACK_WEBHOOK_SECRET` and must be at least 16 characters.
- Safe handling: JSON only, 1 MiB request-body limit, HTTPS posting URL only, no fetching of URLs supplied in webhook payloads, no storage of hiring-team personal data, and no logging of payload contents or secrets.
- Idempotency: event ID is recorded after successful processing; provider job ID is also the stable `(source, source_job_id)` key, so duplicate events do not create duplicate listings or alerts.
- Matching and alerts: jobs are evaluated using current admin/member preferences and existing rules. Notification delivery remains under existing per-user opt-in and delivery controls.
- Activation: disabled by default. The admin source toggle appears as “TheirStack (webhook)”. The server secret must be configured before the toggle can be saved as enabled.
- No `THEIRSTACK_API_KEY` is required for inbound webhook ingestion. A separate, budgeted TheirStack API polling source is now implemented on the dev branch; see `docs/THEIRSTACK_API_POLLING_2026-11-29.md`. Polling does not replace or disable webhook ingestion.

## Setup required from the owner

1. Provide a reachable **public HTTPS callback** for the isolated development service at `/api/webhooks/theirstack`. Dev currently binds to `127.0.0.1:8001` and is intended to stay loopback-only. Do not open port 8001 to the internet. A tunnel or narrowly routed HTTPS proxy is required; it should expose only the webhook route to the dev service.
2. Generate a random signing secret with at least 32 characters. Add it as `THEIRSTACK_WEBHOOK_SECRET` to the dev service's secret environment. Do not paste the secret into chat, source control, config JSON, or logs.
3. In the admin preferences UI, enable **TheirStack (webhook)** after the environment secret is present.
4. In TheirStack, create a saved **job** search and its webhook:
   - choose `job_new` only;
   - use the public HTTPS callback URL from step 1;
   - enter the same signing secret from step 2;
   - choose “From now on” to avoid importing a historical backlog;
   - set a daily event/credit cap appropriate to the account plan;
   - keep the search narrow enough to avoid unnecessary matching events and charges.
5. Send a provider test event, then confirm Source Health shows TheirStack activity and inspect one received description, direct URL, match result, and notification decision in dev.

The current development endpoint is not publicly reachable from TheirStack. Until the callback ingress and secret are configured, the source must stay disabled; the code alone cannot receive events.

## Provider comparison

| Provider | Fit for early job alerts | What is available now | Decision |
| --- | --- | --- | --- |
| TheirStack | Broad, multi-source, event-driven; upstream discovery still varies | Signed job webhooks with full job payloads; TheirStack account/search/webhook and public HTTPS callback are needed | Implemented as the first integration; disabled pending setup |
| Bright Data | LinkedIn-specific candidate, but it is a separate vendor-managed collection path and may carry separate cost/terms | The opened control-panel scraper is configured for LinkedIn people profiles. Bright Data's public product page lists separate job-listings scrapers and a 5,000-record monthly free tier, then pay-as-you-go pricing; the example output is a summary, and no job scraper configuration/API credentials are present in this application environment | Not wired yet. Revisit only after selecting/configuring the job-listings product and reviewing account terms, price, and whether its returned descriptions meet our full-JD requirement |
| LinkUp Custom Feeds | Useful for complete employer-posted details, but not an early-alert feed | The linked product describes daily CSV/XML/JSON feeds and a demo/commercial onboarding path | Not selected for real-time alerts. Revisit if a daily quality/backfill feed is wanted and LinkUp provides feed access |

The Bright Data page shown in the browser is not the job scraper, and LinkUp's daily feed does not meet the current freshness goal. No provider account was changed, no scraper was run, and no paid service was activated.

## Operational limits

- A TheirStack event reflects TheirStack's discovery time, not necessarily the employer's exact publication time. The provider's `date_posted` is date precision in the documented job schema; the integration preserves TheirStack's `discovered_at` metadata but records our own receipt time as the app's discovery time.
- TheirStack may retry failed webhook events hourly for up to 48 hours and can deliver duplicates. The receiver returns success only after ingestion and notification decisions complete; stable IDs make retries idempotent.
- Provider `technology_slugs` are added only to skill scoring. They do not by themselves assign a vague title to a role category or bypass the configured role-match requirement.
- A daily provider limit can discard events after the cap is reached. Choose a cap intentionally and monitor TheirStack's webhook delivery/usage page.
- The integration does not bypass LinkedIn rate limits, rotate identities/IP addresses, or fetch employer pages. It stores the provider's `final_url` when it is a valid public HTTPS URL, falling back to the provider job URL.
- No live webhook has been received in this workspace because no TheirStack account credentials, public HTTPS callback, or dev secret are configured.

## Official references

- [TheirStack Search Jobs API](https://theirstack.com/en/docs/api-reference/jobs/search_jobs_v1)
- [TheirStack Job.New event schema](https://theirstack.com/en/docs/webhooks/event-type/webhook_job_new)
- [Receive TheirStack webhook events](https://theirstack.com/en/docs/webhooks/receive-theirstack-events-in-your-webhook-endpoint)
- [Verify TheirStack webhook signatures](https://theirstack.com/en/docs/webhooks/verify-webhook-signatures)
- [Limit webhook event volume](https://theirstack.com/en/docs/webhooks/limit-how-much-a-webhook-can-send)
- [Bright Data LinkedIn Jobs Scraper](https://brightdata.com/products/web-scraper/linkedin/jobs)
- [LinkUp Custom Feeds](https://www.linkup.com/products/custom-feeds)
