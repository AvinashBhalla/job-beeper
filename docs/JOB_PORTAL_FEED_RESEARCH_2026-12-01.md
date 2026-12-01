# Job portal feed access and expansion plan

Reviewed 1 December 2026. This review distinguishes official APIs/feeds from third-party scrapers. “No verified feed” means this review did not find a documented, redistribution-ready source; it does not prove no private partner arrangement exists.

## Sources that can be integrated through documented feeds

| Source | Access route | What the product can ingest | Freshness constraints | Decision |
| --- | --- | --- | --- | --- |
| Remote OK | Public JSON at `https://remoteok.com/api` | Full description, tags, company, location, posted time, original listing and apply links | Upstream publication/refresh latency is not guaranteed | Integrated locally; poll every 15 minutes and retain source credit and original job links |
| We Work Remotely | Public RSS feed exists, but its API/data terms prohibit using its data to build a job-search service unless WWR confirms the use is permitted | RSS includes title, company, description, region and listing URL | RSS freshness is unspecified | Connector is present but disabled; request written permission before activation |
| Jobicy | Public JSON API | Structured job fields, full description, salary when supplied, source listing, timestamps | The API intentionally releases new listings three hours after source publication; polling faster does not remove that delay. Current guidance says to begin an automated sync no more than hourly. | Existing parser configured locally; poll hourly, keep Jobicy attribution and link; treat as a breadth source, not a rapid alert source |
| Himalayas | Public Remote Jobs API | Sanitized full description, job/company, country/time-zone restrictions, expiry, and Himalayas apply link | Responses are cached for an hour or more; more frequent polling does not improve freshness | Existing collector reconnected locally; poll hourly, show Himalayas as the source, and apply through its supplied link |

Remote OK, Himalayas and Jobicy use the application's shared job normalization, duplicate handling, relevance matching, and alert path. The WWR parser is retained but disabled pending written clearance. The active production image has not yet been rebuilt with these local changes. Production config in the working tree enables only the three reviewed feeds; generic defaults remain disabled. Verify the actual persisted production config during deployment.

Official documentation:

