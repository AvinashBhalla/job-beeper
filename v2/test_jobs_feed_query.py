"""Regression tests for filtering and paging before loading job details."""
import gc
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from v2 import auth, radar, user_preferences


class JobsFeedQueryTests(TestCase):
    def setUp(self):
        temp_dir = TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.addCleanup(gc.collect)  # Release legacy SQLite handles before Windows cleanup.
        db_path = Path(temp_dir.name) / "feed.sqlite"
        database = patch.multiple(
            radar, DB_PATH=db_path, RUNTIME_CONFIG_PATH=db_path.with_name("config.json")
        )
        database.start()
        self.addCleanup(database.stop)
        radar.init_db()
        self.member = auth.create_user(db_path, "member@example.com", "member-password-long")
        recent = radar.iso(radar.now() - timedelta(hours=1))
        old = radar.iso(radar.now() - timedelta(days=4))
        with radar.connect_sqlite(db_path) as conn:
            conn.executemany(
                """INSERT INTO jobs (
                       id, source, source_job_id, company, title, location, url, description,
                       discovered_at, first_seen_at, last_seen_at, source_owner_user_id,
                       canonical_opportunity_id
                   ) VALUES (?, 'linkedin', ?, ?, 'Python Developer', 'India', '',
                             ?, ?, ?, ?, ?, ?)""",
                [
                    (job_id, str(job_id), company, "Work on 100%_remote Python services.",
                     timestamp, timestamp, timestamp, owner, job_id)
                    for job_id, company, timestamp, owner in [
                        (1, "Zeta", recent, None), (2, "Alpha", recent, 2),
                        (3, "Alpha", old, 1), (4, "Alpha", recent, None),
                    ]
                ],
            )
            conn.execute(
                """INSERT INTO job_evaluations VALUES
                   (4, ?, '', 1, 90, '["Global evidence"]', NULL, NULL, 1, '[]')""",
                (recent,),
            )
            conn.execute(
                """INSERT INTO notification_ledger
                       (canonical_opportunity_id, status, created_at, updated_at)
                   VALUES (4, 'sent', ?, ?)""",
                (recent, recent),
            )
        self.admin = {"id": 1, "role": "admin"}

    def test_search_and_date_range_respect_visibility_and_page_clamping(self):
        params = dict(user=self.member, search="%_remote", source="LinkedIn", per_page=1)
        recent = radar.jobs(**params, minutes=4320, max_age_hours=72, sort="company")
        self.assertEqual([job["id"] for job in recent["jobs"]], [4])
        self.assertEqual(recent["jobs"][0]["notification_status"], "not_eligible")
        self.assertEqual(recent["pagination"]["total"], 2)
        self.assertTrue(recent["pagination"]["has_next"])
        last = radar.jobs(**params, all_time=True, page=99)
        self.assertEqual([job["id"] for job in last["jobs"]], [3])
        self.assertEqual(last["pagination"]["page"], 3)
        self.assertFalse(last["pagination"]["has_next"])

    def test_admin_search_and_score_filter_include_global_evaluation(self):
        result = radar.jobs(
            user=self.admin, all_time=True, sort="match", search="Global evidence",
            min_score=55, alertable_only=True, per_page=1,
        )
        self.assertEqual(result["pagination"]["total"], 1)
        self.assertEqual(result["jobs"][0]["id"], 4)
        self.assertEqual(result["jobs"][0]["notification_status"], "sent")

    def test_complete_preferences_bootstrap_once_and_keep_matched_visibility(self):
        user_preferences.save_user_preferences(
            radar.DB_PATH, self.member["id"],
            {"target_roles": ["Python Developer"], "locations": ["India"]},
        )
        with patch.object(
            radar, "ensure_user_job_evaluations_initialized",
            wraps=radar.ensure_user_job_evaluations_initialized,
        ) as initialize:
            first = radar.jobs(user=self.member, all_time=True, per_page=1)
            second = radar.jobs(user=self.member, all_time=True, per_page=1, page=2)
        initialize.assert_called_once()
        self.assertEqual(first["pagination"]["total"], 3)
        self.assertEqual([job["id"] for job in first["jobs"]], [4])
        self.assertEqual([job["id"] for job in second["jobs"]], [1])
        self.assertTrue(second["jobs"][0]["likely_match"])
