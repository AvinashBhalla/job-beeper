import time
import unittest
from unittest.mock import patch

from v2 import himalayas_feed, radar


class HimalayasIntegrationTests(unittest.TestCase):
    def test_collector_maps_india_feed_jobs_to_common_schema(self):
        posting = himalayas_feed.IndiaJob(
            guid="https://himalayas.app/companies/example/jobs/platform-engineer",
            application_url="https://himalayas.app/companies/example/jobs/platform-engineer?utm_source=api",
            title="Platform Engineer",
            company="Example",
            description="**Requirements:**\n\n- 3 years of Python.",
            expires_at=int(time.time()) + 86400,
            updated_at=int(time.time()) - 120,
        )
        with patch.object(radar.himalayas_feed, "search_india_page", side_effect=[[posting], []]):
            jobs = radar.himalayas_collect({})
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["source"], "himalayas")
        self.assertEqual(jobs[0]["source_job_id"], posting.guid)
        self.assertEqual(jobs[0]["url"], posting.application_url)
        self.assertEqual(jobs[0]["description_format"], "markdown")
        self.assertEqual(jobs[0]["source_details"]["expires_at"], posting.expires_at)
        self.assertEqual(jobs[0]["source_details"]["listing_url"], posting.guid)

    def test_himalayas_uses_documented_hourly_poll_limit(self):
        config = radar._default_config()
        config["source_enabled"] = {}
        config = radar.validate_config(config)
        self.assertEqual(config["poll_seconds"]["himalayas"], 3600)
