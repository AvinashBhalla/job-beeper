import unittest
from unittest.mock import patch

from v2 import radar, remoteok_feed


class RemoteOkIntegrationTests(unittest.TestCase):
    def test_collector_keeps_only_india_eligible_remote_jobs(self):
        worldwide = remoteok_feed.Job(
            job_id="1", title="Platform Engineer", company="Example",
            location="Worldwide", url="https://remoteok.com/remote-jobs/platform-engineer-example-1",
            description="<p>Remote worldwide. Build Python APIs.</p>", posted_at=None,
            posted_precision="unknown", source_details={
                "provider": "remoteok", "listing_url": "https://remoteok.com/remote-jobs/platform-engineer-example-1",
                "source_region": "Worldwide", "key_skills": ["python"], "attribution_required": True,
            },
        )
        us_only = remoteok_feed.Job(
            job_id="2", title="Platform Engineer", company="Example US",
            location="US Only", url="https://remoteok.com/remote-jobs/platform-engineer-example-us-2",
            description="<p>Remote, but candidates must be in the United States.</p>", posted_at=None,
            posted_precision="unknown", source_details={
                "provider": "remoteok", "listing_url": "https://remoteok.com/remote-jobs/platform-engineer-example-us-2",
                "source_region": "US Only", "key_skills": ["python"], "attribution_required": True,
            },
        )
        with patch.object(radar.remoteok_feed, "fetch_jobs", return_value=[worldwide, us_only]):
            jobs = radar.remoteok_collect({})

        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["source"], "remoteok")
        self.assertIn("worldwide", jobs[0]["location"].casefold())
        self.assertIn("india eligible", jobs[0]["location"].casefold())
        self.assertEqual(jobs[0]["url"], worldwide.url)
        self.assertEqual(jobs[0]["source_details"]["listing_url"], worldwide.url)
        self.assertEqual(jobs[0]["description_format"], "markdown")
        self.assertTrue(radar.location_allowed(
            jobs[0]["location"], {"locations": ["Remote, India"], "remote_only": True},
        ))