- [Remote OK API and feed use](https://remoteok.com/faq) requires source credit and links to original job pages.
- [We Work Remotely public RSS feed](https://weworkremotely.com/remote-job-rss-feed) is publicly available, but its [API/data terms](https://weworkremotely.com/api-terms-and-guidelines) say not to use its data to build a job-search service and direct integrators to ask if their use is permitted. Treat the RSS invitation and the product-use restriction as unresolved until WWR confirms in writing.
- [Jobicy API and RSS documentation](https://jobicy.com/jobs-rss-feed) allows integration in job-discovery products with attribution, requires at least one second between requests, and documents a three-hour publication delay.
- [Himalayas API reference](https://himalayas.app/docs/remote-jobs-api) documents its schema, limits, and cache duration. [Himalayas API terms](https://himalayas.app/terms) require its attribution and apply link, allow displaying listings on apps the operator runs, prohibit forwarding the feed to other aggregators, and require removing expired jobs.

Other documented feeds considered:

| Provider | Finding | Recommendation |
| --- | --- | --- |
| Remotive | Its public API is deliberately delayed by 24 hours and says listings must link to Remotive; its terms prohibit sending listings to third-party job sites and using the public listings to collect signups. It says a paid private API exists, but the permitted downstream use and freshness need to be written into a quote. | Not a fast-feed candidate. Ask for written JobBeeper redistribution permission and actual delivery-lag SLA before paying. |
| Arbeitnow | The no-key API aggregates mainly European/German jobs and updates hourly. Its API post says commercial use requires contacting the provider and proposing a monthly fee. | Low relevance to India-first matching; consider only if a licensed global/India feed is offered in writing. |
| Job Opportunities API | Its terms permit downstream display/redistribution; the Explore tier is capped at 1,000 records/month and Growth is listed at €80/month for 60,000 records plus a delta feed. | Best next broad licensed API pilot if the free tier/key is available; measure India coverage, JD completeness, and first-seen delay before paying. |

## Portals requested

| Portal | Current finding | Practical path |
| --- | --- | --- |
| Wellfound | Its [terms](https://wellfound.com/terms) prohibit harvesting/scraping, copying/distributing content except where explicitly allowed, and competitive use. No public job-listing API was found. | Ask Wellfound for a written partner feed/API license for a job-discovery app. Otherwise use a provider with an explicit data license. |
| Arc | Its [terms](https://arc.dev/terms) prohibit transferring platform information, competitive use, scripted scraping/crawling, and monitoring. | Request partner access; do not run a crawler. |
| FlexJobs | Its [terms](https://www.flexjobs.com/termsofuse.aspx) prohibit automated scraping and using its data to provide a competing product. The [affiliate program](https://www.flexjobs.com/affiliate-program) is a referral path, not a listing-data feed. | Pursue a licensed content/affiliate arrangement; affiliate links alone do not populate JobBeeper listings. |
| Cutshort | Its [terms](https://cutshort.io/terms) say API/MCP is approval- and plan-dependent and limit use to the customer’s own genuine hiring (or an approved agency’s client recruiting); credentials/data may not be extended to unrelated parties. | The existing parser must remain disabled for JobBeeper's multi-user feed unless Cutshort grants a suitable redistribution license. |
| Hirist | [Hirist terms](https://recruit.hirist.com/terms-condition) prohibit crawling/scraping, circumvention, copying/distribution, and deep links without consent. No public job feed/API was found. | Request a partner feed or include Hirist listings only through a licensed aggregator. |
| Foundit | [Foundit's terms](https://www.foundit.in/info/terms-of-use) restrict copying, downloading, transmitting, and crawling outside the service's permitted purpose. No public redistribution API/feed was found. | Request a formal data partnership. |
| Peerlist | The [published terms](https://peerlist.io/legal/peerlist-terms-conditions.pdf) describe the platform, but this review found no official public job-search API/feed or redistribution license. A project titled “Job Opportunities API” on Peerlist is a separate vendor, not a Peerlist API. | Ask Peerlist for a feed/API and written rights; otherwise get listings through a licensed provider. |
| Welcome to the Jungle | Its [terms](https://www.welcometothejungle.com/en/pages/terms) prohibit automated scraping/copying/downloading except limited public search indexing. No public job feed/API was found. | Request partner access or licensed supplier coverage. |
| Remote.co | Its [terms](https://remote.co/tos) prohibit aggregating/copying its information without express written consent and prohibit using the site to build a competing service. | Written license only. |
| Working Nomads | Its [terms](https://www.workingnomads.com/terms-and-conditions) prohibit using its service to build a competitive product. No current public redistribution API was verified. | Ask for an API/content partnership; do not consume its website as a feed. |
| Virtual Vocations | Its [terms](https://www.virtualvocations.com/disclaimer/) prohibit scraping, aggregating, reproducing and distributing the site without prior written consent. | Written license only. |
| Dribbble | The current official [API docs](https://developer.dribbble.com/v2/jobs/) cover creating/posting jobs, not reading a job-search feed; Dribbble's API guidance says not to build a competing Jobs service. | Not a source for this product absent explicit partner permission. |
| Authentic Jobs | Historical third-party API references exist, but the current official API-doc URL did not resolve during this review, and no current downstream-use license was verified. | Ask Authentic Jobs to confirm current API availability, rights, and rate limits before building. |
| Jobspresso, Pangian, SkipTheDrive, Virtual Vocations, PowerToFly, Landing.jobs, Career Vault, JustRemote | No current official feed/API plus multi-user redistribution permission was verified for the proposed use during this review. JustRemote's published [terms](https://justremote.co/terms) do not provide a jobs API or an explicit feed license. | Request each site's written content-feed terms, or use a provider whose contract explicitly allows display in JobBeeper. |

The same default applies to other portals raised earlier (including InternDoor and HiringCafe): do not infer redistribution rights from a public webpage, RSS/XML endpoint, browser-visible API, or third-party scraper. Use the portal's documented feed/API, a contract, or a data vendor's explicit downstream-display license.

## Broader licensed coverage

1. **Existing TheirStack integration:** it already supplies jobs across many source domains, including major portals and ATS systems, but is polled on a budgeted cadence and is not a real-time LinkedIn guarantee. TheirStack reports that it discovers 71% of jobs with a source-posted timestamp within three hours. The actual plan, source coverage, and remaining credits must be checked in the connected account before increasing polling. See [freshness methodology](https://theirstack.com/en/docs/data/job/freshness), [source filters](https://theirstack.com/en/docs/guides/how-to-find-jobs-by-source), and [API polling guide](https://theirstack.com/en/docs/guides/fetch-jobs-periodically).
2. **Job Opportunities API:** its [terms](https://jobopportunitiesapi.org/terms) expressly permit displaying and redistributing delivered records in a product, including on the free plan with visible attribution; a paid plan is white-label. The [Explore plan](https://jobopportunitiesapi.org/docs/account/plans) currently provides 1,000 records/month; Growth lists €80/month for 60,000 records and a delta feed. It is a potentially useful, licensed way to add employer-direct coverage. No key is configured in this checkout, so it is not part of the running product. Its docs distinguish API `listed_after` from employer `posted_at` and warn that employer timestamps may lag API arrival by days; test the first-seen freshness before paying for more volume.
3. **ATS feeds already supported by this codebase:** Greenhouse, Lever, Ashby, Workday, SmartRecruiters, Workable, and other public ATS career feeds are generally better for full descriptions and direct employer apply links. Add specific employer boards where candidates follow those companies; each ATS feed only covers its own employers. This gives reliable employer-direct breadth but does not mirror every portal.

## Recommendation

- Release Remote OK, Himalayas and Jobicy with source attribution, expiry handling, and conservative polling. Keep WWR disabled until written permission is received.
- Measure for at least one week: count, duplicate rate, fraction matching preferences, description completeness, and `first_seen_at - source_posted_at` by provider. Do not use discovery time alone when a source's feed deliberately delays publication.
- For the portals without a compatible public feed, pursue partner access or use an explicitly licensed provider. The best next technical experiment is a tightly filtered Job Opportunities API free-key pilot, followed by a costed plan only if its India/role coverage and observed freshness beat existing TheirStack results.
- Increasing poll frequency cannot overcome a provider's cache/index delay. Keep LinkedIn freshness as a separate reliability objective; additional broad remote-job feeds improve breadth, not LinkedIn immediacy.
