import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from v2 import radar


class LinkedInDescriptionRepairTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "jobs.db"
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """CREATE TABLE jobs(
                    id INTEGER PRIMARY KEY,
                    source TEXT,
                    source_job_id TEXT,
                    company TEXT,
                    title TEXT,
                    location TEXT,
                    url TEXT,
                    source_posted_at TEXT,
                    posted_precision TEXT,
                    discovered_at TEXT,
                    description TEXT,
                    description_format TEXT,
                    source_details_json TEXT,
                    source_owner_user_id INTEGER
                )"""
            )
        finally:
            conn.close()

    def tearDown(self):
        self.temp_dir.cleanup()

    def _insert_job(self, job_id: str, *, version: int, description: str = "short captured JD"):
        details = {
            "linkedin_detail_fetch_status": "fetched",
            "linkedin_detail_extraction_version": version,
        }
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """INSERT INTO jobs(
                    source,source_job_id,company,title,location,url,source_posted_at,
                    posted_precision,discovered_at,description,description_format,
                    source_details_json,source_owner_user_id
                ) VALUES('linkedin',?,?,?,?,?,?,?,?,?,'plain',?,NULL)""",
                (
                    job_id,
                    "Example Co",
                    "Software Engineer",
                    "Bengaluru, India",
                    f"https://www.linkedin.com/jobs/view/{job_id}/",
                    None,
                    "unknown",
                    "2026-11-29T00:00:00+00:00",
                    description,
                    json.dumps(details),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def test_retries_older_successfully_fetched_linkedin_details_even_when_short(self):
        self._insert_job("legacy-short", version=1)
        self._insert_job("current", version=2)
        with patch.object(radar, "DB_PATH", self.db_path):
            pending = radar._linkedin_pending_detail_jobs()
        self.assertEqual([job["source_job_id"] for job in pending], ["legacy-short"])
        self.assertEqual(
            pending[0]["source_details"]["linkedin_detail_fetch_status"],
            "retry_pending",
        )

    def test_linkedin_description_extraction_keeps_the_complete_posting_tail(self):
        ending = "Final qualification marker must survive extraction."

        class Response:
            status_code = 200
            text = (
                "<html><body><main><div class='show-more-less-html__markup'>"
                "<p>About the job</p><p>"
                + ("Full posting experience and responsibilities. " * 1200)
                + "</p><ul><li>Build reliable services.</li></ul><p>"
                + ending
                + "</p></div></main></body></html>"
            )

        with patch.object(radar, "_linkedin_http_get", return_value=Response()):
            description = radar._linkedin_job_description(
                "https://www.linkedin.com/jobs/view/1234567890/"
            )

        self.assertTrue(description.endswith(ending))
        self.assertIn("• Build reliable services.", description)
        self.assertGreater(len(description), 50_000)


if __name__ == "__main__":
    unittest.main()
