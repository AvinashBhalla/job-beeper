from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from v2 import ats_directory, auth, hirebase, radar


class HirebaseLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "jobs.sqlite3"
        self.db_patch = patch.object(radar, "DB_PATH", self.db)
        self.db_patch.start()
        with patch.object(radar, "DEFAULT_CONFIG_PATH", Path(radar.__file__).with_name("config.json")):
            radar.init_db()
        self.usage = {
            "subscription_status": "active",
            "period_start": "2026-11-01T00:00:00Z",
            "period_end": "2026-12-01T00:00:00Z",
            "used": 0, "included": 500, "remaining": 500,
        }

    def tearDown(self):
        self.db_patch.stop()
        self.tmp.cleanup()

    def test_reservation_enforces_monthly_daily_and_provider_caps(self):
        for _ in range(5):
            self.assertIsNotNone(radar._hirebase_reserve("linkedin", 4, self.usage))
        self.assertIsNone(radar._hirebase_reserve("linkedin", 1, self.usage))

    def test_monthly_cap_enforces_hirebase_free_tier_budget(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                """INSERT INTO hirebase_usage_ledger
                   (provider,created_at,period_start,period_end,estimated_jobs,returned_jobs,
                    reserved_jobs,status,included_used,included_remaining,response_verified)
                   VALUES(?,?,?,?,?,NULL,?,'reserved',NULL,NULL,0)""",
                ("linkedin", radar.iso(radar.now()), self.usage["period_start"],
                 self.usage["period_end"], 500, 500),
            )
        with patch.object(radar, "HIREBASE_MAX_DAILY_JOBS", 1000), \
             patch.object(radar, "HIREBASE_PROVIDER_DAILY_JOBS", 1000):
            self.assertIsNone(radar._hirebase_reserve("linkedin", 1, self.usage))

    def test_unknown_search_outcome_retains_full_reservation(self):
        with patch.object(radar, "HIREBASE_PROVIDER_DAILY_JOBS", 4):
            reservation = radar._hirebase_reserve("linkedin", 4, self.usage)
        radar._hirebase_finish_reservation(
            reservation, jobs_returned=None, usage_headers=None, uncertain=True
        )
        with closing(sqlite3.connect(self.db)) as conn, conn:
            row = conn.execute(
                "SELECT status,reserved_jobs,returned_jobs FROM hirebase_usage_ledger WHERE id=?",
                (reservation,),
            ).fetchone()
        self.assertEqual(row, ("unknown", 4, None))
        with patch.object(radar, "HIREBASE_PROVIDER_DAILY_JOBS", 4):
            self.assertIsNone(radar._hirebase_reserve("linkedin", 1, self.usage))

    def test_verified_search_replaces_estimate_with_actual_return_count(self):
        reservation = radar._hirebase_reserve("linkedin", 4, self.usage)
        radar._hirebase_finish_reservation(
            reservation, jobs_returned=3,
            usage_headers={"included_used": 3, "included_remaining": 497},
        )
        with closing(sqlite3.connect(self.db)) as conn, conn:
            row = conn.execute(
                "SELECT status,reserved_jobs,returned_jobs,included_remaining,response_verified "
                "FROM hirebase_usage_ledger WHERE id=?", (reservation,)
            ).fetchone()
        self.assertEqual(row, ("complete", 0, 3, 497, 1))

    def test_hirebase_collector_estimates_before_search_and_stores_normalized_jobs(self):
        item = {
            "_id": "job-1", "company_name": "Example", "job_title": "Python Engineer",
            "application_link": "https://www.linkedin.com/jobs/view/1", "job_board": "linkedin",
            "location_raw": "Bengaluru", "locations": [
                {"city": "Bengaluru", "region": "Karnataka", "country": "India"}
            ], "date_posted": "2026-11-09T12:00:00Z",
            "first_ingested": "2026-11-09T12:05:00Z", "description": "Python services",
        }
        radar._hirebase_set_window(
            "linkedin", last_polled_at="2026-11-09T10:00:00+00:00",
            window_start="2026-11-09T08:00:00+00:00", next_page=3,
        )
        calls = []
        state = {}

        def estimate(payload, requester=None):
            calls.append(("estimate", payload["job_board"][0], dict(payload)))
            return 1 if payload["job_board"] == ["linkedin"] else 0

        def search(payload, requester=None):
            calls.append(("search", payload["job_board"][0], dict(payload)))
            # Never request beyond the provider's estimate, even when the
            # configured per-request page cap is larger.
            self.assertEqual(payload["limit"], 1)
            return [item], {"included_used": 1, "included_remaining": 499}, {
                "page": 3, "total_pages": 5, "total_count": 18,
            }

        with patch.object(hirebase, "api_key_configured", return_value=True), \
             patch.object(hirebase, "usage_summary", return_value=dict(self.usage)), \
             patch.object(hirebase, "estimate", side_effect=estimate), \
             patch.object(hirebase, "search", side_effect=search), \
             patch.object(radar, "_hirebase_linkedin_fallback_needed", return_value=True), \
             patch.object(radar, "source_state", state), \
             patch.object(radar, "_record_source_page"), \
             patch.object(radar, "_record_source_board"):
            jobs = radar.hirebase_collect({})
            watermark = calls[0][2]
            self.assertEqual(watermark["ingested_after"], "2026-11-09T08:00:00+00:00")
            self.assertEqual(watermark["page"], 3)
            self.assertNotIn("days_ago", watermark)
            self.assertEqual(watermark["sort_by"], "first_ingested")
            self.assertEqual(watermark["sort_order"], "asc")
            self.assertIn("pending_watermarks", state["hirebase"])
            # Cursor is committed only after the caller has persisted/upserted jobs.
            radar._hirebase_commit_pending_watermarks()

        self.assertEqual([x[0] for x in calls], ["estimate", "search"])
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["source"], "hirebase")
        self.assertEqual(jobs[0]["source_job_id"], "linkedin:job-1")
        self.assertEqual(jobs[0]["company"], "Example")
        self.assertEqual(jobs[0]["source_details"]["first_ingested"], "2026-11-09T12:05:00Z")
        stored = radar._hirebase_get_window("linkedin")
        self.assertEqual(stored["next_page"], 4)
        self.assertEqual(stored["window_start"], "2026-11-09T08:00:00+00:00")
        self.assertNotEqual(stored["last_polled_at"], "2026-11-09T10:00:00+00:00")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            row = conn.execute(
                "SELECT provider,estimated_jobs,returned_jobs,status FROM hirebase_usage_ledger"
            ).fetchone()
        self.assertEqual(row, ("linkedin", 1, 1, "complete"))

    def test_zero_estimate_advances_provider_watermark_without_metered_search(self):
        calls = []
        with patch.object(hirebase, "api_key_configured", return_value=True), \
             patch.object(hirebase, "usage_summary", return_value=dict(self.usage)), \
             patch.object(hirebase, "estimate", side_effect=lambda payload, requester=None: calls.append(payload["job_board"][0]) or 0), \
             patch.object(hirebase, "search", side_effect=AssertionError("search must not run for zero estimate")), \
             patch.object(radar, "_hirebase_linkedin_fallback_needed", return_value=True), \
             patch.object(radar, "source_state", {}), \
             patch.object(radar, "_record_source_page"), \
             patch.object(radar, "_record_source_board"):
            jobs = radar.hirebase_collect({})
        self.assertEqual(jobs, [])
        self.assertEqual(calls, ["linkedin"])
        cursor = radar._hirebase_get_window("linkedin")
        self.assertIsNotNone(cursor)
        self.assertEqual(cursor["next_page"], 1)

    def test_collector_stops_all_provider_searches_after_429(self):
        response = Mock(status_code=429, headers={"Retry-After": "300"})
        response.status_code = 429
        exc = hirebase.HirebaseError("Hirebase request rate limit reached.", response=response)
        calls = []
        def estimate(payload, requester=None):
            calls.append(payload["job_board"][0])
            return 1
        with patch.object(hirebase, "api_key_configured", return_value=True), \
             patch.object(hirebase, "usage_summary", return_value=dict(self.usage)), \
             patch.object(hirebase, "estimate", side_effect=estimate), \
             patch.object(hirebase, "search", side_effect=exc), \
             patch.object(radar, "_hirebase_linkedin_fallback_needed", return_value=True), \
             patch.object(radar, "_set_source_rate_limit") as set_limit, \
             patch.object(radar, "_record_source_page"), \
             patch.object(radar, "_record_source_board"):
            jobs = radar.hirebase_collect({})
        self.assertEqual(jobs, [])
        self.assertEqual(calls, ["linkedin"])
        set_limit.assert_called_once()

    def test_default_config_has_optional_hirebase_off_and_five_minute_poll(self):
        base = radar._default_config()
        self.assertFalse(base["source_enabled"]["hirebase"])
        self.assertEqual(base["poll_seconds"]["hirebase"], 300)
        with patch.object(hirebase, "api_key_configured", return_value=False):
            with self.assertRaisesRegex(radar.HTTPException, "HIREBASE_API_KEY"):
                radar.validate_config({
                    **base, "source_enabled": {**base["source_enabled"], "hirebase": True}
                })
        with patch.object(hirebase, "api_key_configured", return_value=True):
            accepted = radar.validate_config({
                **base, "source_enabled": {**base["source_enabled"], "hirebase": True}
            })
        self.assertTrue(accepted["source_enabled"]["hirebase"])

    def test_status_reports_only_the_current_hirebase_billing_period(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                """INSERT INTO hirebase_usage_ledger
                   (provider,created_at,period_start,period_end,estimated_jobs,returned_jobs,
                    reserved_jobs,status,included_used,included_remaining,response_verified)
                   VALUES(?,?,?,?,?,NULL,?,'reserved',NULL,NULL,0)""",
                ("linkedin", "2026-10-01T00:00:00+00:00", "2026-10-01T00:00:00Z",
                 "2026-11-01T00:00:00Z", 120, 120),
            )
            conn.execute(
                """INSERT INTO hirebase_usage_ledger
                   (provider,created_at,period_start,period_end,estimated_jobs,returned_jobs,
                    reserved_jobs,status,included_used,included_remaining,response_verified)
                   VALUES(?,?,?,?,?,NULL,?,'reserved',NULL,NULL,0)""",
                ("linkedin", "2026-11-05T00:00:00+00:00", self.usage["period_start"],
                 self.usage["period_end"], 4, 4),
            )
        with patch.object(hirebase, "api_key_configured", return_value=False):
            status = radar.hirebase_status()
        self.assertEqual(status["budget"]["locally_counted_period_jobs"], 4)
        self.assertEqual(status["budget"]["last_metered_remaining"], None)

    def test_config_version_migration_forces_hirebase_off(self):
        migrated = radar._merge_config(
            {"config_version": 17, "source_enabled": {"hirebase": False}},
            {"config_version": 16, "source_enabled": {"hirebase": True}},
        )
        self.assertFalse(migrated["source_enabled"]["hirebase"])


class GlobalDirectoryApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "qa.sqlite3"
        self.config = Path(self.tmp.name) / "config.json"
        self.db_patch = patch.object(radar, "DB_PATH", self.db)
        self.config_patch = patch.object(radar, "RUNTIME_CONFIG_PATH", self.config)
        self.db_patch.start()
        self.config_patch.start()
        with patch.object(radar, "DEFAULT_CONFIG_PATH", Path(radar.__file__).with_name("config.json")):
            radar.init_db()
        auth.create_user(self.db, "global-admin@example.com", "a sufficiently strong test password", role="admin")
        auth.create_user(self.db, "global-member@example.com", "another sufficiently strong password", role="user")
        self.client = TestClient(radar.app, base_url="https://testserver")
        response = self.client.post("/api/admin/auth/login", json={
            "email": "global-admin@example.com", "password": "a sufficiently strong test password",
        })
        self.assertEqual(response.status_code, 200)
        self.csrf = self.client.cookies.get("job_beeper_csrf")

    def tearDown(self):
        self.client.close()
        self.config_patch.stop()
        self.db_patch.stop()
        self.tmp.cleanup()

    def test_admin_can_import_ccby_directory_as_discovered_candidates_only(self):
        seed = [
            {
                "provider": "greenhouse", "company_name": "Example",
                "board_key": "example", "board_url": "https://job-boards.greenhouse.io/example",
                "last_crawled": "2026-08-01", "collector_source": "greenhouse",
                "collector_available": True,
            },
            {
                "provider": "ashby", "company_name": "Other",
                "board_key": "other", "board_url": "https://jobs.ashbyhq.com/other",
                "last_crawled": "2026-07-12", "collector_source": "ashby",
                "collector_available": True,
            },
        ]
        with patch.object(ats_directory, "load_directory", return_value=seed):
            response = self.client.post(
                "/api/discovery/directories/last-round/import",
                headers={"X-CSRF-Token": self.csrf},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["boards_added"], 2)
        self.assertEqual(response.json()["review_status"], "discovered")
        self.assertEqual(response.json()["activation"], "none; imported candidates are not verified or scheduled")
        boards = self.client.get("/api/discovery/boards?limit=10").json()["boards"]
        self.assertEqual(len(boards), 2)
        self.assertTrue(all(board["review_status"] == "discovered" for board in boards))
        self.assertTrue(all(board["confidence"] == "low" for board in boards))
        self.assertEqual({board["directory_last_crawled"] for board in boards}, {"2026-08-01", "2026-07-12"})
        self.assertFalse(radar.get_config()["source_enabled"]["greenhouse"])
        self.assertFalse(radar.get_config()["source_enabled"]["ashby"])
        # A repeated import refreshes the existing provider/slug records; it must
        # not create duplicate employer rows or activate any source.
        with patch.object(ats_directory, "load_directory", return_value=seed):
            repeated = self.client.post(
                "/api/discovery/directories/last-round/import",
                headers={"X-CSRF-Token": self.csrf},
            )
        self.assertEqual(repeated.status_code, 200, repeated.text)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM employer_companies").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ats_board_registry").fetchone()[0], 2)
        summary = self.client.get("/api/discovery/coverage-summary")
        self.assertEqual(summary.status_code, 200)
        self.assertEqual(summary.json()["employer_boards_known"], 2)
        self.assertEqual(summary.json()["directory_seed_candidates"], 2)
        self.assertIsNone(summary.json()["market_coverage_percentage"])

    def test_verified_last_round_board_is_auto_activated_within_existing_board_cap(self):
        seed = [{
            "provider": "greenhouse", "company_name": "Example",
            "board_key": "example", "board_url": "https://job-boards.greenhouse.io/example",
            "last_crawled": "2026-08-01", "collector_source": "greenhouse",
            "collector_available": True,
        }]
        with patch.object(ats_directory, "load_directory", return_value=seed):
            imported = self.client.post(
                "/api/discovery/directories/last-round/import",
                headers={"X-CSRF-Token": self.csrf},
            )
        self.assertEqual(imported.status_code, 200, imported.text)
        with patch.object(radar.board_discovery, "probe_public_board", return_value={
            "provider": "greenhouse", "verified": True, "http_status": 200,
            "jobs_observed": 3, "verification_method": "public_board_endpoint_probe",
        }) as probe, patch.object(radar.board_scheduler, "sync_config") as sync:
            result = radar.auto_add_verified_global_ats_candidates()
        self.assertEqual(result, {"attempted": 1, "added": 1, "failed": 0})
        probe.assert_called_once()
        sync.assert_called_once()
        self.assertTrue(radar.get_config()["source_enabled"]["greenhouse"])
        self.assertTrue(any(
            item["token"] == "example" for item in radar.get_config()["greenhouse_boards"]
        ))
        with closing(sqlite3.connect(self.db)) as conn, conn:
            board = conn.execute(
                "SELECT review_status,confidence,baseline_pending FROM ats_board_registry"
            ).fetchone()
            self.assertEqual(board, ("active", "high", 1))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ats_global_discovery_candidates").fetchone()[0], 0)

    def test_verified_public_ats_candidates_are_added_for_configured_collectors(self):
        urls = {
            "avature": "https://acme.avature.net/CareerSite",
            "bamboohr": "https://acme.bamboohr.com/careers",
            "breezy": "https://acme.breezy.hr/",
            "freshteam": "https://acme.freshteam.com/jobs",
        }
        response = self.client.post("/api/discovery/global-candidates/import", json={
            "candidates": [self._global_candidate(url) for url in urls.values()],
        }, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(response.status_code, 200, response.text)
        with patch.object(radar.board_discovery, "probe_public_board", return_value={
            "verified": True, "http_status": 200, "jobs_observed": 1,
            "verification_method": "public_board_endpoint_probe",
        }), patch.object(radar.board_scheduler, "sync_config"):
            first = radar.auto_add_verified_global_ats_candidates(limit=2)
            second = radar.auto_add_verified_global_ats_candidates(limit=2)
        self.assertEqual(first, {"attempted": 2, "added": 2, "failed": 0})
        self.assertEqual(second, {"attempted": 2, "added": 2, "failed": 0})
        config = radar.get_config()
        for provider in urls:
            self.assertTrue(config["source_enabled"][provider])
            self.assertEqual(len(config[f"{provider}_boards"]), 1)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM ats_board_registry WHERE review_status='active'"
            ).fetchone()[0], 4)

    def test_transient_board_probe_errors_retry_after_backoff(self):
        candidate = self._global_candidate("https://job-boards.greenhouse.io/retry-example")
        imported = self.client.post("/api/discovery/global-candidates/import", json={
            "candidates": [candidate],
        }, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(imported.status_code, 200, imported.text)
        first_seen = radar.now().replace(microsecond=0)
        with patch.object(radar, "now", return_value=first_seen), \
             patch.object(radar.board_discovery, "probe_public_board", side_effect=RuntimeError("temporary")):
            failed = radar.auto_add_verified_global_ats_candidates()
        self.assertEqual(failed, {"attempted": 1, "added": 0, "failed": 1})
        with closing(sqlite3.connect(self.db)) as conn, conn:
            failed_at = conn.execute(
                "SELECT updated_at FROM ats_global_discovery_candidates"
            ).fetchone()[0]

        with patch.object(radar, "now", return_value=first_seen + radar.dt.timedelta(hours=1)):
            repeated = self.client.post("/api/discovery/global-candidates/import", json={
                "candidates": [candidate],
            }, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(repeated.status_code, 200, repeated.text)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            self.assertEqual(conn.execute(
                "SELECT updated_at FROM ats_global_discovery_candidates"
            ).fetchone()[0], failed_at)

        with patch.object(radar, "now", return_value=first_seen + radar.dt.timedelta(hours=5, minutes=59)):
            early = radar.auto_add_verified_global_ats_candidates()
        self.assertEqual(early["attempted"], 0)
        with patch.object(radar, "now", return_value=first_seen + radar.dt.timedelta(hours=6, seconds=1)), \
             patch.object(radar.board_discovery, "probe_public_board", return_value={"verified": True}), \
             patch.object(radar.board_scheduler, "sync_config"):
            retried = radar.auto_add_verified_global_ats_candidates()
        self.assertEqual(retried, {"attempted": 1, "added": 1, "failed": 0})

    def test_last_round_boards_are_interleaved_with_global_candidates(self):
        directory_url = "https://job-boards.greenhouse.io/directory-example"
        seed = [{
            "provider": "greenhouse", "company_name": "Directory Example",
            "board_key": "directory-example", "board_url": directory_url,
            "last_crawled": "2026-08-01", "collector_source": "greenhouse",
            "collector_available": True,
        }]
        with patch.object(ats_directory, "load_directory", return_value=seed):
            imported = self.client.post(
                "/api/discovery/directories/last-round/import",
                headers={"X-CSRF-Token": self.csrf},
            )
        self.assertEqual(imported.status_code, 200, imported.text)
        candidates = [
            self._global_candidate(f"https://jobs.ashbyhq.com/global-example-{index}")
            for index in range(3)
        ]
        imported_global = self.client.post(
            "/api/discovery/global-candidates/import",
            json={"candidates": candidates},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(imported_global.status_code, 200, imported_global.text)

        with patch.object(radar.board_discovery, "probe_public_board", return_value={
            "verified": True, "http_status": 200, "jobs_observed": 1,
            "verification_method": "public_board_endpoint_probe",
        }) as probe, patch.object(radar.board_scheduler, "sync_config"):
            result = radar.auto_add_verified_global_ats_candidates(limit=2)

        self.assertEqual(result, {"attempted": 2, "added": 2, "failed": 0})
        probed_urls = [call.args[0]["board_url"] for call in probe.call_args_list]
        self.assertTrue(probed_urls[0].startswith("https://jobs.ashbyhq.com/"))
        self.assertEqual(probed_urls[1], directory_url)

    def test_global_candidate_import_skips_boards_already_in_directory_registry(self):
        timestamp = radar.iso(radar.now())
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                """INSERT INTO employer_companies
                   (company_name,domain,website_url,careers_url,created_at,updated_at)
                   VALUES(?,?,?,?,?,?)""",
                ("Example", "ats-directory:greenhouse:example", "https://example.com",
                 "https://job-boards.greenhouse.io/example", timestamp, timestamp),
            )
            company_id = conn.execute(
                "SELECT id FROM employer_companies WHERE domain=?",
                ("ats-directory:greenhouse:example",),
            ).fetchone()[0]
            conn.execute(
                """INSERT INTO ats_board_registry
                   (company_id,provider,board_key,board_url,discovered_from,confidence,
                    collector_source,collector_available,review_status,directory_last_crawled,
                    last_seen_at,created_at,updated_at)
                   VALUES(?,?,?,?,?,'low',?,1,'discovered','2026-08-01',?,?,?)""",
                (company_id, "greenhouse", "example",
                 "https://job-boards.greenhouse.io/example",
                 "https://github.com/fyrosofttech/lastroundai-hiring-data",
                 "greenhouse", timestamp, timestamp, timestamp),
            )
            conn.commit()
        imported = self.client.post("/api/discovery/global-candidates/import", json={
            "candidates": [self._global_candidate("https://job-boards.greenhouse.io/example")],
        }, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(imported.status_code, 200, imported.text)
        self.assertEqual(imported.json()["already_registered"], 1)
        self.assertEqual(self.client.get("/api/discovery/global-candidates").json()["candidates"], [])

    def test_company_watch_manifest_import_endpoint_is_admin_only_and_review_only(self):
        with patch.object(radar, "COMPANY_WATCH_MANIFEST_SHA256", "0" * 64):
            changed_source = self.client.post(
                "/api/discovery/company-watch/import",
                json={"dry_run": True},
                headers={"X-CSRF-Token": self.csrf},
            )
        self.assertEqual(changed_source.status_code, 409)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM company_watch_manifest_rows").fetchone()[0], 0)

        dry_run = self.client.post(
            "/api/discovery/company-watch/import",
            json={"dry_run": True},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(dry_run.status_code, 200, dry_run.text)
        self.assertTrue(dry_run.json()["dry_run"])
        self.assertEqual(dry_run.json()["rows_total"], 100)
        self.assertEqual(
            dry_run.json()["manifest_sha256"],
            radar.COMPANY_WATCH_MANIFEST_SHA256,
        )
        self.assertEqual(dry_run.json()["classification_counts"], {
            "candidate_staged": 19, "manual_review": 81,
        })
        with closing(sqlite3.connect(self.db)) as conn, conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM company_watch_manifest_rows").fetchone()[0], 0)

        imported = self.client.post(
            "/api/discovery/company-watch/import",
            json={},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(imported.status_code, 200, imported.text)
        self.assertEqual(imported.json()["candidate_inserted"], 19)
        self.assertEqual(imported.json()["manual_review_rows"], 81)
        self.assertEqual(imported.json()["company_records_created"], 0)
        self.assertEqual(imported.json()["boards_linked"], 0)
        self.assertEqual(imported.json()["verified"], 0)
        self.assertEqual(imported.json()["activated"], 0)
        self.assertEqual(imported.json()["scheduled"], 0)
        self.assertEqual(imported.json()["network_requests"], 0)
        self.assertEqual(imported.json()["notifications_sent"], 0)

        status = self.client.get("/api/discovery/company-watch/manifest")
        self.assertEqual(status.status_code, 200, status.text)
        self.assertTrue(status.json()["imported"])
        self.assertEqual(status.json()["classification_counts"], {
            "candidate_staged": 19, "manual_review": 81,
        })
        self.assertEqual(len(status.json()["manual_review_rows"]), 81)
        self.assertIn("verification_source", status.json()["manual_review_rows"][0])
        self.assertIn("scan_enabled", status.json()["manual_review_rows"][0])
        candidates = self.client.get("/api/discovery/global-candidates?limit=50").json()["candidates"]
        self.assertEqual(len(candidates), 19)
        self.assertTrue(all(row["manifest_company_name"] for row in candidates))
        with closing(sqlite3.connect(self.db)) as conn, conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM company_watch_manifest_rows").fetchone()[0], 100)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ats_global_discovery_candidates").fetchone()[0], 19)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM employer_companies").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ats_board_registry").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ats_board_poll_schedule").fetchone()[0], 0)

        repeated = self.client.post(
            "/api/discovery/company-watch/import",
            json={},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(repeated.status_code, 200, repeated.text)
        self.assertEqual(repeated.json()["candidate_inserted"], 0)
        self.assertEqual(repeated.json()["candidate_updated"], 19)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM company_watch_manifest_rows").fetchone()[0], 100)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ats_global_discovery_candidates").fetchone()[0], 19)

        member = TestClient(radar.app, base_url="https://testserver")
        try:
            member.post("/api/auth/login", json={
                "email": "global-member@example.com",
                "password": "another sufficiently strong password",
            })
            denied = member.post("/api/discovery/company-watch/import", json={})
            self.assertEqual(denied.status_code, 403)
        finally:
            member.close()

    def _global_candidate(self, url, source_reference="CC-MAIN-2026-43", captured_at="20261014123456", method="commoncrawl_cdx"):
        return {
            "board_url": url,
            "discovery_method": method,
            "source_reference": source_reference,
            "source_captured_at": captured_at,
        }

    def _create_employer(self, name="NVIDIA", domain="nvidia.com"):
        timestamp = radar.iso(radar.now())
        with closing(sqlite3.connect(self.db)) as conn, conn:
            cursor = conn.execute(
                """INSERT INTO employer_companies(
                       company_name,domain,website_url,careers_url,country,discovery_status,
                       pages_checked,last_discovered_at,error_count,created_at,updated_at
                   ) VALUES(?,?,?,?,'India','scanned',1,?,0,?,?)""",
                (name, domain, f"https://{domain}", f"https://{domain}/careers", timestamp, timestamp, timestamp),
            )
            conn.commit()
            return int(cursor.lastrowid)

    def test_global_candidate_import_stages_workday_keka_darwinbox_without_employer_rows(self):
        response = self.client.post("/api/discovery/global-candidates/import", json={
            "candidates": [
                self._global_candidate("https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite/job/US-CA"),
                self._global_candidate("https://universaled.keka.com/careers/ebenezerschool/jobdetails/101"),
                self._global_candidate("https://arvind.darwinbox.in/ms/candidatev2/main/careers/jobDetails/a6a67448"),
            ],
        }, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["inserted"], 3)
        self.assertEqual(response.json()["company_records_created"], 0)
        self.assertEqual(response.json()["boards_linked"], 0)
        self.assertEqual(response.json()["verified"], 0)
        self.assertEqual(response.json()["activated"], 0)
        rows = self.client.get("/api/discovery/global-candidates?limit=20").json()["candidates"]
        self.assertEqual({row["provider"] for row in rows}, {"workday", "keka", "darwinbox"})
        by_provider = {row["provider"]: row for row in rows}
        self.assertEqual(by_provider["workday"]["board_url"], "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite")
        self.assertEqual(by_provider["keka"]["board_url"], "https://universaled.keka.com/careers/ebenezerschool")
        self.assertEqual(by_provider["darwinbox"]["board_url"], "https://arvind.darwinbox.in/ms/candidatev2/main/careers")
        self.assertEqual(by_provider["workday"]["source_captured_at"], "2026-10-14T12:34:56+00:00")
        self.assertTrue(all(row["review_status"] == "discovered" for row in rows))
        self.assertTrue(all(row["confidence"] == "low" for row in rows))
        with closing(sqlite3.connect(self.db)) as conn, conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM employer_companies").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ats_board_registry").fetchone()[0], 0)

    def test_global_candidate_import_deduplicates_and_preserves_rejected_and_linked_states(self):
        candidates = [
            self._global_candidate("https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite", source_reference="CC-MAIN-2026-43"),
            self._global_candidate("https://arvind.darwinbox.in/ms/candidatev2/main/careers", source_reference="crawl-1"),
        ]
        first = self.client.post("/api/discovery/global-candidates/import", json={"candidates": candidates}, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(first.status_code, 200, first.text)
        rows = self.client.get("/api/discovery/global-candidates").json()["candidates"]
        ids = {row["provider"]: row["id"] for row in rows}
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE ats_global_discovery_candidates SET review_status='rejected' WHERE id=?", (ids["workday"],))
            conn.commit()
        updated = self.client.post("/api/discovery/global-candidates/import", json={
            "candidates": [
                self._global_candidate("https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite", source_reference="CC-MAIN-2026-44", captured_at="20261021123456"),
                self._global_candidate("https://arvind.darwinbox.in/ms/candidatev2/main/careers", source_reference="crawl-2"),
            ],
        }, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["inserted"], 0)
        self.assertEqual(updated.json()["updated"], 1)
        self.assertEqual(updated.json()["preserved_terminal"], 1)
        self.assertEqual(len(self.client.get("/api/discovery/global-candidates").json()["candidates"]), 2)
        by_provider = {row["provider"]: row for row in self.client.get("/api/discovery/global-candidates").json()["candidates"]}
        self.assertEqual(by_provider["workday"]["review_status"], "rejected")
        self.assertEqual(by_provider["workday"]["source_reference"], "CC-MAIN-2026-44")
        older = self.client.post("/api/discovery/global-candidates/import", json={
            "candidates": [self._global_candidate(
                "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite",
                source_reference="older-capture", captured_at="20260901123456",
            )],
        }, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(older.status_code, 200, older.text)
        latest = next(row for row in self.client.get("/api/discovery/global-candidates").json()["candidates"] if row["provider"] == "workday")
        self.assertEqual(latest["source_reference"], "CC-MAIN-2026-44")
        self.assertEqual(latest["source_captured_at"], "2026-10-21T12:34:56+00:00")

    def test_global_candidate_identity_includes_host_for_darwinbox_company_id(self):
        response = self.client.post("/api/discovery/global-candidates/import", json={
            "candidates": [
                self._global_candidate("https://arvind.darwinbox.in/ms/candidatev2/main/careers"),
                self._global_candidate("https://anotherco.darwinbox.in/ms/candidatev2/main/careers"),
            ],
        }, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["inserted"], 2)
        candidates = self.client.get("/api/discovery/global-candidates?provider=darwinbox").json()["candidates"]
        self.assertEqual({row["board_key"] for row in candidates}, {"main"})
        self.assertEqual({row["candidate_host"] for row in candidates}, {"arvind.darwinbox.in", "anotherco.darwinbox.in"})

    def test_global_candidate_link_creates_only_discovered_board_and_never_activates(self):
        company_id = self._create_employer()
        imported = self.client.post("/api/discovery/global-candidates/import", json={
            "candidates": [self._global_candidate("https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite")],
        }, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(imported.status_code, 200, imported.text)
        candidate = self.client.get("/api/discovery/global-candidates").json()["candidates"][0]
        linked = self.client.post(
            f"/api/discovery/global-candidates/{candidate['id']}/link",
            json={"company_id": company_id}, headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(linked.status_code, 200, linked.text)
        self.assertEqual(linked.json()["review_status"], "linked")
        self.assertEqual(linked.json()["board_review_status"], "discovered")
        self.assertFalse(linked.json()["verified"])
        self.assertFalse(linked.json()["activated"])
        boards = self.client.get("/api/discovery/boards?limit=10").json()["boards"]
        self.assertEqual(len(boards), 1)
        self.assertEqual(boards[0]["company_id"], company_id)
        self.assertEqual(boards[0]["provider"], "workday")
        self.assertEqual(boards[0]["review_status"], "discovered")
        self.assertEqual(boards[0]["confidence"], "low")
        self.assertEqual(boards[0]["discovered_from"], candidate["board_url"])
        self.assertFalse(radar.get_config()["source_enabled"]["workday"])
        candidate_again = self.client.post(
            f"/api/discovery/global-candidates/{candidate['id']}/link",
            json={"company_id": company_id}, headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(candidate_again.status_code, 200)
        self.assertEqual(candidate_again.json()["board_registry_id"], linked.json()["board_registry_id"])
        repeated_import = self.client.post("/api/discovery/global-candidates/import", json={
            "candidates": [self._global_candidate("https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite", source_reference="CC-MAIN-2026-44")],
        }, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(repeated_import.status_code, 200, repeated_import.text)
        self.assertEqual(repeated_import.json()["preserved_terminal"], 1)
        candidate_status = self.client.get("/api/discovery/global-candidates").json()["candidates"][0]
        self.assertEqual(candidate_status["review_status"], "linked")
        self.assertEqual(self.client.post(
            f"/api/discovery/global-candidates/{candidate['id']}/review",
            json={"status": "rejected"}, headers={"X-CSRF-Token": self.csrf},
        ).status_code, 409)

    def test_global_candidate_link_reuses_existing_exact_board_and_reports_verified_status(self):
        company_id = self._create_employer()
        board_url = "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"
        timestamp = radar.iso(radar.now())
        with closing(sqlite3.connect(self.db)) as conn, conn:
            cursor = conn.execute(
                """INSERT INTO ats_board_registry(
                       company_id,provider,board_key,board_url,discovered_from,confidence,
                       collector_source,collector_available,review_status,last_verified_at,last_seen_at,created_at,updated_at
                   ) VALUES(?,?,?,?,?,'medium','workday',1,'verified',?,?,?,?)""",
                (company_id, "workday", "nvidia:NVIDIAExternalCareerSite", board_url, "manual-scan", timestamp, timestamp, timestamp, timestamp),
            )
            existing_id = int(cursor.lastrowid)
            conn.commit()
        imported = self.client.post("/api/discovery/global-candidates/import", json={
            "candidates": [self._global_candidate(board_url)],
        }, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(imported.status_code, 200)
        candidate = self.client.get("/api/discovery/global-candidates").json()["candidates"][0]
        linked = self.client.post(
            f"/api/discovery/global-candidates/{candidate['id']}/link",
            json={"company_id": company_id}, headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(linked.status_code, 200, linked.text)
        self.assertEqual(linked.json()["board_registry_id"], existing_id)
        self.assertEqual(linked.json()["board_review_status"], "verified")
        self.assertTrue(linked.json()["verified"])
        self.assertFalse(linked.json()["activated"])
        with closing(sqlite3.connect(self.db)) as conn, conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ats_board_registry").fetchone()[0], 1)

    def test_global_candidate_reject_is_terminal_and_link_conflicts_do_not_reassign_board(self):
        first_company = self._create_employer("NVIDIA", "nvidia.com")
        second_company = self._create_employer("Other Employer", "other.example")
        timestamp = radar.iso(radar.now())
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                """INSERT INTO ats_board_registry(
                       company_id,provider,board_key,board_url,discovered_from,confidence,
                       collector_source,collector_available,review_status,last_seen_at,created_at,updated_at
                   ) VALUES(?,?,?,?,?,'low','workday',1,'discovered',?,?,?)""",
                (first_company, "workday", "nvidia:NVIDIAExternalCareerSite", "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite", "seed", timestamp, timestamp, timestamp),
            )
            conn.commit()
        imported = self.client.post("/api/discovery/global-candidates/import", json={
            "candidates": [self._global_candidate("https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite")],
        }, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(imported.status_code, 200)
        candidate = self.client.get("/api/discovery/global-candidates").json()["candidates"][0]
        conflict = self.client.post(
            f"/api/discovery/global-candidates/{candidate['id']}/link",
            json={"company_id": second_company}, headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(conflict.status_code, 409)
        link = self.client.post(
            f"/api/discovery/global-candidates/{candidate['id']}/link",
            json={"company_id": first_company}, headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(link.status_code, 200, link.text)
        # Rejection before a link is also terminal and survives another import.
        rejected_import = self.client.post("/api/discovery/global-candidates/import", json={
            "candidates": [self._global_candidate("https://arvind.darwinbox.in/ms/candidatev2/main/careers")],
        }, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(rejected_import.status_code, 200)
        darwin = next(row for row in self.client.get("/api/discovery/global-candidates").json()["candidates"] if row["provider"] == "darwinbox")
        reject = self.client.post(
            f"/api/discovery/global-candidates/{darwin['id']}/review",
            json={"status": "rejected"}, headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(reject.status_code, 200, reject.text)
        repeat = self.client.post("/api/discovery/global-candidates/import", json={
            "candidates": [self._global_candidate("https://arvind.darwinbox.in/ms/candidatev2/main/careers", source_reference="crawl-again")],
        }, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(repeat.status_code, 200)
        status = next(row for row in self.client.get("/api/discovery/global-candidates").json()["candidates"] if row["provider"] == "darwinbox")
        self.assertEqual(status["review_status"], "rejected")

    def test_global_candidate_endpoints_are_admin_only_and_validate_batches(self):
        member = TestClient(radar.app, base_url="https://testserver")
        try:
            login = member.post("/api/auth/login", json={
                "email": "global-member@example.com", "password": "another sufficiently strong password",
            })
            self.assertEqual(login.status_code, 200)
            self.assertEqual(member.get("/api/discovery/global-candidates").status_code, 403)
            self.assertEqual(member.post("/api/discovery/global-candidates/import", json={"candidates": [self._global_candidate("https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite")]}).status_code, 403)
        finally:
            member.close()
        too_many = self.client.post("/api/discovery/global-candidates/import", json={"candidates": [{} for _ in range(201)]}, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(too_many.status_code, 422)
        admin_import = self.client.post("/api/discovery/global-candidates/import", json={
            "candidates": [self._global_candidate("https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite")],
        }, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(admin_import.status_code, 200)
        candidate_id = self.client.get("/api/discovery/global-candidates").json()["candidates"][0]["id"]
        member = TestClient(radar.app, base_url="https://testserver")
        try:
            member.post("/api/auth/login", json={
                "email": "global-member@example.com", "password": "another sufficiently strong password",
            })
            self.assertEqual(member.post(f"/api/discovery/global-candidates/{candidate_id}/link", json={"company_id": 1}).status_code, 403)
            self.assertEqual(member.post(f"/api/discovery/global-candidates/{candidate_id}/review", json={"status": "rejected"}).status_code, 403)
        finally:
            member.close()
        before_invalid = self.client.get("/api/discovery/global-candidates?provider=workday").json()["candidates"]
        bad = self.client.post("/api/discovery/global-candidates/import", json={
            "candidates": [
                self._global_candidate("http://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"),
                self._global_candidate("https://example.com/careers"),
                self._global_candidate("https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite", method="unknown"),
            ],
        }, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(bad.status_code, 200, bad.text)
        self.assertEqual(bad.json()["inserted"], 0)
        self.assertEqual(bad.json()["skipped"], 3)
        self.assertEqual(bad.json()["company_records_created"], 0)
        non_string_reference = self.client.post("/api/discovery/global-candidates/import", json={
            "candidates": [{
                "board_url": "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite",
                "discovery_method": "manual", "source_reference": {"bad": "type"},
            }],
        }, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(non_string_reference.status_code, 200)
        self.assertEqual(non_string_reference.json()["skipped"], 1)
        after_invalid = self.client.get("/api/discovery/global-candidates?provider=workday").json()["candidates"]
        self.assertEqual(after_invalid, before_invalid)

    def test_company_agnostic_discovery_routes_are_admin_only_and_manual(self):
        status = self.client.get("/api/discovery/global-candidates/discovery-status")
        self.assertEqual(status.status_code, 200, status.text)
        self.assertIn("commoncrawl", status.json())
        self.assertIn("host_budgets", status.json())
        self.assertIn("recent_runs", status.json())

        member = TestClient(radar.app, base_url="https://testserver")
        try:
            login = member.post("/api/auth/login", json={
                "email": "global-member@example.com",
                "password": "another sufficiently strong password",
            })
            self.assertEqual(login.status_code, 200)
            self.assertEqual(
                member.get("/api/discovery/global-candidates/discovery-status").status_code, 403,
            )
            self.assertEqual(
                member.post("/api/discovery/global-candidates/discover/commoncrawl").status_code, 403,
            )
            self.assertEqual(
                member.post(
                    "/api/discovery/global-candidates/discover/sitemaps",
                    json={"website_url": "https://example.com"},
                ).status_code, 403,
            )
        finally:
            member.close()

        missing_url = self.client.post(
            "/api/discovery/global-candidates/discover/sitemaps",
            json={}, headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(missing_url.status_code, 422)

        with patch.object(
            radar.global_ats_discovery, "run_commoncrawl_once",
            return_value={"outcome": "catalogue_refreshed"},
        ) as commoncrawl:
            response = self.client.post(
                "/api/discovery/global-candidates/discover/commoncrawl",
                headers={"X-CSRF-Token": self.csrf},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["outcome"], "catalogue_refreshed")
        self.assertIs(commoncrawl.call_args.kwargs["importer"], radar.import_global_ats_candidates)

        with patch.object(
            radar.global_ats_discovery, "discover_public_sitemaps",
            return_value={"outcome": "no_candidates", "host": "example.com"},
        ) as sitemap:
            response = self.client.post(
                "/api/discovery/global-candidates/discover/sitemaps",
                json={"website_url": "https://example.com", "careers_url": None},
                headers={"X-CSRF-Token": self.csrf},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["outcome"], "no_candidates")
        self.assertEqual(sitemap.call_args.args[1], "https://example.com")
        self.assertIs(sitemap.call_args.kwargs["importer"], radar.import_global_ats_candidates)

    def test_workday_inventory_status_is_admin_only_and_reports_configured_board(self):
        member = TestClient(radar.app, base_url="https://testserver")
        try:
            login = member.post("/api/auth/login", json={
                "email": "global-member@example.com", "password": "another sufficiently strong password",
            })
            self.assertEqual(login.status_code, 200)
            self.assertEqual(member.get("/api/workday/inventory-status").status_code, 403)
        finally:
            member.close()
        config = {
            "poll_seconds": {"workday": 120},
            "workday_boards": [{
                "url": "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite",
                "company": "NVIDIA",
            }],
        }
        with patch.object(radar, "get_config", return_value=config):
            response = self.client.get("/api/workday/inventory-status")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["boards_configured"], 1)
        self.assertEqual(body["boards"][0]["status"], "not_started")
        self.assertEqual(body["boards"][0]["freshness_poll_seconds"], 120)
        self.assertIsNone(body["boards"][0]["truncated_reason"])
        self.assertIn("2,000-result cap", body["coverage_note"])

    def test_directory_import_is_admin_only_and_hirebase_status_never_exposes_key(self):
        member = TestClient(radar.app, base_url="https://testserver")
        try:
            login = member.post("/api/auth/login", json={
                "email": "global-member@example.com", "password": "another sufficiently strong password",
            })
            self.assertEqual(login.status_code, 200)
            self.assertEqual(member.post("/api/discovery/directories/last-round/import").status_code, 403)
            self.assertEqual(member.get("/api/hirebase/status").status_code, 403)
        finally:
            member.close()
        status = self.client.get("/api/hirebase/status")
        self.assertEqual(status.status_code, 200, status.text)
        body = status.json()
        self.assertIn("api_key_configured", body)
        self.assertNotIn("api_key", body)
        self.assertFalse(body["source_enabled"])
        self.assertEqual(body["budget"]["monthly_hard_cap"], 500)

    @patch.object(radar.hirebase, "estimate", return_value=2)
    def test_admin_hirebase_estimate_is_zero_job_credit_and_small_bounded(self, estimate):
        response = self.client.post(
            "/api/hirebase/estimate",
            json={"provider": "workday", "limit": 4},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["estimated_job_credits"], 2)
        self.assertEqual(response.json()["estimate_costs_job_credits"], 0)
        estimate.assert_called_once()
        self.assertEqual(estimate.call_args.args[0]["job_board"], ["workday"])
        self.assertEqual(estimate.call_args.args[0]["limit"], 4)
        invalid = self.client.post(
            "/api/hirebase/estimate", json={"provider": "workday", "limit": 5},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(invalid.status_code, 422)


if __name__ == "__main__":
    unittest.main()
