# TheirStack API polling for dev — 29 November 2026

## What it adds

`theirstack_api` is a separate hourly source using TheirStack's official `POST /v1/jobs/search` API. It complements the existing signed `theirstack` webhook; neither replaces LinkedIn, other ATS sources, nor the webhook. API results use the shared ingestion, dedupe, matching, experience extraction, and alert-decision pipeline. TheirStack's `description` is stored as Markdown, and its technology slugs are available to skill matching.

The poll request searches jobs posted within 14 days and discovered by TheirStack within the current day or previous day. It passes the configured target-role phrases, excludes known TheirStack provider IDs, and requests up to the remaining local credit allowance. That rolling window limits stale results but means a high-volume period can exceed the daily cap; the API source is a backup and cannot promise every posting or real-time delivery.

## Credit protection

- TheirStack documents 1 credit for every job returned. Repeating a search can charge again, so the poller sends `job_id_not` for recently stored API/webhook IDs and does not call the API if a previously returned response remains in its durable pending queue.
- The VM reserves the full requested result count before each request. Confirmed `X-Credits-Charged` and `X-Credits-Remaining` headers settle the reservation. If a response is ambiguous or unmetered, the full reservation remains held instead of being assumed free.
- Hard local cap: **8 credits per UTC day**, **200 per UTC month**, and **8 results per request**. The TheirStack workspace showed 350 free monthly credits when the key was created; the 200-credit app cap leaves at least 150 for workspace use outside this poller. External app/webhook use is not in the local ledger. A provider-side 402 is handled without retrying around the balance limit.
- No auto-recharge or purchase is enabled. The hourly cadence respects the provider's published rate limits but is not a claim about source freshness.

## Secret and environment

- The TheirStack key was created in workspace 222284 as **Break-Up dev job search API**, with expiry **27 February 2027**.
- It is stored only on the dev VM in `/home/ubuntu/.config/job-beeper/dev-theirstack.env`, mode 0600, and passed to the container as `THEIRSTACK_API_KEY`. The key value must never be committed, logged, printed, or pasted into chat. The admin status panel reports presence only.
- `v2/config.dev.json` enables polling at 3600 seconds. `v2/config.json` keeps it disabled for production. The admin source toggle can disable dev polling; saving changes still requires the server key when the source remains enabled.
- Dev service is loopback-only at VM `127.0.0.1:8001`, typically viewed through the existing SSH tunnel at local `http://127.0.0.1:8002`. Production was not configured or changed.

## Operations and limitations

- Source Health lists **TheirStack API (budgeted polling)** separately from **TheirStack (webhook)**. The Source Health view shows key presence, local daily/monthly credits, reservations, provider balance from the last metered response, pending queue rows, and last request time. This view is admin-only and never returns the key.
- Initial API results are treated as an inventory baseline to avoid sending historical results as new-job alerts. Subsequent jobs flow through the app's existing eligibility rules. Development's notification policy remains whatever is stored in dev; this integration does not change it.
- The provider records its own `discovered_at`, not the employer's exact publication time. The current API search is periodic; it cannot guarantee delivery in 120–150 seconds. Prefer the webhook for lower-latency provider events when its callback is publicly reachable.
- A local hard cap cannot account for credits spent directly in TheirStack or by separate webhook searches. Check TheirStack usage before changing caps or enabling additional provider searches.
- Existing historical jobs are not re-fetched or rewritten by this poller. New API results include the full returned description. The durable queue prevents a process restart after a response from causing the same pending provider IDs to be requested again.

## Official references

- [TheirStack Search Jobs API](https://theirstack.com/en/docs/api-reference/jobs/search_jobs_v1)
- [Pagination and free-plan result limits](https://theirstack.com/en/docs/api-reference/pagination)
- [How credits work](https://theirstack.com/en/docs/pricing/credits)
- [Avoiding duplicate job charges](https://theirstack.com/en/docs/api-reference/guides/avoid-getting-same-jobs-twice)
- [Fetching jobs periodically](https://theirstack.com/en/docs/guides/fetch-jobs-periodically)
