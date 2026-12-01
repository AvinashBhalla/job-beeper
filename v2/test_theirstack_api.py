from __future__ import annotations

import unittest
from unittest.mock import patch

from v2 import radar, theirstack_api


class TheirStackPortalCoverageTests(unittest.TestCase):
    def test_supported_portal_domains_include_requested_sites(self):
        domains = set(theirstack_api.PORTAL_SOURCE_DOMAINS)
        self.assertTrue({
            "linkedin.com", "hiringcafe.com", "interndoor.com", "wellfound.com",
            "arc.dev", "flexjobs.com", "cutshort.io", "hirist.com", "foundit.in",
            "peerlist.io", "welcometothejungle.com", "remoteok.com",
            "weworkremotely.com",
        }.issubset(domains))

    def test_normalizer_keeps_provider_and_attributes_the_original_portal(self):
        normalized = theirstack_api.normalize_provider_job({
            "id": 987,
            "job_title": "Backend Engineer",
            "company": "Example",
            "source_url": "https://wellfound.com/company/example/jobs/123",
            "final_url": "https://jobs.lever.co/example/123",
            "date_posted": "2026-12-01T08:30:00Z",
            "description": "Build reliable services.",
        })
        self.assertIsNotNone(normalized)
        self.assertEqual(normalized["url"], "https://jobs.lever.co/example/123")
        self.assertEqual(normalized["source_details"]["provider"], "theirstack_api")
        self.assertEqual(normalized["source_details"]["job_board"], "wellfound")

    def test_api_poll_filters_to_supported_domains_and_keeps_credit_limit(self):
        search = unittest.mock.Mock(return_value=([], {"charged": 0, "remaining": 350}))
        with (
            patch.object(radar.theirstack_api, "api_key_configured", return_value=True),
            patch.object(radar, "_theirstack_api_pending_jobs", return_value=[]),
            patch.object(radar, "_theirstack_api_reserve", return_value=(44, 8)),
            patch.object(radar, "_theirstack_api_known_ids", return_value=[]),
            patch.object(radar, "_theirstack_api_finish_reservation") as finish,
            patch.object(radar, "_record_source_page"),
            patch.object(radar.theirstack_api, "search", search),
        ):
            jobs = radar.theirstack_api_collect({"target_roles": ["Software Engineer"]})

        self.assertEqual(jobs, [])
        payload = search.call_args.args[0]
        self.assertEqual(payload["url_domain_or"], list(theirstack_api.PORTAL_SOURCE_DOMAINS))
        self.assertEqual(payload["limit"], 8)
        self.assertEqual(payload["posted_at_max_age_days"], 14)
        finish.assert_called_once_with(44, metering={"charged": 0, "remaining": 350}, successful=True)


if __name__ == "__main__":
    unittest.main()
