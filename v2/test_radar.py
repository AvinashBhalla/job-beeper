import unittest
import json
import time
from contextlib import closing

from unittest.mock import MagicMock, Mock, patch

import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

import v2.radar as radar
from v2 import auth, user_preferences
from v2.dedupe import auto_link_allowed, canonical_match_score, canonicalize_url, normalize_company, normalize_location
from v2.radar import (
    _merge_config,
    alertability_details,
    current_day_start_utc,
    extract_experience,
    match_details,
    normalize_job,
    upsert_jobs,
)
from v2.telegram import _format_timestamp, format_notification, send_message


BASE_CONFIG = {
    "target_roles": ["software engineer", "ai engineer", "automation engineer"],
    "skills": ["python", "react", "ai"],
    "locations": ["Bengaluru, Karnataka, India", "Remote, India"],
    "title_exclude": ["senior", "lead", "staff", "principal", "manager"],
    "excluded_role_terms": [],
    "candidate_experience_years": 2,
    "min_experience_years": None,
    "max_experience_years": 3,
    "match_threshold": 55,
    "remote_only": False,
    "require_explicit_experience_for_alerts": True,
    "notifications_enabled": True,
}

COMPLETE_ALERT_DESCRIPTION = (
    "Design and build reliable Python backend services for our customer platform. "
    "Collaborate with product and engineering partners, review code, improve "
    "automated testing, monitor production systems, and document technical decisions. "
    "Strong Python skills are required."
)


class UserEvaluationInitializationSchedulingTests(unittest.TestCase):
    def setUp(self):
        self.user_id = 987654321
        with radar._USER_EVALUATION_INIT_LOCK:
            radar._USER_EVALUATION_INIT_PENDING.discard(
                radar._user_evaluation_init_key(self.user_id)
            )

    def tearDown(self):
        with radar._USER_EVALUATION_INIT_LOCK:
            radar._USER_EVALUATION_INIT_PENDING.discard(
                radar._user_evaluation_init_key(self.user_id)
            )

    def test_initial_match_pass_is_queued_once_after_the_response(self):
        tasks = radar.BackgroundTasks()
        preferences = {"onboarding_complete": True}
        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.execute.return_value.fetchone.return_value = (1,)
        initialized = Event()
        with patch.object(
            radar.user_preferences, "preferences_complete", return_value=True
        ), patch.object(
            radar, "_with_user_role_title_context", side_effect=lambda _uid, value, *_: value
        ), patch.object(
            radar.user_preferences, "preferences_fingerprint", return_value="test-v1"
        ), patch.object(
            radar, "ensure_user_job_evaluations_initialized",
            side_effect=lambda *_args: initialized.set()
        ) as initialize, patch.object(
            radar, "connect_sqlite", return_value=connection
        ):
            radar.schedule_user_job_evaluation_initialization(
                tasks, self.user_id, preferences
            )
            radar.schedule_user_job_evaluation_initialization(
                tasks, self.user_id, preferences
            )

            self.assertEqual(len(tasks.tasks), 1)
            task = tasks.tasks[0]
            task.func(*task.args, **task.kwargs)
            self.assertTrue(initialized.wait(1))
            deadline = time.monotonic() + 1
            while radar._user_evaluation_init_key(self.user_id) in radar._USER_EVALUATION_INIT_PENDING:
                if time.monotonic() >= deadline:
                    self.fail("evaluation initialization did not clear its pending guard")
                time.sleep(0.005)

        initialize.assert_called_once_with(self.user_id, preferences, radar.DB_PATH)
        self.assertNotIn(
            radar._user_evaluation_init_key(self.user_id),
            radar._USER_EVALUATION_INIT_PENDING,
        )

    def test_incomplete_preferences_do_not_queue_a_match_pass(self):
        tasks = radar.BackgroundTasks()
        with patch.object(
            radar.user_preferences, "preferences_complete", return_value=False
        ), patch.object(radar, "ensure_user_job_evaluations_initialized") as initialize:
            radar.schedule_user_job_evaluation_initialization(
                tasks, self.user_id, {"onboarding_complete": False}
            )

        self.assertEqual(tasks.tasks, [])
        initialize.assert_not_called()

    def test_full_refresh_commits_work_in_newest_first_batches(self):
        original_db = radar.DB_PATH
        with TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            radar.DB_PATH = Path(tmp) / "jobs.db"
            try:
                with sqlite3.connect(radar.DB_PATH) as conn:
                    conn.executescript(
                        "CREATE TABLE jobs (id INTEGER PRIMARY KEY, "
                        "source_owner_user_id INTEGER, discovered_at TEXT, first_seen_at TEXT);"
                        "CREATE TABLE user_job_evaluations (user_id INTEGER, job_id INTEGER, "
                        "preference_fingerprint TEXT);"
                    )
                    conn.executemany(
                        "INSERT INTO jobs (id, discovered_at, first_seen_at) VALUES (?, ?, ?)",
                        [(job_id, f"2026-12-{job_id % 28 + 1:02d}", "2026-01-01")
                         for job_id in range(1, 451)],
                    )
                writer_connections = []
                with patch.object(
                    radar, "_with_user_role_title_context", side_effect=lambda _uid, prefs, *_: prefs
                ), patch.object(
                    radar.user_preferences, "preferences_complete", return_value=True
                ), patch.object(
                    radar.user_preferences, "preferences_fingerprint", return_value="test-v1"
                ), patch.object(
                    radar, "_persist_user_job_evaluation",
                    side_effect=lambda conn, _uid, job_id, _prefs:
                        writer_connections.append((conn, job_id)),
                ):
                    refreshed = radar.refresh_user_job_evaluations(
                        self.user_id, {"onboarding_complete": True}
                    )
            finally:
                radar.DB_PATH = original_db

        self.assertEqual(refreshed, 450)
        expected_batches = (450 + radar.DB_WRITE_BATCH_SIZE - 1) // radar.DB_WRITE_BATCH_SIZE
        self.assertEqual(len({id(conn) for conn, _job_id in writer_connections}), expected_batches)
        self.assertEqual(writer_connections[0][1], 447)


def make_job(title, description="", location="Bengaluru, India"):
    return {
        "title": title,
        "description": description,
        "location": location,
    }


def software_development_config(config):
    categories = ["Software Development", "Other"]
    signals = [
        {"kind": "title", "value": "software development engineer", "category": "Software Development"},
        {"kind": "title", "value": "javascript developer", "category": "Software Development"},
        {"kind": "skill", "value": "JavaScript", "category": "Software Development"},
    ]
    return {
        **config,
        "target_roles": ["Software Development"],
        "_role_categories": categories,
        "_role_title_mappings": [],
        "_role_category_signals": signals,
        "_role_category_overrides": [],
        "_role_category_patterns": radar._feed_role_category_context(
            categories, [], signals, []
        ),
    }


class LegacyNotificationGateTests(unittest.TestCase):
    def test_global_telegram_requires_credentials_and_enabled_switch(self):
        self.assertFalse(
            radar._legacy_notifications_enabled({"notifications_enabled": False}, True)
        )
        self.assertFalse(
            radar._legacy_notifications_enabled({"notifications_enabled": True}, False)
        )
        self.assertTrue(
            radar._legacy_notifications_enabled({"notifications_enabled": True}, True)
        )
        # Preserve legacy configuration compatibility when the field is absent.
        self.assertTrue(radar._legacy_notifications_enabled({}, True))


class FeedRoleCategoryTests(unittest.TestCase):
    def test_filtered_role_context_preserves_selected_category_classification(self):
        categories = [*radar._JOB_ROLE_CATEGORIES, "Finance & Accounting"]
        signals = [
            {"kind": "skill", "value": "Financial Reporting", "category": "Business & Finance"},
            {"kind": "keyword", "value": "accounts payable", "category": "Finance & Accounting"},
            {"kind": "skill", "value": "Kubernetes", "category": "DevOps & SRE"},
        ]
        full_context = radar._feed_role_category_context(categories, [], signals, [])
        filtered_context, selected_labels = radar._feed_role_category_context_for_filter(
            full_context, ["Business & Finance"],
        )
        cases = [
            ("Senior Financial Analyst", "Financial reporting and accounts payable."),
            ("Platform Engineer", "Kubernetes, deployment pipelines, and cloud operations."),
            ("Business Analyst", "Financial reporting, forecasting, and planning."),
        ]

        for title, description in cases:
            with self.subTest(title=title):
                expected = radar._feed_role_categories_for_context(
                    title, description, {}, full_context, ["Business & Finance"],
                )
                actual = radar._feed_role_categories_for_context(
                    title, description, {}, filtered_context, selected_labels,
                )
                self.assertEqual(actual, expected)

    def test_admin_added_category_classifies_titles_before_generic_engineering(self):
        categories = [*radar._JOB_ROLE_CATEGORIES, "Climate Tech"]
        self.assertEqual(
            radar._feed_role_category("Climate Tech Engineer", categories),
            "Climate Tech",
        )

    def test_disabled_or_unknown_category_is_not_accepted_by_feed_filter(self):
        with self.assertRaisesRegex(Exception, "not a supported job category"):
            radar._validated_feed_role_category("Climate Tech", radar._JOB_ROLE_CATEGORIES)
        self.assertEqual(
            radar._validated_feed_role_category("frontend", radar._JOB_ROLE_CATEGORIES),
            "Frontend",
        )


class MatcherTests(unittest.TestCase):
    def test_shared_jd_requirements_apply_to_different_providers(self):
        for source in ("greenhouse", "lever", "ashby", "workable", "smartrecruiters", "future_board"):
            with self.subTest(source=source):
                job = normalize_job(
                    source, "example", "Example", "Software Engineer", "Bangalore",
                    "https://example.com/job", None, "unknown",
                    "<p>Key skills: Python, SQL</p><ul><li>8+ years of experience in software, "
                    "with at least 2 years of people management experience.</li></ul>",
                    description_format="html",
                )
                self.assertEqual(job["description_format"], "markdown")
                self.assertIn("\n- 8+ years", job["description"])
                result = match_details(job, BASE_CONFIG)
                self.assertEqual((result["experience_min_years"], result["experience_max_years"]), (8, None))
                self.assertFalse(result["match"])
                radar._serialize_job_description(job)
                self.assertEqual(job["source_details"]["key_skills"], ["Python", "SQL"])

    def test_open_ended_requirement_checks_configured_maximum_without_candidate_experience(self):
        config = {**BASE_CONFIG, "candidate_experience_years": None}
        job = make_job("Software Engineer", "Must have 7+ years of professional experience.")
        result = match_details(job, config)
        self.assertFalse(result["match"])
        self.assertEqual(result["experience_min_years"], 7)

    def test_provider_metadata_is_a_fallback_after_jd_evidence(self):
        job = {
            "source": "future_board",
            "source_details_json": '{"experience_min_years":3,"experience_max_years":9}',
        }
        fallback = radar._experience_provenance_details(job)
        self.assertEqual((fallback["min_years"], fallback["max_years"], fallback["provenance"]),
                         (3, 9, "employer_stated"))
        jd = radar._experience_provenance_details({**job, "description": "Experience: 2-4 years"})
        self.assertEqual((jd["min_years"], jd["max_years"], jd["provenance"]), (2, 4, "description"))

    def test_existing_member_evaluation_refreshes_when_job_evidence_changes(self):
        with (
            TemporaryDirectory(ignore_cleanup_errors=True) as tmp,
            patch.object(radar, "DB_PATH", Path(tmp) / "jobs.db"),
            patch.object(radar, "get_config", return_value=BASE_CONFIG),
        ):
            radar.init_db()
            member = auth.create_user(radar.DB_PATH, "refresh@example.com", "test-password-123")
            prefs = {**user_preferences.PREFERENCE_DEFAULTS, **BASE_CONFIG, "work_modes": ["Hybrid"]}
            job = normalize_job("lever", "example", "Example", "Software Engineer", "Bangalore",
                                "https://example.com/job", None, "unknown")
            upsert_jobs([job], BASE_CONFIG)
            with radar.connect_sqlite(radar.DB_PATH) as conn:
                job_id = conn.execute("SELECT id FROM jobs").fetchone()[0]
            radar.refresh_user_job_evaluations(member["id"], prefs, [job_id])
            with radar.connect_sqlite(radar.DB_PATH) as conn:
                self.assertEqual(conn.execute("SELECT match FROM user_job_evaluations").fetchone()[0], 1)
                conn.execute("UPDATE jobs SET description='Requires 7+ years of professional experience.' WHERE id=?",
                             (job_id,))
            self.assertEqual(radar.refresh_user_job_evaluations(member["id"], prefs, [job_id]), 1)
            with radar.connect_sqlite(radar.DB_PATH) as conn:
                evaluated = conn.execute("SELECT match,experience_min_years FROM user_job_evaluations").fetchone()
            self.assertEqual(tuple(evaluated), (0, 7))


    def setUp(self):
        self._runtime_config_dir = TemporaryDirectory()
        self._runtime_config_patch = patch.object(
            radar,
            "RUNTIME_CONFIG_PATH",
            Path(self._runtime_config_dir.name) / "runtime-config.json",
        )
        self._runtime_config_patch.start()
        # These module-level values model a process-wide LinkedIn 429 cooldown.
        # Reset them between tests so a rate-limit test cannot make unrelated
        # collector tests order-dependent or flaky.
        self._linkedin_rate_state = (
            radar.linkedin_last_http_request_monotonic,
            radar.linkedin_rate_limited_until_monotonic,
            radar.linkedin_last_rate_limit_monotonic,
            radar.linkedin_rate_limit_streak,
            radar.linkedin_rate_limit_generation,
        )
        radar.linkedin_last_http_request_monotonic = 0.0
        radar.linkedin_rate_limited_until_monotonic = 0.0
        radar.linkedin_last_rate_limit_monotonic = 0.0
        radar.linkedin_rate_limit_streak = 0
        radar.linkedin_rate_limit_generation = 0

    def tearDown(self):
        self._runtime_config_patch.stop()
        self._runtime_config_dir.cleanup()
        (
            radar.linkedin_last_http_request_monotonic,
            radar.linkedin_rate_limited_until_monotonic,
            radar.linkedin_last_rate_limit_monotonic,
            radar.linkedin_rate_limit_streak,
            radar.linkedin_rate_limit_generation,
        ) = self._linkedin_rate_state

    def _create_direct_api_admin(self):
        admin = auth.create_first_admin(
            radar.DB_PATH, "api-admin@example.com", "direct-api-admin-password"
        )
        user_preferences.migrate_first_admin_preferences(radar.DB_PATH, BASE_CONFIG)
        return admin

    def test_explicit_work_location_overrides_broad_feed_location(self):
        job = make_job(
            "Software Engineer",
            "Work Location: Pune INTERVIEW VENUE: Pune, Maharashtra. "
            "Build Python services. 2 years experience.",
            "Pune, Chennai, Bengaluru, India",
        )
        details = match_details(job, BASE_CONFIG)
        self.assertFalse(details["match"])
        self.assertEqual(
            details["reasons"],
            ["location outside configured targets"],
        )

    def test_explicit_work_location_can_correct_stale_feed_location(self):
        job = make_job(
            "Software Engineer",
            "Work Location: Bengaluru, Karnataka, India. "
            "Build Python services. 2 years experience.",
            "Pune, Chennai, India",
        )
        details = match_details(job, BASE_CONFIG)
        self.assertTrue(details["match"])

    def test_explicit_location_in_title_fills_missing_feed_location(self):
        title = "Senior Customer Engineer, Strategic Pursuits, ANZ (Based in Melbourne)"
        observation = normalize_job(
            "greenhouse", "cloudflare-1", "Cloudflare", title, "",
            "https://example.com/jobs/1", None, "unknown",
        )
        self.assertEqual(observation["location"], "Melbourne, Victoria, Australia")
        response_job = {
            **observation,
            "source_details": {},
        }
        radar._serialize_job_description(response_job)
        self.assertEqual(response_job["location"], "Melbourne, Victoria, Australia")
        self.assertEqual(
            radar.job_location_for_matching(response_job),
            "Melbourne, Victoria, Australia",
        )

    def test_work_location_parser_does_not_use_interview_venue(self):
        self.assertEqual(
            radar.extract_explicit_work_location(
                "Work Location: Pune INTERVIEW VENUE: Koramangala, Bengaluru"
            ),
            "Pune",
        )

    def test_remote_india_location_does_not_match_remote_jobs_in_other_countries(self):
        self.assertTrue(radar.location_allowed("Remote - India", BASE_CONFIG))
        self.assertTrue(radar.location_allowed("Remote, Bengaluru, Karnataka, India", BASE_CONFIG))
        self.assertFalse(radar.location_allowed("Remote - USA", BASE_CONFIG))
        self.assertFalse(radar.location_allowed("Remote - Cyprus", BASE_CONFIG))

    def test_remote_worldwide_does_not_expand_hybrid_or_onsite_location_scope(self):
        config = {
            **BASE_CONFIG,
            "locations": ["India"],
            "work_modes": ["Remote", "Hybrid", "On-site"],
            "remote_worldwide": True,
            "match_threshold": 0,
        }
        remote_job = {
            **make_job("Software Engineer", "Build Python services.", "Remote - USA"),
            "source_details": {"workplace_type": "remote"},
        }
        onsite_job = {
            **make_job("Software Engineer", "Build Python services.", "Austin, TX, USA"),
            "source_details": {"workplace_type": "onsite"},
        }
        onsite_in_scope = {
            **make_job("Software Engineer", "Build Python services.", "Bengaluru, Karnataka, India"),
            "source_details": {"workplace_type": "onsite"},
        }
        self.assertTrue(match_details(remote_job, config)["match"])
        self.assertFalse(match_details(onsite_job, config)["match"])
        self.assertTrue(match_details(onsite_in_scope, config)["match"])
        self.assertIn("location not configured (neutral)", match_details(remote_job, config)["reasons"])

    def test_each_work_mode_uses_its_own_location_scope_and_unknown_mode_cannot_use_remote_wildcard(self):
        config = {
            **BASE_CONFIG,
            "target_roles": ["Software Engineer"],
            "locations": ["India", "Austin, TX, USA"],
            "work_modes": ["Remote", "Hybrid", "On-site"],
            "work_mode_locations": {
                "Remote": ["Anywhere in the World"],
                "Hybrid": ["India"],
                "On-site": ["Austin, TX, USA"],
            },
            "remote_only": False,
            "remote_worldwide": True,
            "match_threshold": 0,
        }
        self.assertTrue(radar.location_allowed("Remote - USA", config, job_mode="remote"))
        self.assertTrue(radar.location_allowed("Bengaluru, India", config, job_mode="hybrid"))
        self.assertFalse(radar.location_allowed("Austin, TX, USA", config, job_mode="hybrid"))
        self.assertTrue(radar.location_allowed("Austin, TX, USA", config, job_mode="onsite"))
        self.assertFalse(radar.location_allowed("Bengaluru, India", config, job_mode="onsite"))
        self.assertFalse(radar.location_allowed("Remote - USA", config))
        self.assertTrue(radar.location_allowed("Bengaluru, India", config))

        remote_job = {
            **make_job("Software Engineer", "Build backend services.", "Remote - USA"),
            "source_details": {"workplace_type": "remote"},
        }
        hybrid_in_india = {
            **make_job("Software Engineer", "Build backend services.", "Bengaluru, India"),
            "source_details": {"workplace_type": "hybrid"},
        }
        onsite_in_austin = {
            **make_job("Software Engineer", "Build backend services.", "Austin, TX, USA"),
            "source_details": {"workplace_type": "onsite"},
        }
        self.assertTrue(match_details(remote_job, config)["match"])
        self.assertTrue(match_details(hybrid_in_india, config)["match"])
        self.assertTrue(match_details(onsite_in_austin, config)["match"])

    def test_remote_only_with_india_target_requires_remote_and_india(self):
        config = {**BASE_CONFIG, "locations": ["India"], "remote_only": True}
        self.assertTrue(radar.location_allowed("Remote - India", config))
        self.assertTrue(radar.location_allowed("Remote, Bengaluru, Karnataka, India", config))
        self.assertFalse(radar.location_allowed("Remote - USA", config))
        self.assertFalse(radar.location_allowed("Bengaluru, Karnataka, India", config))
        self.assertFalse(radar.location_allowed("Hybrid - Remote, India", config))

    def test_remote_only_without_target_location_means_remote_worldwide(self):
        config = {**BASE_CONFIG, "locations": [], "remote_only": True, "match_threshold": 0}
        self.assertTrue(radar.location_allowed("Remote - USA", config))
        self.assertTrue(radar.location_allowed("Remote - India", config))
        self.assertFalse(radar.location_allowed("Bengaluru, Karnataka, India", config))
        self.assertFalse(radar.location_allowed("Hybrid - Remote, India", config))
        self.assertFalse(radar.location_allowed("", config))

        matched = radar.match_details(
            make_job("Software Engineer", "Build backend services.", "Remote - USA"),
            config,
        )
        self.assertTrue(matched["match"])

    def test_anywhere_worldwide_location_keeps_work_mode_restrictions_separate(self):
        config = {**BASE_CONFIG, "locations": ["Anywhere in the World"], "remote_only": False}
        self.assertTrue(radar.location_allowed("Austin, TX, USA", config))
        self.assertTrue(radar.location_allowed("Bengaluru, Karnataka, India", config))

        remote_config = {**config, "remote_only": True}
        self.assertTrue(radar.location_allowed("Remote - USA", remote_config))
        self.assertFalse(radar.location_allowed("Austin, TX, USA", remote_config))

    def test_no_location_preferences_do_not_claim_or_score_a_location_match(self):
        job = {
            "title": "Software Engineer",
            "description": "Build and maintain software.",
            "location": "Bengaluru, Karnataka, India",
            "source_details": {"workplace_type": "onsite"},
        }
        common = {
            **BASE_CONFIG,
            "target_roles": ["Software Engineer"],
            "skills": [],
            "candidate_experience_years": None,
            "match_threshold": 0,
            "work_modes": ["On-site"],
            "remote_only": False,
        }

        worldwide = match_details(job, {**common, "locations": []})
        geographically_scoped = match_details(job, {**common, "locations": ["India"]})

        self.assertTrue(worldwide["match"])
        self.assertEqual(geographically_scoped["score"] - worldwide["score"], 20)
        self.assertNotIn("target location", worldwide["reasons"])
        self.assertIn("location not configured (neutral)", worldwide["reasons"])
        self.assertIn("target location", geographically_scoped["reasons"])

    def test_no_target_location_is_global_with_selected_work_modes(self):
        cases = (
            ("Remote", "remote", "Remote - USA", True),
            ("Hybrid", "hybrid", "Austin, TX", False),
            ("On-site", "onsite", "London, UK", False),
        )
        for mode, workplace_type, location, remote_only in cases:
            with self.subTest(mode=mode):
                config = {
                    **BASE_CONFIG,
                    "locations": [],
                    "remote_only": remote_only,
                    "work_modes": [mode],
                    "match_threshold": 0,
                }
                job = {
                    "title": "Software Engineer",
                    "description": "Build backend services.",
                    "location": location,
                    "source_details": {"workplace_type": workplace_type},
                }
                self.assertTrue(match_details(job, config)["match"])

        hybrid_only = {
            **BASE_CONFIG,
            "locations": [],
            "remote_only": False,
            "work_modes": ["Hybrid"],
        }
        remote_job = {
            "title": "Software Engineer",
            "description": "Build backend services.",
            "location": "Remote - USA",
            "source_details": {"workplace_type": "remote"},
        }
        self.assertFalse(match_details(remote_job, hybrid_only)["match"])

    def test_remote_only_uses_explicit_source_workplace_metadata(self):
        config = {**BASE_CONFIG, "locations": ["India"], "remote_only": True}
        remote_job = radar.normalize_job(
            "lever", "remote-workplace-1", "Acme", "Software Engineer",
            "Bengaluru, India", "https://example.com/remote",
            None, "unknown", "Build software.",
            source_details={"workplace_type": "remote"},
        )
        hybrid_job = radar.normalize_job(
            "lever", "hybrid-workplace-1", "Acme", "Software Engineer",
            "Bengaluru, India", "https://example.com/hybrid",
            None, "unknown", "Build software.",
            source_details={"workplace_type": "hybrid"},
        )
        self.assertTrue(radar.match_details(remote_job, config)["match"])
        self.assertFalse(radar.match_details(hybrid_job, config)["match"])

    def test_remote_only_uses_persisted_source_workplace_metadata(self):
        config = {**BASE_CONFIG, "locations": [], "remote_only": True, "match_threshold": 0}
        job = make_job("Software Engineer", "Build software.", "Bengaluru, India")
        job["source_details_json"] = '{"workplace_type":"remote"}'
        self.assertTrue(radar.match_details(job, config)["match"])

    def test_unqualified_remote_location_remains_global(self):
        config = {**BASE_CONFIG, "locations": ["Bengaluru, India", "Remote"]}
        self.assertTrue(radar.location_allowed("Remote - USA", config))

    def test_linkedin_fast_scan_staggers_all_query_location_pairs(self):
        config = {
            "locations": ["Bengaluru, India", "Gurugram, India", "Delhi, India", "Remote, India"],
            "linkedin_queries": ["software engineer", "automation engineer", "ai engineer", "react developer"],
        }
        original_deep_scan = radar.linkedin_last_deep_scan_at
        original_cursor = radar.linkedin_fast_target_cursor
        calls = []
        try:
            radar.linkedin_last_deep_scan_at = radar.iso(radar.now())
            radar.linkedin_fast_target_cursor = 0
            with patch.object(
                radar,
                "_linkedin_search_page",
                side_effect=lambda query, location, start, fast: (
                    calls.append((query, location, start, fast)) or []
                ),
            ):
                first_cycle = []
                cycles = []
                target_count = len(config["linkedin_queries"]) * len(config["locations"])
                cycle_count = (target_count + radar.LINKEDIN_FAST_TARGETS_PER_SCAN - 1) // radar.LINKEDIN_FAST_TARGETS_PER_SCAN
                for cycle_index in range(cycle_count):
                    calls.clear()
                    radar.linkedin_collect(config)
                    cycle = list(calls)
                    cycles.append(cycle)
                    if cycle_index == 0:
                        first_cycle = cycle
            expected = {
                (query, location, 0, True)
                for query in config["linkedin_queries"]
                for location in config["locations"]
            }
            self.assertEqual(len(first_cycle), radar.LINKEDIN_FAST_TARGETS_PER_SCAN)
            for cycle in cycles:
                self.assertEqual(len(cycle), radar.LINKEDIN_FAST_TARGETS_PER_SCAN)
            observed = [target for cycle in cycles for target in cycle]
            self.assertEqual(set(observed), expected)
            self.assertEqual(len(observed), len(expected))
            for previous, current in zip(cycles, cycles[1:]):
                self.assertTrue(set(previous).isdisjoint(set(current)))
        finally:
            radar.linkedin_last_deep_scan_at = original_deep_scan
            radar.linkedin_fast_target_cursor = original_cursor

    def test_linkedin_target_rotation_bounds_revisit_without_more_requests(self):
        queries = ["backend engineer", "data engineer", "qa engineer"]
        locations = ["Bengaluru", "Delhi", "Hyderabad"]
        target_count = len(queries) * len(locations)
        configured_poll = 300
        target_interval = radar.linkedin_target_scan_interval(configured_poll)

        # One request per half-interval matches the former two requests per
        # configured poll budget. For an odd target count it reduces the
        # worst-case revisit bound by one former poll cycle.
        old_worst_case = ((target_count + 1) // 2) * configured_poll
        new_worst_case = target_count * target_interval
        self.assertEqual(target_interval, 150)
        self.assertLess(new_worst_case, old_worst_case)
        self.assertEqual(1 / target_interval, 2 / configured_poll)

        original_deep_scan = radar.linkedin_last_deep_scan_at
        original_cursor = radar.linkedin_fast_target_cursor
        calls = []
        observed = []
        try:
            radar.linkedin_last_deep_scan_at = radar.iso(radar.now())
            radar.linkedin_fast_target_cursor = 0
            config = {"linkedin_queries": queries, "locations": locations}
            for _ in range(target_count):
                calls.clear()
                with patch.object(
                    radar,
                    "_linkedin_search_page",
                    side_effect=lambda query, location, start, fast: (
                        calls.append((query, location, start, fast)) or []
                    ),
                ):
                    radar.linkedin_collect(config)
                self.assertEqual(len(calls), 1)
                observed.extend(calls)

            expected = {(query, location, 0, True) for query in queries for location in locations}
            self.assertEqual(set(observed), expected)
            self.assertEqual(len(observed), target_count)
            self.assertEqual(radar.LINKEDIN_FAST_TARGETS_PER_SCAN, 1)
        finally:
            radar.linkedin_last_deep_scan_at = original_deep_scan
            radar.linkedin_fast_target_cursor = original_cursor

    def test_linkedin_http_429_honors_retry_after_and_blocks_followup_requests(self):
        original_state = {
            "last_request": radar.linkedin_last_http_request_monotonic,
            "until": radar.linkedin_rate_limited_until_monotonic,
            "last_rate": radar.linkedin_last_rate_limit_monotonic,
            "streak": radar.linkedin_rate_limit_streak,
            "generation": radar.linkedin_rate_limit_generation,
            "linkedin_source": dict(radar.source_state.get("linkedin", {})),
        }
        try:
            radar.linkedin_last_http_request_monotonic = 0.0
            radar.linkedin_rate_limited_until_monotonic = 0.0
            radar.linkedin_last_rate_limit_monotonic = 0.0
            radar.linkedin_rate_limit_streak = 0
            radar.linkedin_rate_limit_generation = 0

            class RateLimitedResponse:
                status_code = 429
                headers = {"Retry-After": "28800"}

                def raise_for_status(self):
                    error = radar.requests.HTTPError("429 Client Error")
                    error.response = self
                    raise error

            with patch.object(
                radar.requests, "get", return_value=RateLimitedResponse()
            ) as request:
                with self.assertRaises(radar.requests.HTTPError):
                    radar._linkedin_http_get("https://www.linkedin.com/jobs-guest/test")
                with self.assertRaises(radar.LinkedInRateLimitCooldown):
                    radar._linkedin_http_get("https://www.linkedin.com/jobs-guest/test")

            self.assertEqual(request.call_count, 1)
            self.assertGreaterEqual(
                radar.linkedin_rate_limited_until_monotonic - radar.time.monotonic(),
                28799,
            )
            self.assertEqual(radar.linkedin_rate_limit_streak, 1)
        finally:
            radar.linkedin_last_http_request_monotonic = original_state["last_request"]
            radar.linkedin_rate_limited_until_monotonic = original_state["until"]
            radar.linkedin_last_rate_limit_monotonic = original_state["last_rate"]
            radar.linkedin_rate_limit_streak = original_state["streak"]
            radar.linkedin_rate_limit_generation = original_state["generation"]
            if original_state["linkedin_source"]:
                radar.source_state["linkedin"] = original_state["linkedin_source"]
            else:
                radar.source_state.pop("linkedin", None)

    def test_linkedin_rate_limit_streak_escalates_across_successful_scans(self):
        original_state = {
            "deep_scan": radar.linkedin_last_deep_scan_at,
            "cursor": radar.linkedin_fast_target_cursor,
            "last_request": radar.linkedin_last_http_request_monotonic,
            "until": radar.linkedin_rate_limited_until_monotonic,
            "last_rate": radar.linkedin_last_rate_limit_monotonic,
            "streak": radar.linkedin_rate_limit_streak,
            "generation": radar.linkedin_rate_limit_generation,
            "linkedin_source": dict(radar.source_state.get("linkedin", {})),
        }
        try:
            radar.linkedin_last_deep_scan_at = radar.iso(radar.now())
            radar.linkedin_fast_target_cursor = 0
            radar.linkedin_last_http_request_monotonic = 0.0
            radar.linkedin_rate_limited_until_monotonic = 0.0
            radar.linkedin_last_rate_limit_monotonic = radar.time.monotonic() - 300
            radar.linkedin_rate_limit_streak = 1
            radar.linkedin_rate_limit_generation = 0
            config = {
                "locations": ["Bengaluru", "Gurugram", "Delhi", "Remote, India"],
                "linkedin_queries": ["software engineer", "python developer"],
            }

            with patch.object(radar, "_linkedin_search_page", return_value=[]):
                radar.linkedin_collect(config)

            # A successful scan must not erase a recent 429 streak.
            self.assertEqual(radar.linkedin_rate_limit_streak, 1)

            response = type("Response", (), {"status_code": 429, "headers": {}})()
            cooldown = radar._activate_linkedin_rate_limit(response)
            self.assertEqual(radar.linkedin_rate_limit_streak, 2)
            self.assertGreaterEqual(cooldown, 600)
        finally:
            radar.linkedin_last_deep_scan_at = original_state["deep_scan"]
            radar.linkedin_fast_target_cursor = original_state["cursor"]
            radar.linkedin_last_http_request_monotonic = original_state["last_request"]
            radar.linkedin_rate_limited_until_monotonic = original_state["until"]
            radar.linkedin_last_rate_limit_monotonic = original_state["last_rate"]
            radar.linkedin_rate_limit_streak = original_state["streak"]
            radar.linkedin_rate_limit_generation = original_state["generation"]
            if original_state["linkedin_source"]:
                radar.source_state["linkedin"] = original_state["linkedin_source"]
            else:
                radar.source_state.pop("linkedin", None)

    def test_linkedin_rate_limit_streak_escalates_to_four_hour_cap(self):
        original_state = {
            "until": radar.linkedin_rate_limited_until_monotonic,
            "last_rate": radar.linkedin_last_rate_limit_monotonic,
            "streak": radar.linkedin_rate_limit_streak,
            "generation": radar.linkedin_rate_limit_generation,
            "linkedin_source": dict(radar.source_state.get("linkedin", {})),
        }
        try:
            radar.linkedin_rate_limited_until_monotonic = 0.0
            # Five hours since the preceding 429 is shorter than the new
            # 24-hour clean-window reset, so escalation must be retained.
            radar.linkedin_last_rate_limit_monotonic = radar.time.monotonic() - 5 * 3600
            radar.linkedin_rate_limit_streak = 6
            radar.linkedin_rate_limit_generation = 0
            response = type("Response", (), {"status_code": 429, "headers": {}})()

            cooldown = radar._activate_linkedin_rate_limit(response)

            self.assertEqual(radar.linkedin_rate_limit_streak, 7)
            self.assertEqual(cooldown, 4 * 3600)
            self.assertEqual(
                radar.LINKEDIN_RATE_LIMIT_MAX_COOLDOWN_SECONDS,
                4 * 3600,
            )
        finally:
            radar.linkedin_rate_limited_until_monotonic = original_state["until"]
            radar.linkedin_last_rate_limit_monotonic = original_state["last_rate"]
            radar.linkedin_rate_limit_streak = original_state["streak"]
            radar.linkedin_rate_limit_generation = original_state["generation"]
            if original_state["linkedin_source"]:
                radar.source_state["linkedin"] = original_state["linkedin_source"]
            else:
                radar.source_state.pop("linkedin", None)

    def test_linkedin_rate_limit_streak_is_retained_after_one_clean_hour(self):
        original_state = {
            "until": radar.linkedin_rate_limited_until_monotonic,
            "last_rate": radar.linkedin_last_rate_limit_monotonic,
            "streak": radar.linkedin_rate_limit_streak,
            "generation": radar.linkedin_rate_limit_generation,
            "linkedin_source": dict(radar.source_state.get("linkedin", {})),
        }
        try:
            radar.linkedin_rate_limited_until_monotonic = 0.0
            radar.linkedin_last_rate_limit_monotonic = radar.time.monotonic() - 3601
            radar.linkedin_rate_limit_streak = 3
            radar.linkedin_rate_limit_generation = 0
            response = type("Response", (), {"status_code": 429, "headers": {}})()

            cooldown = radar._activate_linkedin_rate_limit(response)

            self.assertEqual(radar.linkedin_rate_limit_streak, 4)
            self.assertEqual(cooldown, 40 * 60)
        finally:
            radar.linkedin_rate_limited_until_monotonic = original_state["until"]
            radar.linkedin_last_rate_limit_monotonic = original_state["last_rate"]
            radar.linkedin_rate_limit_streak = original_state["streak"]
            radar.linkedin_rate_limit_generation = original_state["generation"]
            if original_state["linkedin_source"]:
                radar.source_state["linkedin"] = original_state["linkedin_source"]
            else:
                radar.source_state.pop("linkedin", None)

    def test_linkedin_rate_limit_streak_resets_after_24_hours_without_429(self):
        original_state = {
            "until": radar.linkedin_rate_limited_until_monotonic,
            "last_rate": radar.linkedin_last_rate_limit_monotonic,
            "streak": radar.linkedin_rate_limit_streak,
            "generation": radar.linkedin_rate_limit_generation,
            "linkedin_source": dict(radar.source_state.get("linkedin", {})),
        }
        try:
            radar.linkedin_rate_limited_until_monotonic = 0.0
            radar.linkedin_last_rate_limit_monotonic = (
                radar.time.monotonic() - radar.LINKEDIN_RATE_LIMIT_STREAK_RESET_SECONDS - 1
            )
            radar.linkedin_rate_limit_streak = 3
            radar.linkedin_rate_limit_generation = 0
            response = type("Response", (), {"status_code": 429, "headers": {}})()

            cooldown = radar._activate_linkedin_rate_limit(response)

            self.assertEqual(radar.linkedin_rate_limit_streak, 1)
            self.assertGreaterEqual(cooldown, 300)
        finally:
            radar.linkedin_rate_limited_until_monotonic = original_state["until"]
            radar.linkedin_last_rate_limit_monotonic = original_state["last_rate"]
            radar.linkedin_rate_limit_streak = original_state["streak"]
            radar.linkedin_rate_limit_generation = original_state["generation"]
            if original_state["linkedin_source"]:
                radar.source_state["linkedin"] = original_state["linkedin_source"]
            else:
                radar.source_state.pop("linkedin", None)

    def test_linkedin_search_batch_stops_after_first_429(self):
        original_state = {
            "deep_scan": radar.linkedin_last_deep_scan_at,
            "cursor": radar.linkedin_fast_target_cursor,
            "last_request": radar.linkedin_last_http_request_monotonic,
            "until": radar.linkedin_rate_limited_until_monotonic,
            "streak": radar.linkedin_rate_limit_streak,
            "generation": radar.linkedin_rate_limit_generation,
            "linkedin_source": dict(radar.source_state.get("linkedin", {})),
        }
        try:
            radar.linkedin_last_deep_scan_at = radar.iso(radar.now())
            radar.linkedin_fast_target_cursor = 0
            radar.linkedin_last_http_request_monotonic = 0.0
            radar.linkedin_rate_limited_until_monotonic = 0.0
            radar.linkedin_rate_limit_streak = 0
            radar.linkedin_rate_limit_generation = 0

            response = type("Response", (), {"status_code": 429, "headers": {}})()
            error = radar.requests.HTTPError("429 Client Error")
            error.response = response
            config = {
                "locations": ["Bengaluru", "Gurugram", "Delhi", "Remote, India"],
                "linkedin_queries": ["software engineer", "python developer"],
            }

            with patch.object(
                radar, "_linkedin_search_page", side_effect=error
            ) as search:
                jobs = radar.linkedin_collect(config)

            self.assertEqual(jobs, [])
            search.assert_called_once()
            self.assertEqual(radar.linkedin_fast_target_cursor, 0)
            self.assertGreater(radar._linkedin_cooldown_remaining(), 0)
            self.assertEqual(radar.linkedin_rate_limit_streak, 1)
        finally:
            radar.linkedin_last_deep_scan_at = original_state["deep_scan"]
            radar.linkedin_fast_target_cursor = original_state["cursor"]
            radar.linkedin_last_http_request_monotonic = original_state["last_request"]
            radar.linkedin_rate_limited_until_monotonic = original_state["until"]
            radar.linkedin_rate_limit_streak = original_state["streak"]
            radar.linkedin_rate_limit_generation = original_state["generation"]
            if original_state["linkedin_source"]:
                radar.source_state["linkedin"] = original_state["linkedin_source"]
            else:
                radar.source_state.pop("linkedin", None)

    def test_software_development_engineer_variant_matches(self):
        config = software_development_config(BASE_CONFIG)
        details = match_details(
            make_job(
                "Software Development Engineer 2",
                "",
                "Bengaluru, Karnataka, India",
            ),
            config,
        )
        self.assertTrue(details["match"])
        self.assertGreaterEqual(details["score"], 55)
        self.assertIn("software development", " ".join(details["reasons"]).lower())

    def test_javascript_developer_matches_from_skill_plus_title(self):
        config = software_development_config({
            **BASE_CONFIG,
            "skills": ["javascript", "python"],
        })
        details = match_details(
            make_job(
                "Javascript Developer",
                "",
                "Delhi, India",
            ),
            {
                **config,
                "locations": ["Delhi, India"],
            },
        )
        self.assertTrue(details["match"])
        self.assertGreaterEqual(details["score"], 55)
        self.assertIn("javascript", " ".join(details["reasons"]).lower())

    def test_matcher_rules_version_changes_evaluation_fingerprint(self):
        baseline = radar._config_fingerprint(BASE_CONFIG)
        with patch.object(
            radar,
            "MATCHER_RULES_VERSION",
            radar.MATCHER_RULES_VERSION + 1,
        ):
            upgraded = radar._config_fingerprint(BASE_CONFIG)
        self.assertNotEqual(baseline, upgraded)

    def test_operational_and_board_config_do_not_invalidate_evaluations(self):
        baseline = radar._config_fingerprint(BASE_CONFIG)
        board_scoped = {
            **BASE_CONFIG,
            "ashby_boards": [{"name": "One board", "url": "https://jobs.example/one"}],
            "greenhouse_boards": [],
            "source_enabled": {"ashby": True, "greenhouse": False},
            "poll_seconds": {"ashby": 60, "greenhouse": 120},
            "concurrency": 1,
            "require_explicit_experience_for_alerts": False,
        }
        self.assertEqual(baseline, radar._config_fingerprint(board_scoped))

    def test_evaluation_settings_change_evaluation_fingerprint(self):
        baseline = radar._config_fingerprint(BASE_CONFIG)
        for key, value in (
            ("target_roles", ["platform engineer"]),
            ("skills", ["rust"]),
            ("locations", ["Delhi, India"]),
            ("title_exclude", ["intern"]),
            ("excluded_role_terms", ["sales"]),
            ("remote_only", True),
            ("remote_worldwide", True),
            ("work_modes", ["Remote"]),
            ("candidate_experience_years", 4),
            ("min_experience_years", 1),
            ("max_experience_years", 5),
            ("match_threshold", 70),
            ("notifications_enabled", False),
        ):
            with self.subTest(key=key):
                changed = {**BASE_CONFIG, key: value}
                self.assertNotEqual(baseline, radar._config_fingerprint(changed))

    def test_description_role_mention_does_not_match_non_engineering_title(self):
        config = {
            **BASE_CONFIG,
            "target_roles": ["software engineer", "forward deployed engineer"],
            "skills": ["llm", "ai"],
        }
        details = match_details(
            make_job(
                "Conversation Quality Analyst",
                "Verify LLM evaluations and collaborate with forward deployed engineers.",
                "Bengaluru, India",
            ),
            config,
        )
        self.assertFalse(details["match"])
        self.assertIn("no configured target-role match", details["reasons"])

    def test_generic_engineering_title_uses_strong_description_evidence(self):
        config = {
            **BASE_CONFIG,
            "target_roles": ["Software Development"],
            "skills": ["python"],
            "_role_categories": list(radar._JOB_ROLE_CATEGORIES),
        }
        details = match_details(
            make_job(
                "Product Engineer",
                "Design and develop application software and microservices using Python and FastAPI. "
                "Build REST APIs for production services.",
                "Bengaluru, India",
            ),
            config,
        )
        self.assertTrue(details["match"])
        self.assertIn("role (category mapping): Software Development", details["reasons"])

    def test_unknown_experience_does_not_block_direct_role_match(self):
        config = {
            **BASE_CONFIG,
            "require_explicit_experience_for_alerts": False,
        }
        details = match_details(
            make_job(
                "Software Engineer",
                "",
                "Bengaluru, Karnataka, India",
            ),
            config,
        )
        self.assertTrue(details["match"])
        self.assertGreaterEqual(details["score"], 55)
        self.assertIn(
            "experience not stated",
            " ".join(details["reasons"]).lower(),
        )

    def test_database_links_strong_cross_source_duplicate(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                common = {
                    "company": "Acme Technologies Pvt Ltd",
                    "title": "Software Engineer - AI",
                    "location": "Bengaluru, Karnataka",
                    "url": "https://example.com/apply/123",
                    "description": "Build Python services. 0-2 years experience.",
                }
                first = normalize_job(
                    "linkedin", "li-1", common["company"], common["title"],
                    common["location"], common["url"], None, "unknown", common["description"],
                )
                second = normalize_job(
                    "naukri", "nk-1", "Acme Technologies", "Software Engineer AI",
                    "Bangalore", common["url"], None, "unknown",
                    "Build Python services. Experience: 0 to 2 years.",
                )
                self.assertEqual(upsert_jobs([first]), 1)
                self.assertEqual(upsert_jobs([second]), 1)
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    rows = conn.execute("""
                        SELECT source, canonical_opportunity_id
                        FROM jobs
                        ORDER BY id
                    """).fetchall()
                    ledger = conn.execute(
                        "SELECT count(*), min(status) FROM notification_ledger"
                    ).fetchone()
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[0][1], rows[1][1])
                self.assertEqual(ledger[0], 1)
                self.assertEqual(ledger[1], "pending")
            finally:
                radar.DB_PATH = original_db

    def test_existing_jobs_can_be_backfilled_into_evaluation_state(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()

                job = normalize_job(
                    "linkedin", "li-1", "Acme", "Software Engineer",
                    "Bengaluru", "https://linkedin.com/jobs/view/1", None,
                    "unknown", COMPLETE_ALERT_DESCRIPTION + " Requires 2 years of professional experience.",
                )
                self.assertEqual(upsert_jobs([job]), 1)

                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    conn.execute("DELETE FROM job_evaluations")
                    conn.commit()

                count = radar.backfill_job_evaluations(BASE_CONFIG)
                self.assertEqual(count, 1)

                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    row = conn.execute("""
                        SELECT match, score, alertable
                        FROM job_evaluations
                        WHERE job_id=1
                    """).fetchone()

                self.assertIsNotNone(row)
                self.assertEqual(row[0], 1)
                self.assertGreaterEqual(row[1], 55)
                self.assertEqual(row[2], 1)
            finally:
                radar.DB_PATH = original_db

    def test_new_opportunity_gets_pending_notification_state(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                job = normalize_job(
                    "linkedin", "li-1", "Acme", "Software Engineer",
                    "Bengaluru", "https://linkedin.com/jobs/view/1", None,
                    "unknown", "same listing metadata",
                )
                self.assertEqual(upsert_jobs([job]), 1)
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    row = conn.execute("SELECT status FROM notification_ledger").fetchone()
                self.assertEqual(row[0], "pending")
            finally:
                radar.DB_PATH = original_db

    def test_jd_experience_extraction_prefers_experience_text(self):
        jd = """
        Job Qualifications
        Mandatory Skills
        5+ years of full-time software development experience as a Python Developer.
        Expertise in FASTAPI Python framework.
        """
        self.assertEqual(radar.extract_jd_experience(jd), (5.0, None))

    def test_jd_enrichment_is_applied_before_notification_decision(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()

                job = normalize_job(
                    "linkedin",
                    "li-jd-flow",
                    "NTT DATA North America",
                    "Z3_Python developer",
                    "Bangalore Urban, Karnataka, India",
                    "https://in.linkedin.com/jobs/view/z3-python-developer",
                    None,
                    "minute",
                    "Z3_Python developer NTT DATA North America Bangalore",
                )
                job["needs_jd_enrichment"] = True

                class Response:
                    status_code = 200
                    text = """
                    <html><body><main>
                    Job Qualifications
                    Mandatory Skills
                    5+ years of full-time software development experience as a Python Developer.
                    Expertise in FASTAPI Python framework.
                    </main></body></html>
                    """

                with patch.object(radar.requests, "get", return_value=Response()):
                    self.assertEqual(radar.upsert_jobs([job], BASE_CONFIG), 1)

                radar.refresh_notification_decisions(BASE_CONFIG)

                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    row = conn.execute("""
                        SELECT e.match, e.alertable,
                               e.experience_min_years, e.experience_max_years
                        FROM job_evaluations e
                        WHERE e.job_id=1
                    """).fetchone()

                    notification = conn.execute("""
                        SELECT status
                        FROM notification_ledger
                        WHERE canonical_opportunity_id=(
                            SELECT canonical_opportunity_id
                            FROM jobs WHERE id=1
                        )
                    """).fetchone()

                self.assertEqual(row[0], 0)
                self.assertEqual(row[1], 0)
                self.assertEqual(row[2], 5.0)
                self.assertIsNone(row[3])
                self.assertEqual(notification[0], "suppressed")
            finally:
                radar.DB_PATH = original_db

    def test_new_linkedin_job_is_enriched_from_jd_before_matching(self):
        job = normalize_job(
            "linkedin",
            "li-jd",
            "NTT DATA North America",
            "Z3_Python developer",
            "Bengaluru, Karnataka, India",
            "https://in.linkedin.com/jobs/view/z3-python-developer",
            None,
            "minute",
            "Z3_Python developer NTT DATA North America Bengaluru",
        )

        class Response:
            status_code = 200
            text = """
            <html><body><main><div class="description__text">
            Job Qualifications
            Mandatory Skills
            5+ years of full-time software development experience as a Python Developer.
            Expertise in FASTAPI Python framework.
            </div></main></body></html>
            """

        with patch.object(radar.requests, "get", return_value=Response()):
            enriched = radar.enrich_linkedin_job(job)

        self.assertNotIn("JD:", enriched["description"])
        self.assertEqual(enriched["description_format"], "plain")
        self.assertIn("Python", enriched["source_details"]["key_skills"])
        self.assertEqual(
            enriched["source_details"]["linkedin_detail_extraction_version"], 2,
        )
        self.assertEqual(
            radar.extract_experience(enriched["description"]),
            (5.0, None),
        )

        result = match_details(enriched, BASE_CONFIG)
        self.assertFalse(result["match"])

    def test_linkedin_search_card_cannot_alert_until_detail_description_is_fetched(self):
        response = Mock(text="""
            <ul><li><div class="base-card">
              <a class="base-card__full-link" href="https://www.linkedin.com/jobs/view/1234567890"></a>
              <h3 class="base-search-card__title">Software Engineer</h3>
              <h4 class="base-search-card__subtitle">Acme</h4>
              <span class="job-search-card__location">Bengaluru, India</span>
              <time>1 hour ago</time>
              <p>Apply for this job. See responsibilities and qualifications.</p>
            </div></li></ul>
        """)
        job, = radar._linkedin_parse_page(response)
        self.assertTrue(job["source_details"]["description_is_excerpt"])

        evidence_config = {
            **BASE_CONFIG,
            "candidate_experience_years": None,
            "require_explicit_experience_for_alerts": False,
        }
        self.assertFalse(
            radar._notification_evidence_details(
                job, {"match": True}, evidence_config
            )["alertable"]
        )

        full_detail = """About the job
        Responsibilities
        Build and maintain software services for customers.
        Requirements
        Candidates need at least 2 years of professional experience.
        Collaborate with product and engineering teams to deliver reliable software.
        """
        with (
            patch.object(radar, "_recent_linkedin_description", return_value=None),
            patch.object(radar, "_linkedin_job_description", return_value=full_detail),
        ):
            enriched = radar.enrich_linkedin_job(job)

        self.assertNotIn("description_is_excerpt", enriched["source_details"])
        self.assertEqual(
            radar.assess_job_description(
                enriched["description"],
                title=enriched["title"],
                company=enriched["company"],
                source_details=enriched["source_details"],
            )["status"],
            "complete",
        )
        self.assertTrue(
            radar._notification_evidence_details(
                enriched, {"match": True}, evidence_config
            )["alertable"]
        )
    def test_existing_job_keeps_original_discovery_latency(self):
        from datetime import timedelta

        with TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()

                first = radar.normalize_job(
                    "linkedin", "li-latency", "Acme", "Software Engineer",
                    "Bengaluru", "https://linkedin.com/jobs/view/latency", 
                    radar.now() - timedelta(minutes=10), "minute",
                    "2 years experience",
                )
                first_discovery = first["discovered_at"]
                first_latency = first["discovery_latency_seconds"]

                self.assertEqual(radar.upsert_jobs([first], BASE_CONFIG), 1)

                second = dict(first)
                second["discovered_at"] = radar.iso(radar.now())
                second["source_posted_at"] = radar.iso(radar.now() - timedelta(minutes=1))
                second["discovery_latency_seconds"] = 60

                self.assertEqual(radar.upsert_jobs([second], BASE_CONFIG), 0)

                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    row = conn.execute(
                        "SELECT discovered_at, discovery_latency_seconds FROM jobs WHERE id=1"
                    ).fetchone()

                self.assertEqual(row[0], first_discovery)
                self.assertEqual(row[1], first_latency)
            finally:
                radar.DB_PATH = original_db


    def test_normalize_job_rejects_posted_timestamp_after_discovery(self):
        from datetime import timedelta

        observed_at = radar.now()
        with patch.object(radar, "now", return_value=observed_at):
            job = normalize_job(
                "linkedin", "li-future-post", "Acme", "Software Engineer",
                "Bengaluru", "https://linkedin.com/jobs/view/future-post",
                observed_at + timedelta(minutes=5), "minute", "2 years experience",
            )

        self.assertIsNone(job["source_posted_at"])
        self.assertEqual(job["posted_precision"], "unknown")
        self.assertIsNone(job["discovery_latency_seconds"])

    def test_existing_job_does_not_backfill_post_time_after_first_discovery(self):
        from datetime import timedelta

        with TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                first = normalize_job(
                    "linkedin", "li-late-metadata", "Acme", "Software Engineer",
                    "Bengaluru", "https://linkedin.com/jobs/view/late-metadata",
                    None, "unknown", "2 years experience",
                )
                self.assertEqual(upsert_jobs([first], BASE_CONFIG), 1)

                original_discovery = radar.parse_relative(first["discovered_at"])
                second = dict(first)
                with patch.object(
                    radar, "now",
                    return_value=original_discovery + timedelta(minutes=10),
                ):
                    second["discovered_at"] = radar.iso(radar.now())
                    second["source_posted_at"] = radar.iso(
                        original_discovery + timedelta(minutes=5)
                    )
                    second["posted_precision"] = "minute"
                    second["discovery_latency_seconds"] = 300
                    self.assertEqual(upsert_jobs([second], BASE_CONFIG), 0)

                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    row = conn.execute(
                        "SELECT source_posted_at, posted_precision FROM jobs WHERE id=1"
                    ).fetchone()
                self.assertIsNone(row[0])
                self.assertEqual(row[1], "unknown")
            finally:
                radar.DB_PATH = original_db

    def test_init_db_clears_legacy_post_times_after_discovery(self):
        from datetime import timedelta

        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                job = normalize_job(
                    "linkedin", "li-legacy-future-post", "Acme", "Software Engineer",
                    "Bengaluru", "https://linkedin.com/jobs/view/legacy-future-post",
                    radar.now() - timedelta(minutes=2), "minute", "2 years experience",
                )
                self.assertEqual(upsert_jobs([job], BASE_CONFIG), 1)
                invalid_posted_at = radar.iso(
                    radar.parse_relative(job["discovered_at"]) + timedelta(minutes=5)
                )
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    conn.execute(
                        "UPDATE jobs SET source_posted_at=?, posted_precision='minute', "
                        "discovery_latency_seconds=0 WHERE id=1",
                        (invalid_posted_at,),
                    )
                    conn.commit()

                radar.init_db()
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    row = conn.execute(
                        "SELECT source_posted_at, posted_precision, discovery_latency_seconds "
                        "FROM jobs WHERE id=1"
                    ).fetchone()
                self.assertIsNone(row[0])
                self.assertEqual(row[1], "unknown")
                self.assertIsNone(row[2])
            finally:
                radar.DB_PATH = original_db

    def test_daily_reset_uses_ist_midnight(self):
        start = current_day_start_utc()
        local = start.astimezone(radar.IST)
        self.assertEqual(local.hour, 0)
        self.assertEqual(local.minute, 0)
        self.assertEqual(local.second, 0)

    def test_telegram_timestamp_is_human_readable_ist(self):
        self.assertEqual(
            _format_timestamp("2026-10-08T07:30:50.260596+00:00"),
            "08 Oct 2026, 1:00 PM IST",
        )

    def test_telegram_hides_post_time_after_discovery(self):
        item = {
            "score": 100,
            "title": "Full Stack Developer",
            "company": "Vertigo Media",
            "location": "Greater Bengaluru Area",
            "source": "linkedin",
            "source_posted_at": "2026-10-11T12:31:00+00:00",
            "posted_precision": "minute",
            "discovered_at": "2026-10-11T12:26:00+00:00",
            "experience_min_years": 1,
            "experience_max_years": 1,
            "url": "https://example.com/job/123",
            "match_reasons_json": "[]",
        }

        message = format_notification(item)

        self.assertIn("🕐 Posted: Unknown", message)
        self.assertIn("🔎 Discovered: 11 Oct 2026, 5:56 PM IST", message)
        self.assertNotIn("6:01 PM IST", message)

    def test_telegram_message_format_contains_core_fields(self):
        item = {
            "score": 88,
            "title": "Software Engineer - AI",
            "company": "Acme",
            "location": "Bengaluru",
            "source": "linkedin",
            "source_posted_at": "2026-10-08T07:00:00+00:00",
            "posted_precision": "minute",
            "discovered_at": "2026-10-08T07:05:00+00:00",
            "experience_min_years": 2,
            "experience_max_years": 3,
            "url": "https://example.com/apply/123",
            "match_reasons_json": "[\"role (title): software engineer\", \"skills: python, ai\"]",
        }
        message = format_notification(item)
        self.assertIn("88% MATCH", message)
        self.assertIn("Software Engineer - AI", message)
        self.assertIn("Acme", message)
        self.assertIn("Bengaluru", message)
        self.assertIn("Apply → https://example.com/apply/123", message)

    def test_provider_backed_linkedin_notification_hides_provider_name(self):
        item = {
            "score": 85,
            "title": "React Native Developer",
            "company": "Skild AI",
            "location": "Bengaluru, India",
            "source": "brightdata_linkedin",
            "url": "https://www.linkedin.com/jobs/view/1234567890/",
        }
        message = format_notification(item)
        self.assertIn("Source: LinkedIn", message)
        self.assertNotIn("brightdata", message.casefold())

    def test_admin_jobs_feed_uses_global_score_for_alertability(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                admin = self._create_direct_api_admin()
                job = normalize_job(
                    "linkedin", "li-admin-global-score", "Acme", "Software Engineer",
                    "Bengaluru, India", "https://linkedin.com/jobs/view/global-score",
                    None, "unknown", "Build Python services. Experience 1-2 years.",
                )
                self.assertEqual(upsert_jobs([job], BASE_CONFIG), 1)
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    global_evaluation = conn.execute(
                        "SELECT match, score, reasons_json, experience_min_years, "
                        "experience_max_years, alertable FROM job_evaluations WHERE job_id=1"
                    ).fetchone()
                    self.assertTrue(global_evaluation[0])
                    self.assertGreater(global_evaluation[1], 0)
                    conn.execute(
                        "INSERT OR REPLACE INTO user_job_evaluations "
                        "(user_id,job_id,preference_fingerprint,evaluated_at,match,score,"
                        "reasons_json,experience_min_years,experience_max_years,alertable,"
                        "alertability_reasons_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (admin["id"], 1, "stale", radar.iso(radar.now()), 0, 0,
                         '["stale member evaluation"]', None, None, 0, "[]"),
                    )
                    conn.commit()
                conn.close()

                with patch.object(
                    radar, "ensure_user_job_evaluations_initialized", return_value=None
                ), patch.object(radar, "get_config", return_value=BASE_CONFIG):
                    response = radar.jobs(minutes=60, limit=100, user=admin)
                item = next(
                    entry for entry in response["jobs"]
                    if entry["source_job_id"] == "li-admin-global-score"
                )
                self.assertEqual(item["likely_match"], bool(global_evaluation[0]))
                self.assertEqual(item["match_score"], global_evaluation[1])
                self.assertEqual(item["match_reasons"], json.loads(global_evaluation[2]))
                self.assertEqual(item["experience_min_years"], 1.0)
                self.assertEqual(item["experience_max_years"], 2.0)
                self.assertEqual(item["alertable"], bool(global_evaluation[5]))
            finally:
                radar.DB_PATH = original_db

    def test_naukri_notification_preserves_date_precision_and_experience(self):
        item = {
            "score": 66,
            "title": "React Developer",
            "company": "Senniper Technologies India",
            "location": "Gurugram, India",
            "source": "naukri",
            "source_posted_at": "2026-10-08T00:00:00+00:00",
            "posted_precision": "date",
            "discovered_at": "2026-10-08T09:00:00+00:00",
            "experience_min_years": 2,
            "experience_max_years": 4,
            "url": "https://www.naukri.com/job-listings/example",
            "match_reasons_json": "[\"react\", \"node.js\", \"location fit\", \"experience fit\"]",
        }

        message = format_notification(item)

        self.assertIn("Posted: 08 Oct 2026 (date only)", message)
        self.assertNotIn("Posted: 08 Oct 2026, 12:00 AM IST", message)
        self.assertIn("🧾 Experience: 2-4", message)
        self.assertIn("Source: naukri", message)
        self.assertIn("React Developer", message)

    def test_telegram_send_success(self):
        original_post = __import__("v2.telegram", fromlist=["requests"]).requests.post
        class Response:
            status_code = 200
            def json(self):
                return {"ok": True, "result": {"message_id": 1}}
        module = __import__("v2.telegram", fromlist=["requests"])
        module.requests.post = lambda *args, **kwargs: Response()
        try:
            send_message("token", "chat", "hello")
        finally:
            module.requests.post = original_post

    def test_telegram_rejects_auth_error_without_retry(self):
        module = __import__("v2.telegram", fromlist=["requests"])
        original_post = module.requests.post
        class Response:
            status_code = 401
            def json(self):
                return {"ok": False, "description": "Unauthorized"}
        module.requests.post = lambda *args, **kwargs: Response()
        try:
            with self.assertRaises(Exception) as ctx:
                send_message("token", "chat", "hello")
            self.assertFalse(getattr(ctx.exception, "retryable", True))
        finally:
            module.requests.post = original_post

    def test_rejected_new_opportunity_is_suppressed(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                job = normalize_job(
                    "linkedin", "li-rejected", "Acme", "Senior Software Engineer",
                    "Bengaluru", "https://linkedin.com/jobs/view/rejected", None,
                    "unknown", "Build Python services. 2 years experience.",
                )
                self.assertEqual(upsert_jobs([job], BASE_CONFIG), 1)
                self.assertEqual(radar.refresh_notification_decisions(BASE_CONFIG), 1)
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    row = conn.execute(
                        "SELECT status, decision_reason_json FROM notification_ledger"
                    ).fetchone()
                self.assertEqual(row[0], "suppressed")
                self.assertIn("no profile-matching observation", row[1])
            finally:
                radar.DB_PATH = original_db

    def test_alertable_new_opportunity_moves_to_queue(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                job = normalize_job(
                    "linkedin", "li-queue", "Acme", "Software Engineer",
                    "Bengaluru", "https://linkedin.com/jobs/view/queue", None,
                    "unknown", COMPLETE_ALERT_DESCRIPTION + " Requires 2 years of professional experience.",
                )
                self.assertEqual(upsert_jobs([job], BASE_CONFIG), 1)
                self.assertEqual(radar.refresh_notification_decisions(BASE_CONFIG), 1)
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    row = conn.execute(
                        "SELECT status, candidate_job_id FROM notification_ledger"
                    ).fetchone()
                self.assertEqual(row[0], "queued")
                self.assertEqual(row[1], 1)
            finally:
                radar.DB_PATH = original_db

    def test_jobs_api_returns_persisted_match_and_notification_decisions(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                admin = self._create_direct_api_admin()
                job = normalize_job(
                    "linkedin", "li-api-consistency", "Acme", "Software Engineer",
                    "Bengaluru, India", "https://linkedin.com/jobs/view/api-consistency",
                    None, "unknown", COMPLETE_ALERT_DESCRIPTION + " Requires 1-2 years of professional experience.",
                )
                self.assertEqual(upsert_jobs([job], BASE_CONFIG), 1)
                self.assertEqual(radar.refresh_notification_decisions(BASE_CONFIG), 1)

                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    persisted = conn.execute("""
                        SELECT e.match, e.score, e.alertable, nl.status,
                               nl.decision_reason_json
                        FROM jobs j
                        JOIN job_evaluations e ON e.job_id=j.id
                        JOIN notification_ledger nl
                          ON nl.canonical_opportunity_id=j.canonical_opportunity_id
                        WHERE j.source_job_id='li-api-consistency'
                    """).fetchone()

                with patch.object(radar, "get_config", return_value=BASE_CONFIG):
                    response = radar.jobs(minutes=60, limit=100, today_only=True, user=admin)
                item = next(
                    entry for entry in response["jobs"]
                    if entry["source_job_id"] == "li-api-consistency"
                )

                self.assertEqual(item["likely_match"], bool(persisted[0]))
                self.assertEqual(item["match_score"], persisted[1])
                self.assertEqual(item["alertable"], bool(persisted[2]))
                self.assertEqual(item["notification_status"], persisted[3])
                self.assertEqual(
                    item["notification_decision_reasons"],
                    json.loads(persisted[4]),
                )
                self.assertEqual(item["notification_status"], "queued")
            finally:
                radar.DB_PATH = original_db

    def test_queued_opportunity_reverts_to_pending_when_alertability_is_lost(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()

                relaxed = {
                    **BASE_CONFIG,
                    "require_explicit_experience_for_alerts": False,
                }

                job = normalize_job(
                    "linkedin", "li-queue-revalidate", "Acme", "AI Engineer",
                    "Bengaluru", "https://linkedin.com/jobs/view/revalidate", None,
                    "unknown", COMPLETE_ALERT_DESCRIPTION.replace("backend services", "AI systems")
                    + " Collaborate with engineering teams to deliver reliable machine learning products.",
                )

                self.assertEqual(upsert_jobs([job], relaxed), 1)
                self.assertEqual(
                    radar.refresh_notification_decisions(relaxed),
                    1,
                )

                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    row = conn.execute("""
                        SELECT status, candidate_job_id
                        FROM notification_ledger
                    """).fetchone()

                self.assertEqual(row[0], "queued")
                self.assertEqual(row[1], 1)

                notifications_disabled = {
                    **BASE_CONFIG,
                    "notifications_enabled": False,
                }
                self.assertEqual(
                    radar.refresh_job_evaluations(notifications_disabled),
                    1,
                )
                self.assertEqual(
                    radar.refresh_notification_decisions(notifications_disabled),
                    1,
                )

                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    row = conn.execute("""
                        SELECT status, candidate_job_id
                        FROM notification_ledger
                    """).fetchone()

                self.assertEqual(row[0], "pending")
                self.assertIsNone(row[1])
            finally:
                radar.DB_PATH = original_db

    def test_new_observation_reactivates_suppressed_alertable_opportunity(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()

                shared_url = "https://example.com/jobs/software-engineer"

                old_job = normalize_job(
                    "linkedin",
                    "li-old",
                    "Acme",
                    "Senior Software Engineer",
                    "Bengaluru",
                    shared_url,
                    None,
                    "unknown",
                    COMPLETE_ALERT_DESCRIPTION + " Requires 2 years of professional experience.",
                )
                self.assertEqual(upsert_jobs([old_job], BASE_CONFIG), 1)
                self.assertEqual(
                    radar.refresh_notification_decisions(BASE_CONFIG),
                    1,
                )

                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    row = conn.execute("""
                        SELECT status, canonical_opportunity_id
                        FROM notification_ledger
                    """).fetchone()

                self.assertEqual(row[0], "suppressed")
                original_canonical_id = row[1]

                new_job = normalize_job(
                    "naukri",
                    "nk-new",
                    "Acme",
                    "Software Engineer",
                    "Bengaluru",
                    shared_url,
                    None,
                    "unknown",
                    COMPLETE_ALERT_DESCRIPTION + " Requires 2 years of professional experience.",
                )
                self.assertEqual(upsert_jobs([new_job], BASE_CONFIG), 1)

                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    row = conn.execute("""
                        SELECT canonical_opportunity_id
                        FROM jobs
                        WHERE source='naukri' AND source_job_id='nk-new'
                    """).fetchone()

                self.assertEqual(row[0], original_canonical_id)

                changed = radar.refresh_notification_decisions(BASE_CONFIG)
                self.assertEqual(changed, 1)

                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    row = conn.execute("""
                        SELECT status, candidate_job_id
                        FROM notification_ledger
                        WHERE canonical_opportunity_id=?
                    """, (original_canonical_id,)).fetchone()

                self.assertEqual(row[0], "queued")
                self.assertIsNotNone(row[1])
            finally:
                radar.DB_PATH = original_db

    def test_unknown_experience_new_opportunity_is_queued_when_match_threshold_passes(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                job = normalize_job(
                    "linkedin", "li-unknown", "Acme", "AI Engineer",
                    "Bengaluru", "https://linkedin.com/jobs/view/unknown", None,
                    "unknown", COMPLETE_ALERT_DESCRIPTION.replace("backend services", "AI systems")
                    + " Collaborate with engineering teams to deliver reliable machine learning products.",
                )
                self.assertEqual(upsert_jobs([job], BASE_CONFIG), 1)
                self.assertEqual(radar.refresh_notification_decisions(BASE_CONFIG), 1)
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    row = conn.execute(
                        "SELECT status, candidate_job_id FROM notification_ledger"
                    ).fetchone()
                self.assertEqual(row[0], "queued")
                self.assertEqual(row[1], 1)
            finally:
                radar.DB_PATH = original_db

    def test_deprecated_experience_alert_gate_does_not_change_eligibility(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                job = normalize_job(
                    "linkedin", "li-config", "Acme", "AI Engineer",
                    "Bengaluru", "https://linkedin.com/jobs/view/config", None,
                    "unknown", "We are seeking an AI Engineer to design and build AI systems with Python. "
                    "You will work with our engineering team to deliver reliable production services, "
                    "collaborate with product partners, and maintain clear technical documentation.",
                )
                self.assertEqual(upsert_jobs([job], BASE_CONFIG), 1)

                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    row = conn.execute(
                        "SELECT alertable FROM job_evaluations WHERE job_id=1"
                    ).fetchone()
                self.assertEqual(row[0], 1)

                relaxed = {
                    **BASE_CONFIG,
                    "require_explicit_experience_for_alerts": False,
                }
                # This legacy setting is no longer read by the matcher or
                # alertability policy, so changing it must not invalidate the
                # persisted evaluation.
                self.assertEqual(radar.refresh_job_evaluations(relaxed), 0)

                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    row = conn.execute(
                        "SELECT alertable FROM job_evaluations WHERE job_id=1"
                    ).fetchone()
                self.assertEqual(row[0], 1)
            finally:
                radar.DB_PATH = original_db

    def test_stale_alertable_opportunity_is_suppressed(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                job = normalize_job(
                    "linkedin", "li-stale", "Acme", "Software Engineer",
                    "Bengaluru", "https://linkedin.com/jobs/view/stale", None,
                    "unknown", "Build Python services. 2 years experience.",
                )
                self.assertEqual(upsert_jobs([job], BASE_CONFIG), 1)
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    old = "2026-10-01T00:00:00+00:00"
                    conn.execute(
                        "UPDATE jobs SET source_posted_at=?, posted_precision=? WHERE id=1",
                        (old, "minute"),
                    )
                    conn.commit()
                self.assertEqual(radar.refresh_notification_decisions(BASE_CONFIG), 1)
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    row = conn.execute(
                        "SELECT status FROM notification_ledger"
                    ).fetchone()
                self.assertEqual(row[0], "suppressed")
            finally:
                radar.DB_PATH = original_db

    def test_existing_opportunity_can_be_backfilled_as_suppressed(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                job = normalize_job(
                    "linkedin", "li-1", "Acme", "Software Engineer",
                    "Bengaluru", "https://linkedin.com/jobs/view/1", None,
                    "unknown", "same listing metadata",
                )
                self.assertEqual(upsert_jobs([job]), 1)
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    conn.execute("DELETE FROM notification_ledger")
                    conn.commit()
                radar.backfill_notification_ledger()
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    row = conn.execute("SELECT status FROM notification_ledger").fetchone()
                self.assertEqual(row[0], "suppressed")
            finally:
                radar.DB_PATH = original_db

    def test_same_source_distinct_listings_stay_separate(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                first = normalize_job(
                    "linkedin", "li-1", "Acme", "Software Engineer",
                    "Bengaluru", "https://linkedin.com/jobs/view/1", None,
                    "unknown", "same listing metadata",
                )
                second = normalize_job(
                    "linkedin", "li-2", "Acme", "Software Engineer",
                    "Bengaluru", "https://linkedin.com/jobs/view/2", None,
                    "unknown", "same listing metadata",
                )
                self.assertEqual(upsert_jobs([first, second]), 2)
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    ids = [row[0] for row in conn.execute(
                        "SELECT canonical_opportunity_id FROM jobs ORDER BY id"
                    ).fetchall()]
                self.assertNotEqual(ids[0], ids[1])
            finally:
                radar.DB_PATH = original_db

    def test_database_keeps_ambiguous_duplicate_separate(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                first = normalize_job(
                    "linkedin", "li-1", "Acme", "Software Engineer",
                    "Bengaluru", "https://linkedin.com/jobs/view/1", None,
                    "unknown", "Be an early applicant",
                )
                second = normalize_job(
                    "naukri", "nk-1", "Acme", "Software Engineer",
                    "Bangalore", "https://naukri.com/job-listings/2", None,
                    "unknown", "Experience with distributed systems and APIs.",
                )
                self.assertEqual(upsert_jobs([first, second]), 2)
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    ids = [row[0] for row in conn.execute(
                        "SELECT canonical_opportunity_id FROM jobs ORDER BY id"
                    ).fetchall()]
                self.assertNotEqual(ids[0], ids[1])
            finally:
                radar.DB_PATH = original_db

    def test_canonical_url_normalization_removes_tracking(self):
        self.assertEqual(
            canonicalize_url("https://WWW.example.com/jobs/123/?utm_source=x&ref=abc&b=2&a=1"),
            "https://example.com/jobs/123?a=1&b=2",
        )

    def test_company_and_location_aliases_normalize(self):
        self.assertEqual(normalize_company("Acme Technologies Pvt. Ltd."), "acme technologies")
        self.assertEqual(normalize_location("Bengaluru, Karnataka"), "bangalore")
        self.assertEqual(normalize_location("Gurugram, Haryana"), "gurgaon")

    def test_cross_source_exact_experience_match_is_auto_linked(self):
        left = {
            "company": "Acme Technologies Pvt Ltd",
            "title": "Software Engineer - AI",
            "location": "Bengaluru, Karnataka",
            "url": "https://linkedin.com/jobs/view/123",
            "description": "Build Python services. 0-2 years experience.",
        }
        right = {
            "company": "Acme Technologies",
            "title": "Software Engineer AI",
            "location": "Bangalore",
            "url": "https://naukri.com/job-listings/456",
            "description": "Build Python services. Experience: 0 to 2 years.",
            "canonical_url": "",
        }
        score, method = canonical_match_score(left, right)
        self.assertGreaterEqual(score, 95)
        self.assertEqual(method, "metadata_experience")
        self.assertTrue(auto_link_allowed(score, method))

    def test_incompatible_experience_ranges_are_not_duplicate_candidates(self):
        left = {
            "company": "IBM",
            "title": "Application Developer-Java & Web Technologies",
            "location": "Bengaluru, Karnataka",
            "url": "https://linkedin.com/jobs/view/123",
            "description": "Application Developer-Java & Web Technologies. 2-4 years experience.",
        }
        right = {
            "company": "IBM",
            "title": "Application Developer-Java & Web Technologies",
            "location": "Bengaluru, India",
            "url": "https://naukri.com/job-listings/456",
            "description": "5 to 7 years experience.",
            "canonical_url": "",
        }
        score, method = canonical_match_score(left, right)
        self.assertEqual(score, 0)
        self.assertEqual(method, "none")
        self.assertFalse(auto_link_allowed(score, method))

    def test_same_company_title_location_without_corroboration_is_not_auto_linked(self):
        left = {
            "company": "Acme Technologies",
            "title": "Software Engineer",
            "location": "Bengaluru",
            "url": "https://linkedin.com/jobs/view/123",
            "description": "Be an early applicant",
        }
        right = {
            "company": "Acme Technologies",
            "title": "Software Engineer",
            "location": "Bangalore",
            "url": "https://naukri.com/job-listings/456",
            "description": "Experience with distributed systems and APIs.",
            "canonical_url": "",
        }
        score, method = canonical_match_score(left, right)
        self.assertEqual(score, 88)
        self.assertFalse(auto_link_allowed(score, method))

    def test_legacy_config_migrates_linkedin_poll_to_120_seconds(self):
        defaults = {
            "config_version": 8,
            "poll_seconds": {"linkedin": 120, "naukri": 300},
            "source_enabled": {
                "linkedin": True, "naukri": True,
                "instahyre": False, "greenhouse": False,
            },
        }
        prior_runtime = {
            "config_version": 7,
            "poll_seconds": {"linkedin": 60, "naukri": 420},
            "source_enabled": {
                "linkedin": True, "naukri": True,
                "instahyre": False, "greenhouse": False,
            },
        }

        merged = _merge_config(defaults, prior_runtime)

        self.assertEqual(merged["poll_seconds"]["linkedin"], 120)
        self.assertEqual(merged["poll_seconds"]["naukri"], 420)

    def test_v9_config_migrates_linkedin_to_free_first_request_budget(self):
        defaults = {
            "config_version": 10,
            "poll_seconds": {"linkedin": 180, "naukri": 300},
            "source_enabled": {
                "linkedin": True, "naukri": True,
                "instahyre": False, "greenhouse": False,
            },
            "require_explicit_experience_for_alerts": False,
        }
        previous = {
            "config_version": 9,
            "poll_seconds": {"linkedin": 120, "naukri": 420},
            "source_enabled": {
                "linkedin": True, "naukri": True,
                "instahyre": False, "greenhouse": False,
            },
            "require_explicit_experience_for_alerts": False,
        }

        merged = _merge_config(defaults, previous)

        self.assertEqual(merged["config_version"], 10)
        self.assertEqual(merged["poll_seconds"]["linkedin"], 180)
        self.assertEqual(merged["poll_seconds"]["naukri"], 420)
        self.assertEqual(merged["require_explicit_experience_for_alerts"], False)

    def test_v23_config_migrates_brightdata_to_two_minute_polling(self):
        defaults = {
            "config_version": 23,
            "poll_seconds": {"brightdata_linkedin": 120, "theirstack_api": 3600},
            "source_enabled": {"brightdata_linkedin": True},
        }
        previous = {
            "config_version": 22,
            "poll_seconds": {"brightdata_linkedin": 300, "theirstack_api": 1800},
            "source_enabled": {"brightdata_linkedin": True},
        }

        merged = _merge_config(defaults, previous)

        self.assertEqual(merged["config_version"], 23)
        self.assertEqual(merged["poll_seconds"]["brightdata_linkedin"], 120)
        self.assertEqual(merged["poll_seconds"]["theirstack_api"], 1800)

    def test_v24_config_enables_configured_brightdata_linkedin_backup(self):
        defaults = {
            "config_version": 24,
            "poll_seconds": {"brightdata_linkedin": 120},
            "source_enabled": {"brightdata_linkedin": True},
        }
        previous = {
            "config_version": 23,
            "poll_seconds": {"brightdata_linkedin": 120},
            "source_enabled": {"brightdata_linkedin": False},
        }

        merged = _merge_config(defaults, previous)

        self.assertEqual(merged["config_version"], 24)
        self.assertTrue(merged["source_enabled"]["brightdata_linkedin"])

    def test_v26_config_enables_reviewed_feeds_and_keeps_wwr_disabled(self):
        defaults = {
            "config_version": 26,
            "poll_seconds": {
                "remoteok": 900,
                "himalayas": 3600,
                "weworkremotely": 600,
                "jobicy": 3600,
            },
            "source_enabled": {
                "remoteok": True,
                "himalayas": True,
                "weworkremotely": False,
                "jobicy": True,
            },
            "jobicy_boards": [
                {"careers_url": "https://jobicy.com/api/jobs", "company": "Jobicy"},
            ],
        }
        previous = {
            "config_version": 24,
            "source_enabled": {
                "remoteok": False,
                "himalayas": False,
                "weworkremotely": True,
                "jobicy": False,
            },
            "jobicy_boards": [],
        }

        merged = _merge_config(defaults, previous)

        self.assertEqual(merged["config_version"], 26)
        self.assertTrue(merged["source_enabled"]["remoteok"])
        self.assertTrue(merged["source_enabled"]["himalayas"])
        self.assertTrue(merged["source_enabled"]["jobicy"])
        self.assertFalse(merged["source_enabled"]["weworkremotely"])
        self.assertEqual(merged["jobicy_boards"], defaults["jobicy_boards"])

    def test_v27_config_moves_theirstack_portal_polling_to_fifteen_minutes(self):
        defaults = {
            "config_version": 27,
            "poll_seconds": {"theirstack_api": 900},
            "source_enabled": {"theirstack_api": True},
        }
        previous = {
            "config_version": 26,
            "poll_seconds": {"theirstack_api": 3600},
            "source_enabled": {"theirstack_api": True},
        }
        migrated = _merge_config(defaults, previous)
        self.assertEqual(migrated["poll_seconds"]["theirstack_api"], 900)

        customized = _merge_config(defaults, {
            **previous, "config_version": 27,
            "poll_seconds": {"theirstack_api": 1800},
        })
        self.assertEqual(customized["poll_seconds"]["theirstack_api"], 1800)

    def test_v25_jobicy_migration_makes_legacy_runtime_config_valid(self):
        defaults = json.loads(
            Path(radar.__file__).with_name("config.prod.json").read_text(encoding="utf-8")
        )
        previous = json.loads(
            Path(radar.__file__).with_name("config.json").read_text(encoding="utf-8")
        )
        previous["config_version"] = 24
        previous["jobicy_boards"] = []

        merged = _merge_config(defaults, previous)
        # These integrations are environment-secret gated and are irrelevant to
        # this config migration test; do not require live credentials here.
        for source in ("hirebase", "theirstack_api", "brightdata_linkedin"):
            merged["source_enabled"][source] = False

        validated = radar.validate_config(merged)

        self.assertTrue(validated["source_enabled"]["jobicy"])
        self.assertEqual(validated["jobicy_boards"], defaults["jobicy_boards"])

    def test_linkedin_request_budget_defaults_are_conservative(self):
        self.assertEqual(radar.LINKEDIN_MIN_REQUEST_INTERVAL_SECONDS, 4.0)
        self.assertEqual(radar.LINKEDIN_FAST_TARGETS_PER_SCAN, 1)
        self.assertEqual(radar.LINKEDIN_DEEP_SCAN_SECONDS, 1800)
        self.assertEqual(radar.LINKEDIN_DETAIL_WORKERS, 1)
        self.assertEqual(radar.linkedin_target_scan_interval(180), 90)
        self.assertEqual(radar.linkedin_target_scan_interval(300), 150)

    def test_v8_config_migrates_to_threshold_only_alert_policy(self):
        defaults = {
            "config_version": 9,
            "require_explicit_experience_for_alerts": False,
            "poll_seconds": {"linkedin": 120, "naukri": 300},
            "source_enabled": {
                "linkedin": True, "naukri": True,
                "instahyre": False, "greenhouse": False,
            },
        }
        previous = {
            "config_version": 8,
            "require_explicit_experience_for_alerts": True,
            "poll_seconds": {"linkedin": 120, "naukri": 300},
            "source_enabled": {
                "linkedin": True, "naukri": True,
                "instahyre": False, "greenhouse": False,
            },
        }

        merged = _merge_config(defaults, previous)

        self.assertEqual(merged["config_version"], 9)
        self.assertFalse(merged["require_explicit_experience_for_alerts"])

    def test_legacy_config_migrates_instahyre_to_opt_in(self):
        defaults = {
            "config_version": 4,
            "source_enabled": {
                "linkedin": True,
                "naukri": True,
                "instahyre": False,
            },
            "poll_seconds": {
                "linkedin": 120,
                "naukri": 600,
                "instahyre": 600,
            },
        }
        legacy = {
            "config_version": 3,
            "source_enabled": {
                "linkedin": True,
                "naukri": True,
                "instahyre": True,
            },
        }
        merged = _merge_config(defaults, legacy)
        self.assertEqual(merged["config_version"], 4)
        self.assertFalse(merged["source_enabled"]["instahyre"])

    def test_config_v6_requires_explicit_experience_for_legacy_runtime(self):
        defaults = {
            "config_version": 6,
            "require_explicit_experience_for_alerts": True,
            "source_enabled": {
                "linkedin": True,
                "naukri": True,
                "instahyre": False,
            },
            "poll_seconds": {
                "linkedin": 60,
                "naukri": 300,
                "instahyre": 600,
            },
        }
        prior_runtime = {
            "config_version": 5,
            "require_explicit_experience_for_alerts": False,
        }

        merged = _merge_config(defaults, prior_runtime)

        self.assertEqual(merged["config_version"], 6)
        self.assertTrue(merged["require_explicit_experience_for_alerts"])

    def test_config_v5_repairs_persisted_source_queries(self):
        defaults = {
            "config_version": 5,
            "linkedin_queries": [
                "software engineer OR software developer",
                "full stack developer OR full stack engineer OR frontend developer OR frontend engineer OR backend developer OR backend engineer",
            ],
            "naukri_queries": ["software engineer", "full stack developer"],
            "source_enabled": {
                "linkedin": True,
                "naukri": True,
                "instahyre": False,
            },
            "poll_seconds": {
                "linkedin": 60,
                "naukri": 300,
                "instahyre": 600,
            },
        }
        prior_runtime = {
            "config_version": 4,
            "linkedin_queries": [
                "software engineer OR software developer",
                "full stack developer OR frontend developer OR backend developer",
            ],
            "naukri_queries": ["software engineer"],
            "source_enabled": {
                "linkedin": True,
                "naukri": True,
                "instahyre": True,
            },
        }
        merged = _merge_config(defaults, prior_runtime)
        self.assertEqual(merged["config_version"], 5)
        self.assertEqual(merged["linkedin_queries"], defaults["linkedin_queries"])
        self.assertEqual(merged["naukri_queries"], defaults["naukri_queries"])
        # V5 repairs source-query drift only; the V4 migration is responsible
        # for forcing legacy Instahyre enablement back to disabled.
        self.assertTrue(merged["source_enabled"]["instahyre"])

    def test_naukri_relay_reads_public_feed_without_a_token(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                updated_at = radar.iso(radar.now() - radar.dt.timedelta(minutes=1))

                class Response:
                    status_code = 200

                    def raise_for_status(self):
                        return None

                    def json(self):
                        return {
                            "updated_at": updated_at,
                            "count": 1,
                            "jobs": [{
                                "id": "n-1",
                                "url": "https://www.naukri.com/job-listings-n-1",
                                "title": "Software Engineer",
                                "company": "Example",
                                "location": "Bengaluru",
                                "posted": "2026-11-07",
                            }],
                        }

                with patch.object(radar.requests, "get", return_value=Response()) as request:
                    jobs = radar.naukri_collect()

                self.assertEqual(len(jobs), 1)
                self.assertEqual(jobs[0]["discovered_at"], updated_at)
                self.assertIsNone(jobs[0]["discovery_latency_seconds"])
                request.assert_called_once()
                args, kwargs = request.call_args
                self.assertEqual(args[0], radar.NAUKRI_RELAY_URL)
                self.assertIsInstance(kwargs["params"]["t"], int)
                self.assertNotIn("Authorization", kwargs["headers"])
                self.assertEqual(kwargs["headers"]["Accept"], "application/json")
                self.assertEqual(kwargs["timeout"], 20)
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    state = conn.execute(
                        "SELECT feed_updated_at, jobs_count FROM source_feed_state WHERE source='naukri'"
                    ).fetchone()
                self.assertEqual(state, (updated_at, 1))
            finally:
                radar.DB_PATH = original_db


    def test_parse_relative_accepts_utc_z_suffix_without_lowercasing_iso_text(self):
        for value in (
            "2026-10-08T10:00:00Z",
            "2026-10-08T10:00:00z",
        ):
            with self.subTest(value=value):
                parsed = radar.parse_relative(value)
                self.assertEqual(radar.iso(parsed), "2026-10-08T10:00:00+00:00")

    def test_greenhouse_collector_uses_first_published_and_does_not_use_updated_at(self):
        class Response:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "jobs": [{
                        "id": 123,
                        "title": "Software Engineer",
                        "absolute_url": "https://boards.greenhouse.io/example/jobs/123",
                        "location": {"name": "Bengaluru, India"},
                        "first_published": "2026-10-08T10:00:00Z",
                        "updated_at": "2026-10-09T10:00:00Z",
                        "content": "<p>Build Python APIs.</p><p>2+ years experience.</p>",
                        "departments": [{"name": "Engineering"}],
                    }]
                }

        config = {
            "greenhouse_boards": [{"token": "example", "company": "Example Labs"}]
        }
        with patch.object(radar.requests, "get", return_value=Response()) as request:
            jobs = radar.greenhouse_collect(config)

        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job["source"], "greenhouse")
        self.assertEqual(job["source_job_id"], "gh-example-123")
        self.assertEqual(job["company"], "Example Labs")
        self.assertEqual(job["location"], "Bengaluru, India")
        self.assertIn("Build Python APIs.", job["description"])
        self.assertIn("Department: Engineering", job["description"])
        self.assertNotIn("<p>", job["description"])
        self.assertEqual(job["source_posted_at"], "2026-10-08T10:00:00+00:00")
        self.assertEqual(job["posted_precision"], "minute")
        self.assertIsNotNone(job["discovery_latency_seconds"])
        self.assertGreaterEqual(job["discovery_latency_seconds"], 0)

        args, kwargs = request.call_args
        self.assertEqual(args[0], "https://boards-api.greenhouse.io/v1/boards/example/jobs")
        self.assertEqual(kwargs["params"], {"content": "true"})
        self.assertNotIn("Authorization", kwargs["headers"])
        self.assertEqual(kwargs["timeout"], 20)

    def test_greenhouse_collector_keeps_posting_time_unknown_if_first_published_missing(self):
        class Response:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "jobs": [{
                        "id": 789,
                        "title": "Backend Engineer",
                        "absolute_url": "https://boards.greenhouse.io/example/jobs/789",
                        "location": {"name": "Remote - India"},
                        "updated_at": "2026-10-09T10:00:00Z",
                        "content": "<p>Build services.</p>",
                    }]
                }

        config = {
            "greenhouse_boards": [{"token": "example", "company": "Example Labs"}]
        }
        with patch.object(radar.requests, "get", return_value=Response()):
            jobs = radar.greenhouse_collect(config)

        self.assertEqual(len(jobs), 1)
        self.assertIsNone(jobs[0]["source_posted_at"])
        self.assertEqual(jobs[0]["posted_precision"], "unknown")
        self.assertIsNone(jobs[0]["discovery_latency_seconds"])

    def test_greenhouse_conditional_poll_preserves_observation_and_baseline(self):
        from contextlib import closing
        from datetime import timedelta

        config = {
            **BASE_CONFIG,
            "notifications_enabled": False,
            "greenhouse_boards": [{"token": "conditional", "company": "Example Labs"}],
        }
        item = {
            "id": 123,
            "title": "Software Engineer",
            "absolute_url": "https://boards.greenhouse.io/conditional/jobs/123",
            "location": {"name": "Bengaluru, Karnataka, India"},
            "content": "<p>Build Python APIs.</p><p>2 years of experience.</p>",
        }
        started = radar.now() - timedelta(minutes=10)
        item["first_published"] = radar.iso(started - timedelta(minutes=1))
        first = Mock(status_code=200, headers={"ETag": 'W/"old"'})
        first.json.return_value = {"jobs": [item]}
        unchanged = Mock(status_code=304)
        unchanged.json.side_effect = AssertionError("304 has no response body")
        changed = Mock(status_code=200, headers={"ETag": 'W/"new"'})
        changed.json.return_value = {"jobs": [
            item, {**item, "id": 456, "absolute_url": "https://boards.greenhouse.io/conditional/jobs/456"},
        ]}
        with (
            TemporaryDirectory(ignore_cleanup_errors=True) as directory,
            patch.object(radar, "source_state", {}),
            patch.dict(radar._greenhouse_snapshots, clear=True),
            patch.object(radar, "DB_PATH", Path(directory) / "jobs.db"),
            patch.object(radar, "_tracked_source_get", side_effect=[first, unchanged, changed]) as request,
            patch.object(radar, "description_to_markdown", wraps=radar.description_to_markdown) as formatter,
        ):
            radar.init_db()
            baseline = {"board_key": "conditional", "baseline_pending": True}
            with patch.object(radar, "now", return_value=started):
                radar.run_source("greenhouse", config, baseline)
            with patch.object(radar, "now", return_value=started + timedelta(minutes=1)):
                radar.run_source("greenhouse", config)
            self.assertEqual(formatter.call_count, 1)
            self.assertNotIn("If-None-Match", request.call_args_list[0].kwargs["headers"])
            self.assertEqual(request.call_args_list[1].kwargs["headers"]["If-None-Match"], 'W/"old"')
            unchanged.json.assert_not_called()
            with closing(radar.connect_sqlite(radar.DB_PATH)) as db:
                self.assertEqual(db.execute(
                    "SELECT first_seen_at, last_seen_at, source_initial_baseline FROM jobs",
                ).fetchone(), (radar.iso(started), radar.iso(started + timedelta(minutes=1)), 1))
                self.assertEqual(db.execute(
                    "SELECT baseline_suppressed FROM notification_ledger",
                ).fetchone(), (1,))
            with patch.object(radar, "now", return_value=started + timedelta(minutes=2)):
                radar.run_source("greenhouse", config)
            with closing(radar.connect_sqlite(radar.DB_PATH)) as db:
                self.assertEqual(db.execute(
                    "SELECT outcome, jobs_seen, new_jobs FROM source_runs ORDER BY id",
                ).fetchall(), [("success", 1, 1), ("success", 1, 0), ("success", 2, 1)])
    def test_greenhouse_alert_freshness_requires_valid_recent_first_published(self):
        from datetime import timedelta

        cases = (
            ("unknown", None, False),
            ("stale", radar.now() - timedelta(hours=73), False),
            ("recent", radar.now() - timedelta(minutes=30), True),
        )
        original_db = radar.DB_PATH
        try:
            for label, posted_at, should_queue in cases:
                with self.subTest(publication_time=label), TemporaryDirectory() as tmp:
                    radar.DB_PATH = Path(tmp) / "jobs.db"
                    radar.init_db()
                    job = normalize_job(
                        "greenhouse",
                        f"gh-freshness-{label}",
                        "Acme",
                        "Software Engineer",
                        "Bengaluru, India",
                        f"https://boards.greenhouse.io/acme/jobs/{label}",
                        posted_at,
                        "minute" if posted_at is not None else "unknown",
                        COMPLETE_ALERT_DESCRIPTION + " Requires 2 years of professional experience.",
                    )
                    self.assertEqual(upsert_jobs([job], BASE_CONFIG), 1)
                    self.assertEqual(
                        radar.refresh_notification_decisions(BASE_CONFIG), 1
                    )
                    with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                        status, reasons = conn.execute(
                            "SELECT status, decision_reason_json FROM notification_ledger"
                        ).fetchone()

                    if should_queue:
                        self.assertEqual(status, "queued")
                    else:
                        self.assertEqual(status, "suppressed")
                        self.assertIn("no matching observation within 72 hour age window", reasons)
        finally:
            radar.DB_PATH = original_db

    def test_greenhouse_malformed_publication_timestamp_is_not_fresh(self):
        original_db = radar.DB_PATH
        try:
            with TemporaryDirectory() as tmp:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                job = normalize_job(
                    "greenhouse", "gh-malformed-date", "Acme", "Software Engineer",
                    "Bengaluru, India", "https://boards.greenhouse.io/acme/jobs/malformed",
                    None, "unknown", "Build Python services. 2 years experience.",
                )
                self.assertEqual(upsert_jobs([job], BASE_CONFIG), 1)
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    conn.execute(
                        "UPDATE jobs SET source_posted_at='not-a-timestamp'"
                    )
                    conn.commit()

                self.assertEqual(
                    radar.refresh_notification_decisions(BASE_CONFIG), 1
                )
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    status, reasons = conn.execute(
                        "SELECT status, decision_reason_json FROM notification_ledger"
                    ).fetchone()
                self.assertEqual(status, "suppressed")
                self.assertIn(
                    "no matching observation within 72 hour age window", reasons
                )
        finally:
            radar.DB_PATH = original_db

    def test_greenhouse_collector_keeps_successful_board_when_another_board_fails(self):
        class Response:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "jobs": [{
                        "id": 456,
                        "title": "Python Developer",
                        "absolute_url": "https://boards.greenhouse.io/good/jobs/456",
                        "location": {"name": "Remote - India"},
                        "content": "<p>Build automation.</p>",
                        "departments": [{"name": "Engineering"}],
                    }]
                }

        def fake_get(url, **kwargs):
            if "/bad/" in url:
                raise radar.requests.HTTPError("404 board not found")
            return Response()

        config = {
            "greenhouse_boards": [
                {"token": "bad", "company": "Bad Board"},
                {"token": "good", "company": "Good Board"},
            ]
        }
        with patch.object(radar.requests, "get", side_effect=fake_get):
            jobs = radar.greenhouse_collect(config)

        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["company"], "Good Board")
        self.assertEqual(jobs[0]["source_job_id"], "gh-good-456")

    def test_greenhouse_collector_fails_when_no_boards_are_configured(self):
        with self.assertRaises(RuntimeError):
            radar.greenhouse_collect({"greenhouse_boards": []})

    def test_config_v7_keeps_greenhouse_source_opt_in_for_existing_runtime(self):
        defaults = {
            "config_version": 7,
            "source_enabled": {
                "linkedin": True,
                "naukri": True,
                "instahyre": False,
                "greenhouse": False,
            },
            "poll_seconds": {
                "linkedin": 60,
                "naukri": 300,
                "instahyre": 600,
                "greenhouse": 900,
            },
        }
        prior_runtime = {
            "config_version": 6,
            "source_enabled": {
                "linkedin": True,
                "naukri": True,
                "instahyre": False,
                "greenhouse": True,
            },
            "poll_seconds": {
                "linkedin": 60,
                "naukri": 300,
                "instahyre": 600,
            },
        }

        merged = _merge_config(defaults, prior_runtime)

        self.assertEqual(merged["config_version"], 7)
        self.assertFalse(merged["source_enabled"]["greenhouse"])
        self.assertEqual(merged["poll_seconds"]["greenhouse"], 900)

    def test_config_validation_rejects_unsafe_greenhouse_board_tokens(self):
        config = {
            **BASE_CONFIG,
            "greenhouse_boards": [{"token": "../private", "company": "Example"}],
        }
        with self.assertRaises(radar.HTTPException):
            radar.validate_config(config)

    def test_naukri_date_precision_does_not_claim_exact_discovery_latency(self):
        class Response:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "updated_at": radar.iso(radar.now() - radar.dt.timedelta(seconds=90)),
                    "jobs": [{
                        "id": "naukri-1",
                        "url": "https://www.naukri.com/job-listings-example",
                        "company": "Example Co",
                        "title": "Software Engineer",
                        "location": "Bengaluru",
                        "posted": "2026-10-08",
                    }],
                }

        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                with patch.object(radar.requests, "get", return_value=Response()):
                    jobs = radar.naukri_collect()
            finally:
                radar.DB_PATH = original_db

        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["posted_precision"], "date")
        self.assertIsNone(jobs[0]["discovery_latency_seconds"])

    def test_naukri_relay_preserves_markdown_and_structured_listing_details(self):
        class Response:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "updated_at": radar.iso(radar.now() - radar.dt.timedelta(seconds=90)),
                    "jobs": [{
                        "id": "nk-051126503145",
                        "url": "https://www.naukri.com/job-listings-example",
                        "company": "Novisync Solutions India",
                        "title": "Python Developer",
                        "location": "Bengaluru, India",
                        "posted": "2026-11-05",
                        "description": "* Build Python APIs.\\n\\n0-2 Yrs",
                        "description_format": "markdown",
                        "source_details": {
                            "role": "Back End Developer",
                            "role_category": "Software Development",
                            "industry_type": "IT Services & Consulting",
                            "department": "Engineering - Software & QA",
                            "employment_type": "Full Time, Permanent",
                            "education": {"ug": ["Any Graduate"], "pg": ["Any Postgraduate"], "ppg": []},
                            "key_skills": ["python", "django", "pandas"],
                        },
                    }],
                }

        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                with patch.object(radar.requests, "get", return_value=Response()):
                    jobs = radar.naukri_collect()
            finally:
                radar.DB_PATH = original_db

        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["description_format"], "markdown")
        self.assertIn("* Build Python APIs.", jobs[0]["description"])
        self.assertEqual(jobs[0]["source_details"]["role"], "Back End Developer")
        self.assertEqual(
            jobs[0]["source_details"]["education"]["ug"],
            ["Any Graduate"],
        )
        self.assertEqual(
            jobs[0]["source_details"]["key_skills"],
            ["python", "django", "pandas"],
        )

    def test_naukri_relay_does_not_retry_public_feed_404(self):
        class Response:
            status_code = 404

            def raise_for_status(self):
                raise radar.requests.HTTPError("404 public relay feed not found")

        with patch.object(radar.requests, "get", return_value=Response()) as request:
            with self.assertRaises(radar.requests.HTTPError):
                radar.naukri_collect()

        request.assert_called_once()

    def test_linkedin_skips_deep_scan_after_fast_lane_rate_limit(self):
        config = {
            "locations": ["Bengaluru, India", "Remote, India"],
            "linkedin_queries": ["software engineer", "automation engineer"],
        }
        original_deep_scan = radar.linkedin_last_deep_scan_at
        original_cursor = radar.linkedin_fast_target_cursor
        original_rate_limit_state = (
            radar.linkedin_last_http_request_monotonic,
            radar.linkedin_rate_limited_until_monotonic,
            radar.linkedin_rate_limit_streak,
            radar.linkedin_rate_limit_generation,
            dict(radar.source_state.get("linkedin", {})),
        )
        calls = []

        def fake_search(query, location, start, fast):
            calls.append((query, location, start, fast))
            if len(calls) == 1:
                response = type("Response", (), {"status_code": 429})()
                error = radar.requests.HTTPError("429 Too Many Requests")
                error.response = response
                raise error
            return []

        try:
            radar.linkedin_last_deep_scan_at = None
            radar.linkedin_fast_target_cursor = 0
            with patch.object(radar, "_linkedin_search_page", side_effect=fake_search):
                radar.linkedin_collect(config)
            self.assertTrue(calls)
            self.assertTrue(all(start == 0 and fast for _, _, start, fast in calls))
        finally:
            radar.linkedin_last_deep_scan_at = original_deep_scan
            radar.linkedin_fast_target_cursor = original_cursor
            (
                radar.linkedin_last_http_request_monotonic,
                radar.linkedin_rate_limited_until_monotonic,
                radar.linkedin_rate_limit_streak,
                radar.linkedin_rate_limit_generation,
                original_linkedin_runtime,
            ) = original_rate_limit_state
            if original_linkedin_runtime:
                radar.source_state["linkedin"] = original_linkedin_runtime
            else:
                radar.source_state.pop("linkedin", None)

    def test_linkedin_fast_scan_uses_broader_recency_window(self):
        params = []
        class Response:
            status_code = 200
            text = """
            <html><body><ul>
              <li>
                <a class="base-card__full-link" href="https://www.linkedin.com/jobs/view/1234567890">Apply</a>
                <h3 class="base-search-card__title">Software Engineer</h3>
                <h4 class="base-search-card__subtitle">Acme</h4>
                <span class="job-search-card__location">Bengaluru, Karnataka, India</span>
                <time>30 minutes ago</time>
              </li>
            </ul></body></html>
            """
        def fake_request(_endpoint, request_params):
            params.append(dict(request_params))
            return Response()
        config = {
            **BASE_CONFIG,
            "linkedin_queries": ["software engineer"],
            "locations": ["Bengaluru, Karnataka, India"],
        }
        with patch.object(radar, "_linkedin_request", side_effect=fake_request):
            radar.linkedin_collect(config)
        self.assertTrue(params)
        self.assertEqual(params[0]["f_TPR"], "r21600")
        self.assertNotIn("f_EA", params[0])

    def test_config_v4_migrates_instahyre_to_disabled(self):
        defaults = {
            "config_version": 4,
            "source_enabled": {
                "linkedin": True,
                "naukri": True,
                "instahyre": False,
            },
            "poll_seconds": {
                "linkedin": 60,
                "naukri": 300,
                "instahyre": 600,
            },
        }
        prior_runtime = {
            "config_version": 3,
            "source_enabled": {
                "linkedin": True,
                "naukri": True,
                "instahyre": True,
            },
        }
        merged = _merge_config(defaults, prior_runtime)
        self.assertEqual(merged["config_version"], 4)
        self.assertFalse(merged["source_enabled"]["instahyre"])

    def test_extracts_experience_range(self):
        self.assertEqual(extract_experience("0-2 years"), (0.0, 2.0))
        self.assertEqual(extract_experience("3 to 8 yrs"), (3.0, 8.0))

    def test_rejects_range_above_configured_maximum(self):
        result = match_details(
            make_job("Software Engineer", "Experience: 2-8 years"),
            BASE_CONFIG,
        )
        self.assertFalse(result["match"])
        self.assertEqual(result["experience_min_years"], 2.0)
        self.assertEqual(result["experience_max_years"], 8.0)

    def test_rejects_minimum_above_candidate(self):
        result = match_details(
            make_job("Software Engineer", "Experience: 3-5 years"),
            BASE_CONFIG,
        )
        self.assertFalse(result["match"])

    def test_skill_matching_is_phrase_aware(self):
        result = match_details(
            make_job("Software Engineer", "Maintain existing services."),
            {**BASE_CONFIG, "skills": ["ai"]},
        )
        self.assertNotIn("skills: ai", result["reasons"])

    def test_skills_must_match_filters_only_when_enabled(self):
        job = make_job("Software Engineer", "Build frontend applications with React.")
        preferences = {**BASE_CONFIG, "target_roles": ["software engineer"], "skills": ["PHP"]}
        ranked = match_details(job, preferences)
        self.assertTrue(ranked["match"])
        self.assertNotIn("none of the selected skills were found", ranked["reasons"])

        strict = match_details(job, {**preferences, "skills_must_match": True})
        self.assertFalse(strict["match"])
        self.assertEqual(strict["score"], 0)
        self.assertIn("none of the selected skills were found", strict["reasons"])

        matching = match_details(job, {**preferences, "skills": ["React"], "skills_must_match": True})
        self.assertTrue(matching["match"])
        self.assertTrue(any(reason.startswith("skills:") for reason in matching["reasons"]))

        no_skills = match_details(job, {**preferences, "skills": [], "skills_must_match": True})
        self.assertFalse(no_skills["match"])
        self.assertIn("none of the selected skills were found", no_skills["reasons"])

    def test_skill_matching_reads_employer_fields_from_collected_and_stored_jobs(self):
        job = make_job("Software Engineer", "Build services with Python.")
        config = {**BASE_CONFIG, "skills": ["Python", "SQL", "sql kafka"]}
        for structured_fields in (
            {"source_details": {"key_skills": ["Python", "SQL", "Kafka"]}},
            {"source_details_json": '{"key_skills":["Python","SQL","Kafka"]}'},
        ):
            result = match_details({**job, **structured_fields}, config)
            self.assertIn("skills: Python, SQL", result["reasons"])

    def test_one_generic_skill_does_not_make_an_unrelated_job_background_relevant(self):
        job = make_job(
            "Generative AI Engineer",
            "Build LLM and RAG systems. SQL is used for data access.",
        )
        preferences = {
            **BASE_CONFIG,
            "target_roles": ["Business & Finance"],
            "skills": ["SQL"],
        }
        result = match_details(job, preferences)
        self.assertFalse(result["relevant"])
        self.assertEqual(result["relevance_reasons"], [])

    def test_multiple_skill_hits_can_make_a_job_relevant_without_a_title_hit(self):
        job = make_job(
            "Operations Analyst",
            "Own financial reporting and financial modeling for the team.",
        )
        preferences = {
            **BASE_CONFIG,
            "target_roles": ["Business & Finance"],
            "skills": ["Financial Reporting", "Financial Modeling"],
        }
        result = match_details(job, preferences)
        self.assertTrue(result["relevant"])
        self.assertEqual(result["relevance_reasons"], [
            "skills: Financial Reporting, Financial Modeling",
        ])

    def test_employer_skill_is_not_misreported_as_title_evidence(self):
        job = make_job(
            "Operations Analyst",
            "Financial reporting and financial modeling. Experience: 2 years.",
        )
        job["source_details"] = {"key_skills": ["Financial Reporting"]}
        signals = [{
            "kind": "skill", "value": "Financial Reporting",
            "category": "Finance & Accounting",
        }]
        patterns = radar._feed_role_category_context(
            radar._JOB_ROLE_CATEGORIES, None, signals, [],
        )
        preferences = {
            **BASE_CONFIG,
            "target_roles": ["Business & Finance"],
            "skills": ["Financial Reporting"],
            "locations": [],
            "_role_categories": radar._JOB_ROLE_CATEGORIES,
            "_role_category_signals": signals,
            "_role_category_overrides": [],
            "_role_category_patterns": patterns,
        }

        relevance = radar._job_profile_relevance_details(
            job, preferences, "Operations Analyst Financial reporting and financial modeling",
        )
        result = match_details(job, preferences)

        self.assertEqual(relevance["role_source"], "category mapping")
        self.assertFalse(result["match"])
        self.assertEqual(result["score"], 51)

    def test_unknown_experience_match_is_alertable_at_configured_threshold(self):
        job = make_job(
            "AI Engineer",
            "We are seeking an AI Engineer to design and build AI systems with Python. "
            "You will work with our engineering team to deliver reliable production services, "
            "collaborate with product partners, and maintain clear technical documentation.",
        )
        result = match_details(job, BASE_CONFIG)
        self.assertTrue(result["match"])
        self.assertGreaterEqual(result["score"], BASE_CONFIG["match_threshold"])
        alert = alertability_details(job, result, BASE_CONFIG)
        self.assertTrue(alert["alertable"])
        self.assertIn("passes match threshold", alert["reasons"][0])

    def test_policy_migration_suppresses_old_gate_backlog_but_keeps_recent_pending(self):
        from datetime import timedelta

        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                old_job = normalize_job(
                    "linkedin", "li-policy-old", "Acme", "AI Engineer",
                    "Bengaluru", "https://linkedin.com/jobs/view/policy-old", None,
                    "unknown", "Build AI systems with Python.",
                )
                recent_job = normalize_job(
                    "linkedin", "li-policy-recent", "Other Acme", "AI Engineer",
                    "Bengaluru, Karnataka, India", "https://linkedin.com/jobs/view/policy-recent", None,
                    "unknown", "Build AI systems with Python.",
                )
                self.assertEqual(upsert_jobs([old_job, recent_job], BASE_CONFIG), 2)

                old_time = radar.iso(radar.now() - timedelta(minutes=20))
                recent_time = radar.iso(radar.now() - timedelta(minutes=5))
                legacy_reason = json.dumps(["explicit experience required for alerts"])
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    old_id = conn.execute(
                        "SELECT canonical_opportunity_id FROM jobs WHERE source_job_id='li-policy-old'"
                    ).fetchone()[0]
                    recent_id = conn.execute(
                        "SELECT canonical_opportunity_id FROM jobs WHERE source_job_id='li-policy-recent'"
                    ).fetchone()[0]
                    conn.execute(
                        "UPDATE job_evaluations SET alertable=0, alertability_reasons_json=? "
                        "WHERE job_id=(SELECT id FROM jobs WHERE source_job_id='li-policy-old')",
                        (legacy_reason,),
                    )
                    conn.execute(
                        "UPDATE job_evaluations SET alertable=0, alertability_reasons_json=? "
                        "WHERE job_id=(SELECT id FROM jobs WHERE source_job_id='li-policy-recent')",
                        (legacy_reason,),
                    )
                    conn.execute(
                        "UPDATE notification_ledger SET status='pending', created_at=?, "
                        "candidate_job_id=NULL, attempt_count=0, sent_at=NULL WHERE canonical_opportunity_id=?",
                        (old_time, old_id),
                    )
                    conn.execute(
                        "UPDATE notification_ledger SET status='pending', created_at=?, "
                        "candidate_job_id=NULL, attempt_count=0, sent_at=NULL WHERE canonical_opportunity_id=?",
                        (recent_time, recent_id),
                    )
                    conn.commit()

                self.assertEqual(
                    radar.suppress_preexisting_unknown_experience_pending_notifications(),
                    1,
                )
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    rows = dict(conn.execute(
                        "SELECT canonical_opportunity_id, status FROM notification_ledger"
                    ).fetchall())
                    reason = conn.execute(
                        "SELECT decision_reason_json FROM notification_ledger WHERE canonical_opportunity_id=?",
                        (old_id,),
                    ).fetchone()[0]
                self.assertEqual(rows[old_id], "suppressed")
                self.assertEqual(rows[recent_id], "pending")
                self.assertIn("avoid a historical Telegram alert burst", reason)
            finally:
                radar.DB_PATH = original_db

    def test_excluded_role_category_is_configurable(self):
        config = {**BASE_CONFIG, "excluded_role_terms": ["quality assurance"]}
        result = match_details(
            make_job("Quality Assurance Automation Engineer", "2 years experience"),
            config,
        )
        self.assertFalse(result["match"])

    def test_linkedin_fast_lane_rotates_one_target_and_covers_all_locations(self):
        original_state = radar.source_state
        original_deep = radar.linkedin_last_deep_scan_at
        original_cursor = radar.linkedin_fast_target_cursor
        radar.source_state = {}
        radar.linkedin_fast_target_cursor = 0
        radar.linkedin_last_deep_scan_at = radar.iso(radar.now())
        config = {
            **BASE_CONFIG,
            "linkedin_queries": ["ai engineer"],
            "locations": [
                "Bengaluru, Karnataka, India",
                "Gurugram, Haryana, India",
                "Delhi, India",
                "Remote, India",
            ],
        }
        calls = []

        class Response:
            status_code = 200
            text = """
            <html><body><ul>
              <li>
                <a class="base-card__full-link" href="https://www.linkedin.com/jobs/view/1234567890">Apply</a>
                <h3 class="base-search-card__title">AI Engineer</h3>
                <h4 class="base-search-card__subtitle">Acme</h4>
                <span class="job-search-card__location">Bengaluru, Karnataka, India</span>
                <time>1 minute ago</time>
                <span>2 years experience</span>
              </li>
            </ul></body></html>
            """

        def fake_request(_endpoint, params):
            calls.append((params["location"], params["start"]))
            return Response()

        expected = sorted([
            ("Bengaluru, Karnataka, India", 0),
            ("Gurugram, Haryana, India", 0),
            ("Delhi, India", 0),
            ("Remote, India", 0),
        ])
        try:
            # Isolate the global rate-limit mechanism and verify the cursor
            # advances one target per scheduled scan.
            with patch.object(radar, "_linkedin_cooldown_remaining", return_value=0), patch.object(
                radar, "_linkedin_request", side_effect=fake_request
            ):
                cycles = []
                for _ in range(len(expected)):
                    calls.clear()
                    radar.linkedin_collect(config)
                    cycles.append(sorted(calls))

            self.assertTrue(all(len(cycle) == 1 for cycle in cycles))
            self.assertEqual(cycles[0], [("Bengaluru, Karnataka, India", 0)])
            self.assertEqual(set(target for cycle in cycles for target in cycle), set(expected))
        finally:
            radar.source_state = original_state
            radar.linkedin_last_deep_scan_at = original_deep
            radar.linkedin_fast_target_cursor = original_cursor


    def test_linkedin_uses_first_pages_after_cooldown_and_resumes_deep_scans(self):
        config = {"linkedin_queries": ["software engineer"], "locations": ["India"]}
        last_limit = radar.time.monotonic() - radar.LINKEDIN_RATE_LIMIT_MAX_COOLDOWN_SECONDS
        with (
            patch.object(radar, "linkedin_rate_limited_until_monotonic", 0),
            patch.object(radar, "linkedin_rate_limit_streak", 7),
            patch.object(radar, "linkedin_last_rate_limit_monotonic", last_limit),
            patch.object(radar, "linkedin_last_deep_scan_at", None),
            patch.object(radar, "linkedin_fast_target_cursor", 0),
            patch.object(radar, "_linkedin_search_page", return_value=[]) as search,
        ):
            radar.linkedin_collect(config)
            search.assert_called_once_with("software engineer", "India", 0, True)
            self.assertIsNone(radar.linkedin_last_deep_scan_at)
            search.reset_mock()
            radar.linkedin_last_rate_limit_monotonic -= radar.LINKEDIN_RATE_LIMIT_STREAK_RESET_SECONDS
            radar.linkedin_collect(config)
            self.assertEqual([call.args[2] for call in search.call_args_list], [0, 10])

    def test_linkedin_fast_lane_and_periodic_deep_scan(self):
        original_state = radar.source_state
        radar.source_state = {}
        config = {
            **BASE_CONFIG,
            "linkedin_queries": ["ai engineer"],
            "locations": ["Bengaluru, Karnataka, India"],
        }
        calls = []
        params_seen = []

        class Response:
            status_code = 200
            text = """
            <html><body><ul>
              <li>
                <a class="base-card__full-link" href="https://www.linkedin.com/jobs/view/1234567890">Apply</a>
                <h3 class="base-search-card__title">AI Engineer</h3>
                <h4 class="base-search-card__subtitle">Acme</h4>
                <span class="job-search-card__location">Bengaluru, Karnataka, India</span>
                <time>1 minute ago</time>
                <span>2 years experience</span>
              </li>
            </ul></body></html>
            """

        def fake_request(_endpoint, params):
            calls.append(params["start"])
            params_seen.append(dict(params))
            return Response()

        try:
            # Keep this collector test hermetic: parsed LinkedIn cards are marked
            # for JD enrichment, which must not make real network requests here.
            with patch.object(radar, "_linkedin_request", side_effect=fake_request), patch.object(
                radar,
                "enrich_linkedin_job",
                side_effect=lambda job: {**job, "needs_jd_enrichment": False},
            ):
                first = radar.linkedin_collect(config)
                first_starts = sorted(calls)
                calls.clear()
                second = radar.linkedin_collect(config)
                second_starts = sorted(calls)

            self.assertEqual(len(first), 1)
            self.assertEqual(first_starts, [0, 10])
            fast = next(p for p in params_seen if p["start"] == 0)
            deep = next(p for p in params_seen if p["start"] == 10)
            self.assertEqual(fast["f_TPR"], radar.LINKEDIN_FAST_TPR)
            self.assertNotIn("f_EA", fast)
            self.assertEqual(deep["f_TPR"], radar.LINKEDIN_DEEP_TPR)
            self.assertNotIn("f_EA", deep)
            self.assertEqual(len(second), 1)
            self.assertEqual(second_starts, [0])
        finally:
            radar.source_state = original_state



    def test_jd_experience_prefers_total_requirement_over_earlier_skill_years(self):
        jd = (
            "3+ years of Python experience. "
            "1+ years of AWS experience. "
            "5+ years of total professional experience required."
        )
        self.assertEqual(radar.extract_jd_experience(jd), (5.0, None))

    def test_shadow_requires_strong_experience_evidence_before_skipping_gemini(self):
        self.assertFalse(radar._experience_is_reliably_known_for_shadow({
            "source": "naukri",
            "description": "5+ years of software development experience with Python.",
        }))
        self.assertFalse(radar._experience_is_reliably_known_for_shadow({
            "source": "ashby",
            "description": "3+ years of Python experience.",
        }))
        self.assertTrue(radar._experience_is_reliably_known_for_shadow({
            "source": "greenhouse",
            "description": "5+ years of overall professional experience required.",
        }))
        self.assertTrue(radar._experience_is_reliably_known_for_shadow({
            "source": "linkedin",
            "description": "Experience: 4-6 years",
        }))

    def test_jd_experience_extraction_handles_overall_experience_range(self):
        jd = """
        What You Need to Succeed:
        5 to 7 years of overall software engineering experience.
        Minimum Bachelor's degree.
        """
        self.assertEqual(
            radar.extract_jd_experience(jd),
            (5.0, 7.0),
        )

    def test_linkedin_structured_experience_metadata_outside_description_is_captured(self):
        job = radar.normalize_job(
            "linkedin",
            "li-cloud-ai-experience-band",
            "Cvali",
            "Cloud & AI Engineer",
            "Bengaluru, Karnataka, India",
            "https://www.linkedin.com/jobs/view/cloud-ai-engineer-at-cvali-4475684372",
            None,
            "unknown",
            "Cloud & AI Engineer Cvali Bengaluru",
        )

        class Response:
            status_code = 200
            text = """
            <html><body>
              <div class="job-details-jobs-unified-top-card__job-insight">
                <span>Experience: 4.00-6.00 Years</span>
              </div>
              <div class="description__text">
                Build cloud AI services using Python and deep learning.
              </div>
            </body></html>
            """

        with patch.object(radar, "_linkedin_http_get", return_value=Response()):
            enriched = radar.enrich_linkedin_job(job)

        self.assertEqual(enriched["jd_experience_min_years"], 4.0)
        self.assertEqual(enriched["jd_experience_max_years"], 6.0)
        result = match_details(enriched, BASE_CONFIG)
        self.assertFalse(result["match"])
        self.assertIn("experience minimum 4 exceeds candidate 2 years", result["reasons"][0])

    def test_linkedin_generic_experience_snippet_does_not_skip_jd_enrichment(self):
        original_deep_scan = radar.linkedin_last_deep_scan_at
        original_cursor = radar.linkedin_fast_target_cursor
        try:
            radar.linkedin_last_deep_scan_at = radar.iso(radar.now())
            radar.linkedin_fast_target_cursor = 0
            job = radar.normalize_job(
                "linkedin",
                "li-generic-experience-snippet",
                "Cvali",
                "Cloud & AI Engineer",
                "Bengaluru, Karnataka, India",
                "https://www.linkedin.com/jobs/view/cloud-ai-engineer-1234567890",
                None,
                "unknown",
                "Cloud & AI Engineer Cvali. 2 years experience building AI services.",
            )
            job["needs_jd_enrichment"] = True
            enriched_ids = []

            def fake_enrich(candidate):
                enriched_ids.append(candidate["source_job_id"])
                candidate["jd_experience_min_years"] = 4.0
                candidate["jd_experience_max_years"] = 6.0
                candidate.pop("needs_jd_enrichment", None)
                return candidate

            config = {
                **BASE_CONFIG,
                "linkedin_queries": ["ai engineer"],
                "locations": ["Bengaluru, Karnataka, India"],
            }
            with (
                patch.object(radar, "_linkedin_cooldown_remaining", return_value=0),
                patch.object(radar, "_linkedin_search_page", return_value=[job]),
                patch.object(radar, "enrich_linkedin_job", side_effect=fake_enrich),
            ):
                result = radar.linkedin_collect(config)

            self.assertEqual(enriched_ids, ["li-generic-experience-snippet"])
            self.assertEqual(result[0]["jd_experience_min_years"], 4.0)
            self.assertEqual(result[0]["jd_experience_max_years"], 6.0)
        finally:
            radar.linkedin_last_deep_scan_at = original_deep_scan
            radar.linkedin_fast_target_cursor = original_cursor


    def test_linkedin_detail_prefers_experience_bearing_candidate(self):
        class Response:
            status_code = 200
            text = """
            <html>
              <head>
                <script type="application/ld+json">
                {
                  "@context": "https://schema.org",
                  "@type": "JobPosting",
                  "description": "5 to 7 years of overall software engineering experience."
                }
                </script>
              </head>
              <body>
                <div class="description__text">Build great products.</div>
              </body>
            </html>
            """

        with patch.object(radar.requests, "get", return_value=Response()):
            detail = radar._linkedin_job_description(
                "https://www.linkedin.com/jobs/view/full-stack-developer-4477150767"
            )

        self.assertIn(
            "5 to 7 years of overall software engineering experience",
            detail,
        )

    def test_linkedin_detail_keeps_full_description_when_only_summary_mentions_experience(self):
        class Response:
            status_code = 200
            text = """
            <html>
              <head>
                <meta name="description" content="A great role with experience in cloud services." />
              </head>
              <body>
                <div class="jobs-description__content">
                  <h2>About the job</h2>
                  <p>Join the Compute Web Team to build scalable APIs and services.</p>
                  <p>Research, propose, and integrate open-source projects for customers.</p>
                </div>
              </body>
            </html>
            """

        with patch.object(radar.requests, "get", return_value=Response()):
            detail = radar._linkedin_job_description(
                "https://www.linkedin.com/jobs/view/software-engineer-4477150767"
            )

        self.assertIn("Join the Compute Web Team", detail)
        self.assertIn("build scalable APIs and services", detail)
        self.assertNotEqual(detail, "A great role with experience in cloud services.")

    def test_linkedin_detail_rejects_non_linkedin_job_urls(self):
        with patch.object(radar.requests, "get") as fetch:
            detail = radar._linkedin_job_description(
                "https://127.0.0.1/admin/jobs/view/4477150767"
            )

        self.assertEqual(detail, "")
        fetch.assert_not_called()

    def test_linkedin_detail_accepts_regional_linkedin_job_urls(self):
        class Response:
            status_code = 200
            text = """
            <html><body>
              <div class="show-more-less-html__markup">
                Build and maintain software services for customers.
              </div>
            </body></html>
            """

        with patch.object(radar, "_linkedin_http_get", return_value=Response()) as fetch:
            detail = radar._linkedin_job_description(
                "https://in.linkedin.com/jobs/view/software-engineer-1234567890/"
            )

        self.assertIn("Build and maintain software services", detail)
        self.assertEqual(
            fetch.call_args.args[0],
            "https://in.linkedin.com/jobs/view/software-engineer-1234567890/",
        )

    def test_opening_linkedin_listing_hydrates_and_caches_full_description(self):
        with TemporaryDirectory() as directory, patch.object(
            radar, "DB_PATH", Path(directory) / "jobs.db",
        ), patch.object(
            radar, "get_config", return_value=BASE_CONFIG,
        ), patch.object(
            radar, "_linkedin_job_description",
            return_value="Join the Compute Web Team to build scalable APIs and services.",
        ) as fetch_detail:
            radar.init_db()
            listing = normalize_job(
                "linkedin", "li-open-detail", "Akamai", "Software Engineer",
                "Bengaluru, Karnataka, India",
                "https://www.linkedin.com/jobs/view/software-engineer-4477150767",
                None, "minute", "Software Engineer Akamai Bengaluru Actively Hiring",
            )
            radar.upsert_jobs([listing], BASE_CONFIG)
            with radar.connect_sqlite(radar.DB_PATH) as conn:
                conn.row_factory = sqlite3.Row
                stored = dict(conn.execute("SELECT * FROM jobs WHERE source_job_id=?", ("li-open-detail",)).fetchone())

            self.assertTrue(radar._hydrate_linkedin_detail_for_response(stored, 1, {}))
            self.assertIn("Join the Compute Web Team", stored["description"])
            self.assertFalse(radar._hydrate_linkedin_detail_for_response(stored, 1, {}))
            self.assertEqual(fetch_detail.call_count, 1)

            with radar.connect_sqlite(radar.DB_PATH) as conn:
                saved = conn.execute("SELECT description FROM jobs WHERE source_job_id=?", ("li-open-detail",)).fetchone()[0]
            self.assertIn("Join the Compute Web Team", saved)

    def test_role_hover_examples_use_the_same_classifier_as_job_feed(self):
        with TemporaryDirectory() as directory, patch.object(
            radar, "DB_PATH", Path(directory) / "jobs.db",
        ):
            radar.init_db()
            radar.profile_taxonomy.init_schema(
                radar.DB_PATH, radar._JOB_ROLE_CATEGORIES, radar.resume_parser.SKILLS,
            )
            radar.upsert_jobs([
                normalize_job("linkedin", "li-frontend-example", "Acme", "Frontend Developer", "Bengaluru", "https://example.com/frontend", None, "date", "React UI work"),
                normalize_job("linkedin", "li-mechanical-example", "Acme", "Mechanical Engineer", "Bengaluru", "https://example.com/mechanical", None, "date", "Design machinery"),
            ], BASE_CONFIG)

            examples = radar._recent_role_title_examples("Frontend")

        self.assertIn("Frontend Developer", examples)
        self.assertNotIn("Mechanical Engineer", examples)

    def test_linkedin_enrichment_captures_overall_experience_range(self):
        job = normalize_job(
            "linkedin",
            "li-blueoptima",
            "BlueOptima",
            "Full Stack Developer",
            "Bengaluru, Karnataka, India",
            "https://www.linkedin.com/jobs/view/full-stack-developer-4477150767",
            None,
            "minute",
            "Full Stack Developer BlueOptima Bengaluru",
        )

        class Response:
            status_code = 200
            text = """
            <html><body>
            <div class="description__text">
              Responsibilities and qualifications.
              5 to 7 years of overall software engineering experience.
              At least 2 years of web UI development experience.
            </div>
            </body></html>
            """

        with patch.object(radar.requests, "get", return_value=Response()):
            enriched = radar.enrich_linkedin_job(job)

        self.assertEqual(enriched["jd_experience_min_years"], 5.0)
        self.assertEqual(enriched["jd_experience_max_years"], 7.0)
        self.assertIn(
            "5 to 7 years of overall software engineering experience",
            enriched["description"],
        )

    def test_linkedin_reuses_verified_detail_until_it_expires(self):
        job = normalize_job(
            "linkedin", "12345678", "Acme", "Engineer", "Bengaluru",
            "https://www.linkedin.com/jobs/view/12345678", None, "unknown", "Listing text",
        )
        with TemporaryDirectory(ignore_cleanup_errors=True) as directory, patch.object(
            radar, "DB_PATH", Path(directory) / "linkedin-cache.db",
        ), patch.object(
            radar, "_linkedin_job_description", return_value="Requires 2+ years of experience.",
        ) as fetch_detail:
            radar.init_db()
            first = radar.enrich_linkedin_job(dict(job))
            radar.upsert_jobs([first], BASE_CONFIG)
            repeated = radar.enrich_linkedin_job({**job, "description": "Updated snippet"})
            self.assertEqual(fetch_detail.call_count, 1)
            self.assertEqual(repeated["description"], "Requires 2+ years of experience.")
            expires = radar.now() + radar.dt.timedelta(hours=radar.LINKEDIN_DETAIL_REFRESH_HOURS + 1)
            with patch.object(radar, "now", return_value=expires):
                radar.enrich_linkedin_job(dict(job))
            self.assertEqual(fetch_detail.call_count, 2)

    def test_jobs_search_runs_before_limit_and_is_case_insensitive(self):
        from datetime import timedelta

        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                admin = self._create_direct_api_admin()
                day_start = radar.current_day_start_utc()

                older_match = normalize_job(
                    "naukri",
                    "nk-novisync-older",
                    "Novisync Solutions India",
                    "Python Developer",
                    "Bengaluru, India",
                    "https://example.com/novisync-python",
                    None,
                    "unknown",
                    "Build Python services.",
                )
                newer_nonmatch = normalize_job(
                    "naukri",
                    "nk-other-newer",
                    "Another Company",
                    "Software Engineer",
                    "Bengaluru, India",
                    "https://example.com/another-role",
                    None,
                    "unknown",
                    "Build backend services.",
                )
                # The match is from the previous India-local calendar day,
                # but remains inside the dashboard's advertised 72-hour window.
                older_match["discovered_at"] = radar.iso(
                    day_start - timedelta(hours=4)
                )
                newer_nonmatch["discovered_at"] = radar.iso(
                    day_start + timedelta(minutes=20)
                )

                self.assertEqual(
                    upsert_jobs([older_match, newer_nonmatch], BASE_CONFIG),
                    2,
                )

                result = radar.jobs(
                    minutes=4320,
                    limit=1,
                    q="NOVISYNC",
                    user=admin,
                )

                self.assertEqual(len(result["jobs"]), 1)
                self.assertEqual(
                    result["jobs"][0]["source_job_id"],
                    "nk-novisync-older",
                )

                description_result = radar.jobs(
                    minutes=4320,
                    limit=10,
                    q="backend services",
                    user=admin,
                )
                self.assertEqual(
                    [item["source_job_id"] for item in description_result["jobs"]],
                    ["nk-other-newer"],
                )
            finally:
                radar.DB_PATH = original_db

    def test_member_without_preferences_does_not_get_unfiltered_jobs(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                member = auth.create_user(
                    radar.DB_PATH, "empty-preferences@example.invalid", "temporary-member-password"
                )
                jobs = [
                    normalize_job(
                        "instahyre", "empty-pref-new", "New Co", "Backend Engineer",
                        "Bengaluru", "https://example.com/new", None, "unknown", "Python APIs",
                    ),
                    normalize_job(
                        "linkedin", "empty-pref-old", "Old Co", "Frontend Engineer",
                        "Remote", "https://example.com/old", None, "unknown", "React UI",
                    ),
                ]
                jobs[0]["discovered_at"] = radar.iso(radar.now())
                jobs[1]["discovered_at"] = radar.iso(radar.now() - radar.dt.timedelta(hours=100))
                self.assertEqual(upsert_jobs(jobs, BASE_CONFIG), 2)

                result = radar.jobs(minutes=10080, max_age_hours=None, status="all", limit=10, user=member)
                self.assertEqual(result["pagination"]["total"], 0)
                self.assertEqual(result["jobs"], [])
            finally:
                radar.DB_PATH = original_db

    def test_jobs_search_treats_like_wildcards_as_literal_text(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                admin = self._create_direct_api_admin()
                literal_percent = normalize_job(
                    "naukri",
                    "nk-percent-literal",
                    "100% Labs",
                    "Python Developer",
                    "Bengaluru, India",
                    "https://example.com/100-percent",
                    None,
                    "unknown",
                    "Build Python services.",
                )
                no_percent = normalize_job(
                    "naukri",
                    "nk-percent-plain",
                    "1000 Labs",
                    "Python Developer",
                    "Bengaluru, India",
                    "https://example.com/1000",
                    None,
                    "unknown",
                    "Build Python services.",
                )
                self.assertEqual(
                    upsert_jobs([literal_percent, no_percent], BASE_CONFIG),
                    2,
                )

                result = radar.jobs(
                    minutes=4320,
                    limit=10,
                    q="100%",
                    user=admin,
                )
                self.assertEqual(
                    [item["source_job_id"] for item in result["jobs"]],
                    ["nk-percent-literal"],
                )
            finally:
                radar.DB_PATH = original_db

    def test_jobs_preserve_markdown_and_naukri_source_details(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                admin = self._create_direct_api_admin()
                source_details = {
                    "role": "Back End Developer",
                    "role_category": "Software Development",
                    "industry_type": "IT Services & Consulting",
                    "department": "Engineering - Software & QA",
                    "employment_type": "Full Time, Permanent",
                    "education": {
                        "ug": ["Any Graduate"],
                        "pg": ["Any Postgraduate"],
                    },
                    "key_skills": ["python", "django", "pandas"],
                }
                job = normalize_job(
                    "naukri",
                    "nk-rich-description-1",
                    "Example Company",
                    "Python Developer",
                    "Bengaluru, India",
                    "https://example.com/rich-description",
                    None,
                    "unknown",
                    "### Job Description\\n\\n* Build Python APIs.",
                    description_format="markdown",
                    source_details=source_details,
                )
                self.assertEqual(upsert_jobs([job], BASE_CONFIG), 1)

                with patch.object(radar, "get_config", return_value=BASE_CONFIG):
                    result = radar.jobs(minutes=10080, limit=10, q="pandas", user=admin)

                item = next(
                    entry for entry in result["jobs"]
                    if entry["source_job_id"] == "nk-rich-description-1"
                )
                self.assertEqual(item["description_format"], "markdown")
                self.assertEqual(
                    item["source_details"]["key_skills"],
                    ["python", "django", "pandas"],
                )
                self.assertEqual(
                    item["source_details"]["key_skills_source"],
                    "source_and_job_description",
                )
                for key, value in source_details.items():
                    self.assertEqual(item["source_details"][key], value)

                # A later legacy/plain relay record must not downgrade an
                # already enriched Markdown description or erase metadata.
                older_payload = normalize_job(
                    "naukri",
                    "nk-rich-description-1",
                    "Example Company",
                    "Python Developer",
                    "Bengaluru, India",
                    "https://example.com/rich-description",
                    None,
                    "unknown",
                    "A longer plain text description that should not replace the structured Markdown body.",
                )
                self.assertEqual(upsert_jobs([older_payload], BASE_CONFIG), 0)

                with patch.object(radar, "get_config", return_value=BASE_CONFIG):
                    result_after = radar.jobs(minutes=10080, limit=10, q="pandas", user=admin)
                item_after = next(
                    entry for entry in result_after["jobs"]
                    if entry["source_job_id"] == "nk-rich-description-1"
                )
                self.assertEqual(item_after["description_format"], "markdown")
                self.assertEqual(item_after["description"], job["description"])
                self.assertEqual(
                    item_after["source_details"]["key_skills"],
                    ["python", "django", "pandas"],
                )
                for key, value in source_details.items():
                    self.assertEqual(item_after["source_details"][key], value)
            finally:
                radar.DB_PATH = original_db

    def test_jobs_today_only_filters_before_ist_midnight(self):
        from datetime import timedelta

        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                admin = self._create_direct_api_admin()
                day_start = radar.current_day_start_utc()

                old_job = normalize_job(
                    "linkedin",
                    "li-old-day",
                    "Acme",
                    "Software Engineer",
                    "Bengaluru",
                    "https://linkedin.com/jobs/view/old-day",
                    day_start - timedelta(minutes=30),
                    "minute",
                    "2 years experience",
                )
                new_job = normalize_job(
                    "linkedin",
                    "li-new-day",
                    "Acme",
                    "Software Engineer",
                    "Bengaluru",
                    "https://linkedin.com/jobs/view/new-day",
                    day_start + timedelta(minutes=30),
                    "minute",
                    "2 years experience",
                )

                # The daily lifecycle is based on discovery time, not source
                # posting time. Move discoveries across the IST-midnight cut.
                old_job["discovered_at"] = radar.iso(
                    day_start - timedelta(minutes=30)
                )
                new_job["discovered_at"] = radar.iso(
                    day_start + timedelta(minutes=30)
                )

                config = {
                    **BASE_CONFIG,
                    "require_explicit_experience_for_alerts": False,
                }

                self.assertEqual(
                    upsert_jobs([old_job, new_job], config),
                    2,
                )

                result = radar.jobs(today_only=True, limit=100, user=admin)
                ids = {row["source_job_id"] for row in result["jobs"]}

                self.assertNotIn("li-old-day", ids)
                self.assertIn("li-new-day", ids)

                opportunity_result = radar.opportunities(
                    today_only=True,
                    limit=100,
                )
                representative_ids = {
                    row["representative_job_id"]
                    for row in opportunity_result["opportunities"]
                }

                self.assertNotIn(1, representative_ids)
                self.assertIn(2, representative_ids)
            finally:
                radar.DB_PATH = original_db



    def test_canonical_evaluation_ledger_and_dashboard_api_stay_consistent_when_delivery_disabled(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                admin = self._create_direct_api_admin()
                config = {
                    **BASE_CONFIG,
                    "notifications_enabled": False,
                    "require_explicit_experience_for_alerts": False,
                }
                job = normalize_job(
                    "naukri",
                    "naukri-consistency-1",
                    "Acme Technologies",
                    "Software Engineer",
                    "Bengaluru, Karnataka, India",
                    "https://example.test/jobs/consistency-1",
                    None,
                    "unknown",
                    "Build Python services. 2 years experience.",
                )

                self.assertEqual(upsert_jobs([job], config), 1)
                self.assertEqual(radar.refresh_notification_decisions(config), 1)

                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    conn.row_factory = sqlite3.Row
                    persisted = conn.execute(
                        """
                        SELECT j.id, j.canonical_opportunity_id,
                               e.match, e.score, e.reasons_json,
                               e.experience_min_years, e.experience_max_years,
                               nl.status, nl.candidate_job_id,
                               nl.decision_reason_json
                        FROM jobs j
                        JOIN job_evaluations e ON e.job_id=j.id
                        JOIN notification_ledger nl
                          ON nl.canonical_opportunity_id=j.canonical_opportunity_id
                        WHERE j.source='naukri'
                          AND j.source_job_id='naukri-consistency-1'
                        """
                    ).fetchone()

                self.assertIsNotNone(persisted)
                opportunity_id = persisted["canonical_opportunity_id"]
                api_job = next(
                    item for item in radar.jobs(minutes=10080, limit=500, user=admin)["jobs"]
                    if item["source_job_id"] == "naukri-consistency-1"
                )
                api_opportunity = next(
                    item for item in radar.opportunities(minutes=10080, limit=500)["opportunities"]
                    if item["id"] == opportunity_id
                )
                detail = radar.opportunity_detail(opportunity_id)
                queue = radar.notification_queue(limit=500)["notifications"]

                expected_match_reasons = json.loads(persisted["reasons_json"])
                expected_decision_reasons = json.loads(persisted["decision_reason_json"])

                self.assertTrue(bool(persisted["match"]))
                self.assertEqual(api_job["canonical_opportunity_id"], opportunity_id)
                self.assertTrue(api_job["likely_match"])
                self.assertEqual(api_job["match_score"], persisted["score"])
                self.assertEqual(api_job["match_reasons"], expected_match_reasons)
                self.assertEqual(
                    api_job["experience_min_years"],
                    persisted["experience_min_years"],
                )
                self.assertEqual(
                    api_job["experience_max_years"],
                    persisted["experience_max_years"],
                )
                self.assertEqual(persisted["status"], "pending")
                self.assertIsNone(persisted["candidate_job_id"])
                self.assertEqual(api_job["notification_status"], "pending")
                self.assertEqual(
                    api_job["notification_decision_reasons"],
                    expected_decision_reasons,
                )
                self.assertTrue(any(
                    "notifications disabled" in reason.lower()
                    for reason in expected_decision_reasons
                ))
                self.assertEqual(api_opportunity["id"], opportunity_id)
                self.assertEqual(api_opportunity["observation_count"], 1)
                self.assertEqual(detail["opportunity"]["id"], opportunity_id)
                self.assertEqual(len(detail["observations"]), 1)
                self.assertEqual(
                    detail["observations"][0]["source_job_id"],
                    "naukri-consistency-1",
                )
                self.assertFalse(any(
                    item["canonical_opportunity_id"] == opportunity_id
                    for item in queue
                ))
            finally:
                radar.DB_PATH = original_db




class DedupeCandidatesSourceCoverageTests(unittest.TestCase):
    def test_dedupe_candidates_includes_ashby_from_collector_registry(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    conn.execute("""
                        CREATE TABLE jobs (
                            id INTEGER PRIMARY KEY,
                            source TEXT NOT NULL,
                            source_job_id TEXT,
                            company TEXT,
                            title TEXT,
                            location TEXT,
                            url TEXT,
                            description TEXT
                        )
                    """)
                    conn.executemany(
                        "INSERT INTO jobs "
                        "(id, source, source_job_id, company, title, location, url, description) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        [
                            (1, "linkedin", "li-1", "Acme", "Software Engineer",
                             "Bengaluru", "https://example.com/jobs/1", "Python"),
                            (2, "ashby", "ashby-openai-1", "Acme", "Software Engineer",
                             "Bengaluru", "https://example.com/jobs/2", "Python"),
                        ],
                    )
                payload = radar.dedupe_candidates()
                self.assertEqual(payload["jobs_considered"], 2)
                self.assertTrue(any(
                    {item["source_a"], item["source_b"]} == {"linkedin", "ashby"}
                    for item in payload["candidates"]
                ))
            finally:
                radar.DB_PATH = original_db


class SourceRequestMetricsTests(unittest.TestCase):
    def test_tracked_requests_count_statuses_retries_exceptions_and_logical_work(self):
        responses = [
            type("Response", (), {"status_code": 503})(),
            type("Response", (), {"status_code": 200})(),
        ]
        original_metrics = dict(radar.active_source_metrics)
        try:
            with patch.object(
                radar.requests,
                "get",
                side_effect=[*responses, radar.requests.ConnectionError("private-value")],
            ):
                radar._begin_source_run_metrics("test-source")
                radar._tracked_source_get(
                    "test-source", "https://example.test/feed", params={"token": "private-value"}
                )
                radar._tracked_source_get(
                    "test-source", "https://example.test/feed", retry_attempt=True
                )
                with self.assertRaises(radar.requests.ConnectionError):
                    radar._tracked_source_get(
                        "test-source", "https://example.test/detail", retry_attempt=True
                    )
                radar._record_source_page("test-source", True)
                radar._record_source_page("test-source", False)
                radar._record_source_board("test-source", True)
                metrics = radar._finish_source_run_metrics("test-source")

            self.assertEqual(metrics["requests_attempted"], 3)
            self.assertEqual(metrics["responses_received"], 2)
            self.assertEqual(metrics["request_exceptions"], 1)
            self.assertEqual(metrics["http_2xx"], 1)
            self.assertEqual(metrics["http_5xx"], 1)
            self.assertEqual(metrics["retry_attempts"], 2)
            self.assertEqual(metrics["http_status_counts"], {"503": 1, "200": 1})
            self.assertGreaterEqual(metrics["request_duration_ms_total"], 0.0)
            self.assertGreaterEqual(metrics["request_duration_ms_max"], metrics["request_duration_ms_min"])
            self.assertEqual(sum(metrics["request_latency_buckets"].values()), 3)
            self.assertEqual(metrics["request_latency_buckets"]["lt_100ms"], 3)
            self.assertEqual((metrics["pages_attempted"], metrics["pages_succeeded"], metrics["pages_failed"]), (2, 1, 1))
            self.assertEqual((metrics["boards_attempted"], metrics["boards_succeeded"], metrics["boards_failed"]), (1, 1, 0))
            self.assertNotIn("private-value", repr(metrics))
        finally:
            radar.active_source_metrics.clear()
            radar.active_source_metrics.update(original_metrics)

    def test_record_run_persists_request_metrics_and_source_status_aggregates_24h(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                finished = radar.now()
                metrics = {
                    **{field: 0 for field in radar.SOURCE_METRIC_FIELDS},
                    "requests_attempted": 4,
                    "responses_received": 4,
                    "http_2xx": 3,
                    "http_4xx": 1,
                    "http_429": 1,
                    "retry_attempts": 1,
                    "request_duration_ms_total": 125.5,
                    "request_duration_ms_min": 10.0,
                    "request_duration_ms_max": 75.0,
                    "collector_duration_ms": 900.0,
                    "shadow_duration_ms": 50.0,
                    "upsert_duration_ms": 200.0,
                    "evaluation_duration_ms": 80.0,
                    "notification_duration_ms": 20.0,
                    "pages_attempted": 2,
                    "pages_succeeded": 2,
                    "boards_attempted": 1,
                    "boards_succeeded": 1,
                    "http_status_counts": {"200": 3, "429": 1},
                    "request_latency_buckets": {
                        "lt_100ms": 2, "100_500ms": 1, "500_1000ms": 0,
                        "1_5s": 0, "5_15s": 0, "15_30s": 0, "gte_30s": 1,
                    },
                }
                radar.record_run(
                    "linkedin", finished - radar.dt.timedelta(seconds=2), finished,
                    jobs_seen=25, new_jobs=4, request_metrics=metrics,
                )
                with (
                    patch.object(radar, "get_config", return_value={"source_enabled": {"linkedin": True}}),
                    patch.object(radar, "source_state", {}),
                ):
                    payload = radar.source_status()
                linkedin = next(item for item in payload["sources"] if item["source"] == "linkedin")
                self.assertEqual(linkedin["last_request_metrics"]["requests_attempted"], 4)
                self.assertEqual(linkedin["last_request_metrics"]["http_status_counts"], {"200": 3, "429": 1})
                self.assertEqual(linkedin["last_request_metrics"]["request_duration_ms_min"], 10.0)
                self.assertEqual(linkedin["last_request_metrics"]["request_duration_ms_max"], 75.0)
                self.assertEqual(linkedin["last_request_metrics"]["request_latency_buckets"]["gte_30s"], 1)
                self.assertEqual(linkedin["last_phase_metrics"]["collector_duration_ms"], 900.0)
                self.assertEqual(linkedin["last_phase_metrics"]["upsert_duration_ms"], 200.0)
                self.assertEqual(linkedin["last_24h"]["phase_duration_ms_total"]["collector"], 900.0)
                self.assertEqual(linkedin["last_24h"]["phase_duration_ms_avg"]["upsert"], 200.0)
                self.assertEqual(linkedin["last_24h"]["runs"], 1)
                self.assertEqual(linkedin["last_24h"]["measured_runs"], 1)
                self.assertEqual(linkedin["last_24h"]["requests_attempted"], 4)
                self.assertEqual(linkedin["last_24h"]["http_429"], 1)
                self.assertEqual(linkedin["last_24h"]["jobs_seen"], 25)
                self.assertEqual(linkedin["last_24h"]["new_jobs"], 4)
                self.assertEqual(linkedin["last_24h"]["http_status_counts"], {"200": 3, "429": 1})
            finally:
                radar.DB_PATH = original_db

    def test_phase_accumulator_is_bounded_and_ignores_unknown_phases(self):
        original_metrics = dict(radar.active_source_metrics)
        try:
            radar._begin_source_run_metrics("phase-test")
            radar._record_source_phase("phase-test", "collector_duration_ms", 10.5)
            radar._record_source_phase("phase-test", "collector_duration_ms", 4.5)
            radar._record_source_phase("phase-test", "upsert_duration_ms", 8.0)
            radar._record_source_phase("phase-test", "raw_url_or_payload", 999999.0)
            metrics = radar._finish_source_run_metrics("phase-test")
            self.assertEqual(metrics["collector_duration_ms"], 15.0)
            self.assertEqual(metrics["upsert_duration_ms"], 8.0)
            self.assertNotIn("raw_url_or_payload", metrics)
        finally:
            radar.active_source_metrics.clear()
            radar.active_source_metrics.update(original_metrics)

    def test_collector_failure_still_persists_collector_phase_timing(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.sqlite3"
                radar.init_db()
                collectors = dict(radar.COLLECTORS)

                def failing_collector(_config):
                    radar._record_source_request(
                        "workday", status_code=503, duration_ms=25.0,
                    )
                    raise RuntimeError("synthetic collector failure")

                collectors["workday"] = failing_collector
                runtime_state = {}
                with (
                    patch.object(radar, "COLLECTORS", collectors),
                    patch.object(radar, "source_state", runtime_state),
                ):
                    radar.run_source("workday", {})
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    row = conn.execute(
                        "SELECT outcome,collector_duration_ms,request_duration_ms_total,"
                        "request_latency_buckets_json FROM source_runs WHERE source='workday'"
                    ).fetchone()
                self.assertEqual(row[0], "failed")
                self.assertGreaterEqual(row[1], 0.0)
                self.assertEqual(row[2], 25.0)
                self.assertEqual(json.loads(row[3])["lt_100ms"], 1)
            finally:
                radar.DB_PATH = original_db

    def test_source_run_metrics_columns_migrate_additively(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.sqlite3"
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    conn.execute("""
                        CREATE TABLE source_runs (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            source TEXT NOT NULL,
                            started_at TEXT NOT NULL,
                            finished_at TEXT NOT NULL,
                            jobs_seen INTEGER NOT NULL,
                            new_jobs INTEGER NOT NULL,
                            error TEXT
                        )
                    """)
                with patch.object(radar, "DEFAULT_CONFIG_PATH", Path(radar.__file__).with_name("config.json")):
                    radar.init_db()
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    columns = {row[1] for row in conn.execute("PRAGMA table_info(source_runs)")}
                self.assertTrue({
                    "request_duration_ms_min", "request_duration_ms_max",
                    "request_latency_buckets_json", "collector_duration_ms",
                    "shadow_duration_ms", "upsert_duration_ms",
                    "evaluation_duration_ms", "notification_duration_ms",
                }.issubset(columns))
            finally:
                radar.DB_PATH = original_db

    def test_run_source_marks_mixed_employer_board_results_as_partial_failure(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                radar.init_db()
                def partial_collector(_config):
                    radar._record_source_board("greenhouse", True)
                    radar._record_source_board("greenhouse", False)
                    return [{"source": "greenhouse", "source_job_id": "g-1", "title": "Backend Engineer"}]

                collectors = dict(radar.COLLECTORS)
                collectors["greenhouse"] = partial_collector
                runtime_state = {}
                with (
                    patch.object(radar, "COLLECTORS", collectors),
                    patch.object(radar, "source_state", runtime_state),
                    patch.object(radar, "title_allowed", return_value=False),
                    patch.object(radar, "shadow_extract_jobs"),
                    patch.object(radar, "upsert_jobs", return_value=1),
                    patch.object(radar, "refresh_job_evaluations"),
                    patch.object(radar, "refresh_notification_decisions"),
                    patch("v2.telegram.credentials_available", return_value=False),
                ):
                    radar.run_source("greenhouse", {})
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    row = conn.execute(
                        "SELECT outcome, boards_attempted, boards_succeeded, boards_failed, "
                        "collector_duration_ms, shadow_duration_ms, upsert_duration_ms, "
                        "evaluation_duration_ms, notification_duration_ms, request_latency_buckets_json "
                        "FROM source_runs WHERE source='greenhouse'"
                    ).fetchone()
                self.assertEqual(row[:4], ("partial_failed", 2, 1, 1))
                self.assertTrue(all(value is not None for value in row[4:9]))
                self.assertEqual(json.loads(row[9]), {
                    "100_500ms": 0, "15_30s": 0, "1_5s": 0,
                    "5_15s": 0, "500_1000ms": 0, "gte_30s": 0, "lt_100ms": 0,
                })
                self.assertEqual(runtime_state["greenhouse"]["last_run_outcome"], "partial_failed")
            finally:
                radar.DB_PATH = original_db


class InstahyreCollectorTests(unittest.TestCase):
    class Response:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    DETAIL_HTML = """
        <script type="application/ld+json">
        {"@type":"JobPosting","identifier":{"value":"job-446772-sde-ii-full-stack"}}
        </script>
        <div id="floating-header"><span class="experience">3-5 Years</span></div>
        <div id="job-description">
          <ul id="job-skills-description"><li>Java</li><li>React</li><li>React.js</li><li>Spring Boot</li></ul>
          <div class="quill-formatted">
            <p><strong>Requirements:</strong></p>
            <ul><li>2–5 years of building and operating production software.</li>
              <li>Strong fundamentals in Java and Spring Boot, with React experience.</li></ul>
            <script>doNotCopy()</script>
          </div>
        </div>
    """

    def test_current_objects_payload_maps_bengaluru_and_preserves_public_fields(self):
        payload = {
            "meta": {"next": None},
            "objects": [{
                "id": 445690,
                "title": "Manager - Product Management - Technical",
                "candidate_title": "Manager - Product Management - Technical",
                "locations": "Bangalore",
                "public_url": "https://www.instahyre.com/job-445690-product/",
                "employer": {"company_name": "Simplotel"},
                "keywords": ["Product", "Software", "Technology"],
            }],
        }
        with patch.object(
            radar, "_tracked_source_get", return_value=self.Response(payload)
        ) as get, patch.object(radar, "_instahyre_job_description", return_value=""):
            jobs = radar.instahyre_collect({
                "locations": ["Bengaluru, Karnataka, India", "Remote, India"],
            })

        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.kwargs["params"]["jobLocations"], "Bangalore")
        self.assertEqual(get.call_args.kwargs["params"]["limit"], 35)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["source"], "instahyre")
        self.assertEqual(jobs[0]["source_job_id"], "445690")
        self.assertEqual(jobs[0]["company"], "Simplotel")
        self.assertEqual(jobs[0]["title"], "Manager - Product Management - Technical")
        self.assertEqual(jobs[0]["location"], "Bengaluru")
        self.assertEqual(
            jobs[0]["url"],
            "https://www.instahyre.com/job-445690-product/",
        )
        self.assertEqual(jobs[0]["description"], "")
        self.assertEqual(jobs[0]["source_details"]["key_skills"], ["Product", "Software", "Technology"])
        self.assertEqual(jobs[0]["source_details"]["instahyre_detail_fetch_status"], "empty_or_unavailable")
        self.assertTrue(jobs[0]["source_details"]["instahyre_detail_retry_at"])
        legacy = {**jobs[0], "source_details": {}, "description": "Keywords: Product, Software, Technology"}
        radar._serialize_job_description(legacy)
        self.assertEqual(legacy["description"], "")
        self.assertEqual(
            legacy["source_details"]["key_skills"],
            jobs[0]["source_details"]["key_skills"],
        )

    def test_detail_experience_and_skills_survive_search_only_rescan(self):
        description, details = radar.instahyre_details.parse_listing(self.DETAIL_HTML, "446772")
        self.assertEqual(radar.instahyre_details.parse_listing(self.DETAIL_HTML, "446773"), ("", {}))
        self.assertIn("**Requirements:**\n\n- 2–5 years", description)
        self.assertIn("software.\n- Strong fundamentals", description)
        self.assertNotIn("doNotCopy", description)
        self.assertEqual(details["listing_experience"], "3-5 Years")
        self.assertEqual(details["key_skills"], ["Java", "React", "React.js", "Spring Boot"])
        self.assertEqual(radar._software_experience_range("The company has spent 10 years building software."), (None, None))

        url = "https://www.instahyre.com/job-446772-sde-ii-full-stack/"
        observation = radar.normalize_job("instahyre", "446772", "Increff", "SDE II", "Bangalore", url, None, "unknown")
        badge_only = {**observation, "source_details": {"listing_experience": "3-5 Years"}}
        self.assertEqual(radar._experience_provenance_details(badge_only)["min_years"], 3)
        full = {**observation, "description": description, "description_format": "markdown", "source_details": details}
        search_only = {**observation, "source_details": {"key_skills": details["key_skills"]}}
        with (
            TemporaryDirectory(ignore_cleanup_errors=True) as tmp,
            patch.object(radar, "DB_PATH", Path(tmp) / "jobs.db"),
            patch.object(radar, "get_config", return_value=BASE_CONFIG),
        ):
            radar.init_db()
            radar.upsert_jobs([badge_only])
            radar.upsert_jobs([full])
            radar.upsert_jobs([search_only])
            with radar.connect_sqlite(radar.DB_PATH) as conn:
                row = conn.execute("""SELECT description, description_format, experience_min_years,
                    experience_max_years, experience_provenance, source_details_json FROM jobs""").fetchone()
        self.assertEqual(row[:5], (description, "markdown", 2, 5, "description"))
        self.assertEqual(
            json.loads(row[5]),
            {**details, "key_skills_source": "source_and_job_description"},
        )

    def test_instahyre_preserves_distinct_listing_and_skill_experience(self):
        page = self.DETAIL_HTML.replace("3-5 Years", "4-7 Years").replace(
            "2–5 years of building and operating production software.",
            "3–5 years of professional experience with React Native.",
        )
        description, details = radar.instahyre_details.parse_listing(page, "446772")
        extracted = radar._experience_provenance_details({
            "source": "instahyre", "description": description, "source_details": details,
        })
        self.assertEqual((extracted["min_years"], extracted["max_years"], extracted["provenance"]), (3, 5, "description"))
        self.assertEqual(details["listing_experience"], "4-7 Years")
        job = {"source": "instahyre", "title": "Frontend Engineer", "location": "Bangalore",
               "description": description, "source_details": details}
        match = radar.match_details(job, {
            **BASE_CONFIG, "target_roles": ["frontend engineer"],
            "candidate_experience_years": 3.5, "max_experience_years": 7,
        })
        self.assertTrue(match["match"])
        self.assertEqual((match["experience_min_years"], match["experience_max_years"]), (3, 5))
        self.assertEqual(radar.alertability_details({"source": "instahyre"}, {"match": True}, BASE_CONFIG),
                         {"alertable": False, "reasons": ["waiting for the verified Instahyre job description"]})

    def test_meesho_mobile_badge_and_jd_management_requirement(self):
        for management in ("2–3", "2"):
            with self.subTest(management=management):
                page = self.DETAIL_HTML.replace("446772", "419980").replace(
                    '<div id="floating-header"><span class="experience">3-5 Years</span></div>',
                    '<div class="employer-profile-info-wrapper"><div class="job-locations">'
                    '<span class="experience">9-13 Years</span></div></div>',
                ).replace(
                    "2–5 years of building and operating production software.",
                    f"8+ years of experience in data science, with at least {management} years of people management experience.",
                )
                description, details = radar.instahyre_details.parse_listing(page, "419980")
                evidence = radar._experience_provenance_details({
                    "source": "instahyre", "description": description, "source_details": details,
                })
                self.assertEqual(details["listing_experience"], "9-13 Years")
                self.assertIn(f"at least {management} years of people management", description)
                self.assertEqual((evidence["min_years"], evidence["max_years"], evidence["provenance"]),
                                 (8, None, "description"))

    def test_detail_budget_reserves_one_slot_for_backlog(self):
        def observation(job_id):
            return radar.normalize_job(
                "instahyre", str(job_id), "Employer", "Engineer", "Bangalore",
                f"https://www.instahyre.com/job-{job_id}-engineer/", None, "unknown",
            )

        with (
            TemporaryDirectory(ignore_cleanup_errors=True) as tmp,
            patch.object(radar, "DB_PATH", Path(tmp) / "jobs.db"),
            patch.object(radar, "get_config", return_value=BASE_CONFIG),
            patch.object(radar, "source_state", {}),
            patch.object(radar.google_alerts_job_verifier, "_robots_allows", return_value=False) as allowed,
        ):
            radar.init_db()
            backlog = [observation(job_id) for job_id in (1, 2, 3, 4)]
            backlog[0]["description"] = "Operator-verified summary."
            backlog[0]["source_details"].update(
                instahyre_detail_verified=True, instahyre_detail_fetch_status="verified_in_browser",
            )
            fresh = [observation(job_id) for job_id in (5, 6, 7, 8)]
            radar.upsert_jobs(backlog)
            radar._hydrate_instahyre_listings(backlog + fresh)
        self.assertEqual([call.args[0] for call in allowed.call_args_list],
                         [job["url"] for job in fresh[:3] + backlog[:1]])

    def test_instahyre_uses_listing_badge_when_jd_has_no_years(self):
        job = {
            "source": "instahyre", "title": "Head of Solution Engineering - Sitecore",
            "location": "Bangalore, Nagpur", "description": "Lead a global solution engineering team.",
            "source_details": {"listing_experience": "13–17 Years"},
        }
        experience = radar._experience_provenance_details(job)
        self.assertEqual((experience["min_years"], experience["max_years"], experience["provenance"]),
                         (13, 17, "employer_stated"))
        match = radar.match_details(job, {
            **BASE_CONFIG, "title_exclude": [], "target_roles": ["solution engineering"],
            "candidate_experience_years": 12, "max_experience_years": 17,
        })
        self.assertFalse(match["match"])
        self.assertEqual((match["experience_min_years"], match["experience_max_years"]), (13, 17))

    def test_structured_experience_aliases_are_used_across_providers(self):
        cases = (
            ("bamboohr", {"minimum_experience": "3 years"}, (3, None)),
            ("hirebase", {"yoe_range": {"min": 3, "max": 5}}, (3, 5)),
            ("smartrecruiters", {"experience_level": "5-7 years"}, (5, 7)),
        )
        for source, details, expected in cases:
            with self.subTest(source=source):
                result = radar._experience_provenance_details({
                    "source": source,
                    "title": "Software Engineer",
                    "description": "Build reliable services.",
                    "source_details": details,
                })
                self.assertEqual((result["min_years"], result["max_years"]), expected)
                self.assertEqual(result["provenance"], "employer_stated")

    def test_instahyre_spelled_out_jd_minimum_takes_priority(self):
        job = {
            "source": "instahyre", "title": "Head of Solution Engineering - Sitecore",
            "description": "Preferred qualifications include:\n"
                           "- Twelve or more years in enterprise solution engineering, "
                           "including seven or more at director level.",
            "source_details": {"listing_experience": "13–17 Years"},
        }
        result = radar._experience_provenance_details(job)
        self.assertEqual((result["min_years"], result["max_years"], result["provenance"]),
                         (12, None, "description"))

    def test_instahyre_jd_minimum_replaces_both_badge_bounds(self):
        job = radar.normalize_job(
            "instahyre", "1", "Example", "Frontend Engineer", "Bangalore",
            "https://www.instahyre.com/job-1-frontend-engineer/", None, "unknown",
            source_details={"listing_experience": "4-7 Years"},
        )
        jd = "Requirements: 3+ years of professional experience building web applications."
        with (
            TemporaryDirectory(ignore_cleanup_errors=True) as tmp,
            patch.object(radar, "DB_PATH", Path(tmp) / "jobs.db"),
            patch.object(radar, "get_config", return_value=BASE_CONFIG),
        ):
            radar.init_db()
            radar.upsert_jobs([job])
            radar.upsert_jobs([{**job, "description": jd}])
            radar.upsert_jobs([job])
            with radar.connect_sqlite(radar.DB_PATH) as conn:
                experience = conn.execute(
                    "SELECT experience_min_years, experience_max_years, experience_provenance FROM jobs"
                ).fetchone()
        self.assertEqual(tuple(experience), (3, None, "description"))

    def test_detail_access_denied_keeps_the_search_feed_and_backs_off(self):
        jobs = [radar.normalize_job(
            "instahyre", str(job_id), "Employer", "Engineer", "Bangalore",
            f"https://www.instahyre.com/job-{job_id}-engineer/", None, "unknown",
            source_details={"key_skills": ["Java"]},
        ) for job_id in (1, 2)]
        blocked = radar.requests.Response()
        blocked.status_code = 403
        blocked._content = b"Access denied"
        blocked._content_consumed = True
        with (
            TemporaryDirectory(ignore_cleanup_errors=True) as tmp,
            patch.object(radar, "DB_PATH", Path(tmp) / "jobs.db"),
            patch.object(radar, "get_config", return_value=BASE_CONFIG),
            patch.object(radar, "source_state", {}),
            patch.object(radar.google_alerts_job_verifier, "_robots_allows", side_effect=[False, True]) as robot_policy,
            patch.object(radar, "_tracked_source_get", return_value=blocked) as get,
        ):
            radar.init_db()
            radar._hydrate_instahyre_listings(jobs)
            radar._hydrate_instahyre_listings(jobs)
        get.assert_called_once()
        self.assertEqual([call.args[0] for call in robot_policy.call_args_list], [job["url"] for job in jobs])
        self.assertEqual(get.call_args.args[1], jobs[1]["url"])
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        self.assertEqual([job["description"] for job in jobs], ["", ""])
        self.assertEqual([job["source_details"]["key_skills"] for job in jobs], [["Java"], ["Java"]])
        self.assertNotIn("instahyre_detail_fetch_status", jobs[0]["source_details"])
        self.assertEqual(jobs[1]["source_details"]["instahyre_detail_fetch_status"], "blocked_http_403")

    def test_current_feed_paginates_by_meta_next_and_deduplicates_ids(self):
        first = {
            "meta": {"next": "/api/v1/job_search?limit=35&offset=35"},
            "objects": [
                {"id": 1, "title": "Python Engineer", "employer": {"company_name": "One"}, "locations": "Bangalore"},
                {"id": 2, "title": "React Engineer", "employer": {"company_name": "Two"}, "locations": "Pune"},
            ],
        }
        second = {
            "meta": {"next": None},
            "objects": [
                {"id": 2, "title": "React Engineer", "employer": {"company_name": "Two"}, "locations": "Pune"},
                {"id": 3, "title": "Automation Engineer", "employer": {"company_name": "Three"}, "locations": "Delhi"},
            ],
        }
        with patch.object(
            radar,
            "_tracked_source_get",
            side_effect=[self.Response(first), self.Response(second)],
        ) as get, patch.object(radar, "_instahyre_job_description", return_value=""):
            jobs = radar.instahyre_collect({"locations": ["Gurugram, Haryana, India"]})

        self.assertEqual(get.call_count, 2)
        self.assertEqual(
            [call.kwargs["params"]["offset"] for call in get.call_args_list],
            [0, 35],
        )
        self.assertEqual(
            [call.kwargs["params"]["jobLocations"] for call in get.call_args_list],
            ["Gurgaon", "Gurgaon"],
        )
        self.assertEqual({job["source_job_id"] for job in jobs}, {"1", "2", "3"})

    def test_detail_description_parser_reads_full_json_ld_job_posting(self):
        description = (
            "Own data pipelines and distributed systems. "
            "Lead engineering execution across teams. "
            "Required skills include Node.js, React.js, and TypeScript. "
        ) * 35
        html = (
            '<html><head><script type="application/ld+json">'
            + json.dumps({"@context": "https://schema.org", "@type": "JobPosting", "description": description})
            + "</script></head><body><nav>Other jobs</nav></body></html>"
        )
        extracted = radar._instahyre_extract_page_description(html)
        self.assertIn("Required skills include Node.js, React.js, and TypeScript.", extracted)
        self.assertTrue(extracted.endswith("TypeScript."))
        self.assertGreater(len(extracted), 1000)

    def test_short_feed_description_is_enriched_from_detail_page(self):
        payload = {
            "meta": {"next": None},
            "objects": [{
                "id": 415164,
                "title": "Engineering Manager",
                "locations": "Bangalore",
                "public_url": "https://www.instahyre.com/job-415164-engineering-manager-at-gameberry-labs-bangalore/",
                "employer": {"company_name": "Gameberry Labs"},
                "description": "Keywords: Engineering, Leadership",
            }],
        }
        full_description = (
            "Lead software engineering teams and own architecture. "
            "Required experience includes Node.js, React.js, and TypeScript. "
        ) * 20
        with patch.object(
            radar, "_tracked_source_get", return_value=self.Response(payload)
        ), patch.object(
            radar, "_instahyre_job_description", return_value=full_description
        ) as detail_fetch:
            jobs = radar.instahyre_collect({"locations": ["Bengaluru, India"]})

        self.assertEqual(detail_fetch.call_count, 1)
        self.assertEqual(jobs[0]["description"], full_description)
        self.assertEqual(jobs[0]["source_details"]["instahyre_detail_fetch_status"], "fetched")
        self.assertIn("Node.js", jobs[0]["source_details"]["key_skills"])
        self.assertIn("React", jobs[0]["source_details"]["key_skills"])

    def test_location_aliases_match_instahyre_city_labels(self):
        cases = {
            "Bengaluru, Karnataka, India": "Bangalore",
            "Gurugram, Haryana, India": "Gurgaon",
            "Delhi, India": "Delhi / NCR",
            "Remote, India": "Work From Home",
        }
        for configured, expected in cases.items():
            with self.subTest(configured=configured):
                self.assertEqual(
                    radar._instahyre_search_location({"locations": [configured]}),
                    expected,
                )


class NaukriRelayFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp_dir.cleanup)
        self.original_db = radar.DB_PATH
        radar.DB_PATH = Path(self.temp_dir.name) / "jobs.db"
        self.addCleanup(setattr, radar, "DB_PATH", self.original_db)
        radar.init_db()

    def _payload(self, *, age_seconds=60, jobs=None, count=None, updated_at=None):
        jobs = jobs if jobs is not None else [{
            "id": "naukri-1",
            "url": "https://www.naukri.com/job-listings-naukri-1",
            "title": "Software Engineer",
            "company": "Example Labs",
            "location": "Bengaluru",
            "posted": "2026-11-07",
            "description": "Python services",
            "relay_first_observed_at": radar.iso(radar.now() - radar.dt.timedelta(minutes=4)),
            "relay_last_observed_at": radar.iso(radar.now() - radar.dt.timedelta(minutes=1)),
        }]
        return {
            "updated_at": updated_at or radar.iso(radar.now() - radar.dt.timedelta(seconds=age_seconds)),
            "count": len(jobs) if count is None else count,
            "jobs": jobs,
        }

    def _collect(self, payload):
        class Response:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return payload

        radar._begin_source_run_metrics("naukri")
        with patch.object(radar.requests, "get", return_value=Response()):
            return radar.naukri_collect()

    def test_collector_imports_per_job_relay_observation_timestamps(self):
        payload = self._payload(age_seconds=30)
        jobs = self._collect(payload)

        self.assertEqual(
            jobs[0]["discovered_at"],
            payload["jobs"][0]["relay_first_observed_at"],
        )
        self.assertEqual(
            jobs[0]["last_seen_at"],
            payload["jobs"][0]["relay_last_observed_at"],
        )
        self.assertIsNone(jobs[0]["discovery_latency_seconds"])

        radar.upsert_jobs(jobs, BASE_CONFIG)
        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            row = conn.execute(
                "SELECT discovered_at, first_seen_at, last_seen_at FROM jobs "
                "WHERE source='naukri' AND source_job_id='naukri-1'"
            ).fetchone()
            canonical = conn.execute(
                "SELECT co.first_seen_at, co.last_seen_at FROM canonical_opportunities co "
                "JOIN jobs j ON j.canonical_opportunity_id=co.id "
                "WHERE j.source='naukri' AND j.source_job_id='naukri-1'"
            ).fetchone()
        self.assertEqual(row[0], payload["jobs"][0]["relay_first_observed_at"])
        self.assertEqual(row[1], payload["jobs"][0]["relay_first_observed_at"])
        self.assertEqual(row[2], payload["jobs"][0]["relay_last_observed_at"])
        self.assertEqual(canonical[0], row[1])
        self.assertEqual(canonical[1], row[2])

    def test_naukri_local_relay_validates_freshness_without_github(self):
        path = radar.DB_PATH.with_name("naukri-relay.json")
        path.write_text(json.dumps(self._payload()), encoding="utf-8")
        with patch.dict("os.environ", {"JOB_BEEPER_NAUKRI_RELAY_MODE": "local"}), patch.object(
            radar.requests, "get",
        ) as request:
            job, = radar.naukri_collect()
            self.assertEqual(job["source_job_id"], "naukri-1")
            path.write_text(json.dumps(self._payload(age_seconds=3600)), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "snapshot is stale"):
                radar.naukri_collect()
            request.assert_not_called()

    def test_upsert_never_moves_last_seen_backwards(self):
        first_seen = radar.now() - radar.dt.timedelta(minutes=10)
        last_seen = radar.now() - radar.dt.timedelta(minutes=2)
        job = radar.normalize_job(
            "naukri", "naukri-monotonic", "Example", "Software Engineer", "Bengaluru, India",
            "https://www.naukri.com/job-listings-monotonic", None, "unknown",
            "Build Python services",
        )
        job["discovered_at"] = radar.iso(first_seen)
        job["last_seen_at"] = radar.iso(last_seen)
        radar.upsert_jobs([job], BASE_CONFIG)

        older_observation = {
            **job,
            "last_seen_at": radar.iso(first_seen + radar.dt.timedelta(minutes=1)),
        }
        radar.upsert_jobs([older_observation], BASE_CONFIG)
        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            saved = conn.execute(
                "SELECT discovered_at, last_seen_at FROM jobs "
                "WHERE source='naukri' AND source_job_id='naukri-monotonic'"
            ).fetchone()
        self.assertEqual(saved[0], radar.iso(first_seen))
        self.assertEqual(saved[1], radar.iso(last_seen))

    def test_rejects_stale_snapshot_and_keeps_last_good_feed_metadata(self):
        first = self._payload(age_seconds=60)
        self._collect(first)
        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            before = conn.execute(
                "SELECT feed_updated_at, payload_sha256, jobs_count FROM source_feed_state WHERE source='naukri'"
            ).fetchone()

        stale = self._payload(age_seconds=radar.NAUKRI_RELAY_MAX_AGE_SECONDS + 600)
        with self.assertRaisesRegex(RuntimeError, "snapshot is stale"):
            self._collect(stale)

        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            after = conn.execute(
                "SELECT feed_updated_at, payload_sha256, jobs_count FROM source_feed_state WHERE source='naukri'"
            ).fetchone()
        self.assertEqual(after, before)

    def test_rejects_relay_timestamp_too_far_in_the_future(self):
        future = radar.iso(
            radar.now() + radar.dt.timedelta(seconds=radar.NAUKRI_RELAY_FUTURE_TOLERANCE_SECONDS + 1)
        )
        with self.assertRaisesRegex(RuntimeError, "too far in the future"):
            self._collect(self._payload(updated_at=future))

    def test_rejects_empty_or_count_mismatched_snapshot(self):
        with self.assertRaisesRegex(RuntimeError, "snapshot is empty"):
            self._collect(self._payload(jobs=[], count=0))

        payload = self._payload(count=2)
        with self.assertRaisesRegex(RuntimeError, "count does not match"):
            self._collect(payload)

    def test_persists_snapshot_hash_and_reports_unchanged_feed(self):
        jobs = self._payload(age_seconds=30)["jobs"]
        jobs.append({
            "id": "naukri-2",
            "url": "https://www.naukri.com/job-listings-naukri-2",
            "title": "Python Developer",
            "company": "Example Two",
            "location": "Remote - India",
            "posted": "2026-11-07",
        })
        payload = self._payload(age_seconds=30, jobs=jobs)
        self._collect(payload)
        refreshed_jobs = [
            {
                **item,
                "relay_last_observed_at": radar.iso(
                    radar.now() - radar.dt.timedelta(seconds=5)
                ),
            }
            for item in reversed(jobs)
        ]
        same_jobs_new_relay_run = {
            **payload,
            "updated_at": radar.iso(radar.now() - radar.dt.timedelta(seconds=10)),
            "jobs": refreshed_jobs,
        }
        self._collect(same_jobs_new_relay_run)

        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            state = conn.execute(
                "SELECT jobs_count, snapshot_unchanged, feed_age_seconds "
                "FROM source_feed_state WHERE source='naukri'"
            ).fetchone()
        self.assertEqual(state[0], 2)
        self.assertEqual(state[1], 1)
        self.assertGreaterEqual(state[2], 0)

        with (
            patch.object(radar, "get_config", return_value={"source_enabled": {"naukri": True}}),
            patch.object(radar, "source_state", {}),
        ):
            status = radar.source_status()
        naukri = next(item for item in status["sources"] if item["source"] == "naukri")
        self.assertEqual(naukri["last_feed"]["jobs_count"], 2)
        self.assertTrue(naukri["last_feed"]["snapshot_unchanged"])
        self.assertTrue(naukri["last_feed"]["fresh"])

    def test_upsert_reuses_experience_extraction_for_unchanged_job_text(self):
        job = radar.normalize_job(
            "naukri",
            "naukri-experience-cache",
            "Example Labs",
            "Software Engineer",
            "Bengaluru, India",
            "https://www.naukri.com/job-listings-experience-cache",
            None,
            "unknown",
            "Minimum 2 years of professional experience building Python services.",
        )
        with patch.object(
            radar,
            "_experience_provenance_details",
            wraps=radar._experience_provenance_details,
        ) as extract:
            self.assertEqual(radar.upsert_jobs([job], BASE_CONFIG), 1)
            extract.assert_called_once()

        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            stored_version = conn.execute(
                "SELECT experience_extraction_version FROM jobs "
                "WHERE source='naukri' AND source_job_id='naukri-experience-cache'"
            ).fetchone()[0]
        self.assertEqual(stored_version, radar.EXPERIENCE_EXTRACTION_VERSION)

        unchanged = {
            **job,
            "discovered_at": radar.iso(radar.now()),
            "last_seen_at": radar.iso(radar.now()),
        }
        with patch.object(
            radar,
            "_experience_provenance_details",
            wraps=radar._experience_provenance_details,
        ) as extract:
            self.assertEqual(radar.upsert_jobs([unchanged], BASE_CONFIG), 0)
            extract.assert_not_called()

        changed_description = {
            **unchanged,
            "description": unchanged["description"] + " Experience with distributed systems.",
        }
        with patch.object(
            radar,
            "_experience_provenance_details",
            wraps=radar._experience_provenance_details,
        ) as extract:
            radar.upsert_jobs([changed_description], BASE_CONFIG)
            extract.assert_called_once()

        # A parser-version bump forces one fresh extraction even when source
        # text is unchanged; future parser upgrades can therefore be rolled
        # out without relying on description edits to refresh stored values.
        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            conn.execute(
                "UPDATE jobs SET experience_extraction_version=0 "
                "WHERE source='naukri' AND source_job_id='naukri-experience-cache'"
            )
        with patch.object(
            radar,
            "_experience_provenance_details",
            wraps=radar._experience_provenance_details,
        ) as extract:
            radar.upsert_jobs([unchanged], BASE_CONFIG)
            extract.assert_called_once()
        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            stored_version = conn.execute(
                "SELECT experience_extraction_version FROM jobs "
                "WHERE source='naukri' AND source_job_id='naukri-experience-cache'"
            ).fetchone()[0]
        self.assertEqual(stored_version, radar.EXPERIENCE_EXTRACTION_VERSION)

        changed_title = {
            **changed_description,
            "title": "Senior Software Engineer",
        }
        with patch.object(
            radar,
            "_experience_provenance_details",
            wraps=radar._experience_provenance_details,
        ) as extract:
            radar.upsert_jobs([changed_title], BASE_CONFIG)
            extract.assert_called_once()

        verified_result = {
            **changed_title,
            "jd_experience_source": "gemini_verified",
            "jd_experience_min_years": 3,
            "jd_experience_max_years": 5,
        }
        with patch.object(
            radar,
            "_experience_provenance_details",
            wraps=radar._experience_provenance_details,
        ) as extract:
            radar.upsert_jobs([verified_result], BASE_CONFIG)
            extract.assert_called_once()

        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            stored = conn.execute(
                "SELECT experience_min_years, experience_max_years, experience_provenance, experience_confidence "
                "FROM jobs WHERE source='naukri' AND source_job_id='naukri-experience-cache'"
            ).fetchone()
        self.assertEqual(stored, (3.0, 5.0, "description", "high"))

    def test_unchanged_markdown_observation_does_not_recompute_evaluation(self):
        job = radar.normalize_job(
            "naukri", "naukri-markdown", "Example", "Software Engineer", "Bengaluru, India",
            "https://www.naukri.com/job-listings-naukri-markdown", None, "unknown",
            "Build Python APIs", description_format="markdown",
        )
        radar.upsert_jobs([job], BASE_CONFIG)
        with patch.object(radar, "_persist_job_evaluation") as evaluate:
            radar.upsert_jobs([job], BASE_CONFIG)
            evaluate.assert_not_called()

        changed = {**job, "description": "Build Python APIs and distributed services"}
        with patch.object(radar, "_persist_job_evaluation") as evaluate:
            radar.upsert_jobs([changed], BASE_CONFIG)
            evaluate.assert_called_once()


    def test_unchanged_existing_job_skips_matcher_write_but_updates_last_seen(self):
        first_seen = radar.now() - radar.dt.timedelta(minutes=2)
        job = radar.normalize_job(
            "naukri", "naukri-2", "Example", "Software Engineer", "Bengaluru, India",
            "https://www.naukri.com/job-listings-naukri-2", None, "unknown",
            "Build Python services",
        )
        job["discovered_at"] = radar.iso(first_seen)
        radar.upsert_jobs([job], BASE_CONFIG)

        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            conn.execute("""
                CREATE TRIGGER reject_replay_description_write BEFORE UPDATE OF description ON jobs
                BEGIN
                    SELECT RAISE(ABORT, 'An unchanged observation should only update last_seen_at');
                END
            """)
        next_seen = radar.iso(radar.now())
        repeated = {**job, "discovered_at": next_seen}
        with patch.object(radar, "_persist_job_evaluation") as evaluate:
            radar.upsert_jobs([repeated], BASE_CONFIG)
            evaluate.assert_not_called()

        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            last_seen = conn.execute(
                "SELECT last_seen_at FROM jobs WHERE source='naukri' AND source_job_id='naukri-2'"
            ).fetchone()[0]
            conn.execute("DROP TRIGGER reject_replay_description_write")
        self.assertEqual(last_seen, next_seen)

        changed = {**repeated, "description": "Build Python services and resilient distributed systems"}
        with patch.object(radar, "_persist_job_evaluation") as evaluate:
            radar.upsert_jobs([changed], BASE_CONFIG)
            evaluate.assert_called_once()


class SourceStatusPersistenceTests(unittest.TestCase):
    def _source_status_for_rows(self, rows):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    conn.execute("""
                        CREATE TABLE source_runs (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            source TEXT NOT NULL,
                            started_at TEXT NOT NULL,
                            finished_at TEXT NOT NULL,
                            jobs_seen INTEGER NOT NULL,
                            new_jobs INTEGER NOT NULL,
                            error TEXT,
                            run_id TEXT,
                            outcome TEXT,
                            duration_seconds REAL,
                            error_type TEXT,
                            http_status INTEGER,
                            retry_after_seconds REAL,
                        cooldown_seconds INTEGER,
                        rate_limit_detected_at TEXT,
                        requests_attempted INTEGER,
                        responses_received INTEGER,
                        request_exceptions INTEGER,
                        http_2xx INTEGER,
                        http_3xx INTEGER,
                        http_4xx INTEGER,
                        http_5xx INTEGER,
                        http_429 INTEGER,
                        retry_attempts INTEGER,
                        request_duration_ms_total REAL,
                        request_duration_ms_min REAL,
                        request_duration_ms_max REAL,
                        request_latency_buckets_json TEXT,
                        collector_duration_ms REAL,
                        shadow_duration_ms REAL,
                        upsert_duration_ms REAL,
                        evaluation_duration_ms REAL,
                        notification_duration_ms REAL,
                        http_status_counts_json TEXT,
                        pages_attempted INTEGER,
                        pages_succeeded INTEGER,
                        pages_failed INTEGER,
                        boards_attempted INTEGER,
                        boards_succeeded INTEGER,
                        boards_failed INTEGER
                        )
                    """)
                    for row in rows:
                        if len(row) == 6:
                            conn.execute(
                                "INSERT INTO source_runs "
                                "(source, started_at, finished_at, jobs_seen, new_jobs, error) "
                                "VALUES (?, ?, ?, ?, ?, ?)",
                                row,
                            )
                        elif len(row) == 13:
                            conn.execute(
                                """
                                INSERT INTO source_runs (
                                    source, started_at, finished_at, jobs_seen, new_jobs, error,
                                    run_id, outcome, duration_seconds, error_type, http_status,
                                    retry_after_seconds, cooldown_seconds
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                row,
                            )
                        else:
                            raise AssertionError(f"Unsupported source_runs fixture row length: {len(row)}")
                with patch.object(
                    radar,
                    "get_config",
                    return_value={"source_enabled": {"linkedin": False, "naukri": True, "ashby": False}},
                ), patch.object(radar, "source_state", {}):
                    return radar.source_status()
            finally:
                radar.DB_PATH = original_db

    def test_source_status_exposes_persisted_error_from_latest_run(self):
        payload = self._source_status_for_rows([
            (
                "naukri",
                "2026-10-12T10:00:00+00:00",
                "2026-10-12T10:01:00+00:00",
                0,
                0,
                "HTTP 503 Service Unavailable",
            )
        ])
        naukri = next(item for item in payload["sources"] if item["source"] == "naukri")
        self.assertEqual(naukri["last_error"], "HTTP 503 Service Unavailable")
        self.assertEqual(naukri["last_run"], "2026-10-12T10:01:00+00:00")
        self.assertEqual(naukri["jobs_seen"], 0)

    def test_successful_latest_run_clears_persisted_source_error(self):
        payload = self._source_status_for_rows([
            (
                "naukri",
                "2026-10-12T09:00:00+00:00",
                "2026-10-12T09:01:00+00:00",
                0,
                0,
                "HTTP 503 Service Unavailable",
            ),
            (
                "naukri",
                "2026-10-12T10:00:00+00:00",
                "2026-10-12T10:01:00+00:00",
                18,
                2,
                None,
            ),
        ])
        naukri = next(item for item in payload["sources"] if item["source"] == "naukri")
        self.assertIsNone(naukri["last_error"])
        self.assertEqual(naukri["jobs_seen"], 18)
        self.assertEqual(naukri["new_jobs"], 2)

    def test_source_status_includes_ashby_from_collector_registry(self):
        payload = self._source_status_for_rows([
            (
                "ashby",
                "2026-10-12T10:00:00+00:00",
                "2026-10-12T10:01:00+00:00",
                12,
                3,
                None,
            )
        ])
        ashby = next(item for item in payload["sources"] if item["source"] == "ashby")
        self.assertFalse(ashby["enabled"])
        self.assertEqual(ashby["last_run"], "2026-10-12T10:01:00+00:00")
        self.assertEqual(ashby["jobs_seen"], 12)
        self.assertEqual(ashby["new_jobs"], 3)


    def test_source_status_includes_structured_run_metadata(self):
        payload = self._source_status_for_rows([
            (
                "linkedin",
                "2026-11-05T10:00:00+00:00",
                "2026-11-05T10:00:02+00:00",
                7,
                3,
                "HTTP 429",
                "run-abc123",
                "partial_rate_limited",
                2.0,
                "HTTPError",
                429,
                600.0,
                600,
            )
        ])
        linkedin = next(item for item in payload["sources"] if item["source"] == "linkedin")
        self.assertEqual(linkedin["last_run_id"], "run-abc123")
        self.assertEqual(linkedin["last_run_outcome"], "partial_rate_limited")
        self.assertEqual(linkedin["last_run_duration_seconds"], 2.0)
        self.assertEqual(linkedin["last_error_type"], "HTTPError")
        self.assertEqual(linkedin["last_http_status"], 429)
        self.assertEqual(linkedin["last_retry_after_seconds"], 600.0)
        self.assertEqual(linkedin["last_cooldown_seconds"], 600)

class SourceLatencySummaryTests(unittest.TestCase):
    def test_latency_summary_includes_ashby_samples(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    conn.execute("""
                        CREATE TABLE jobs (
                            source TEXT NOT NULL,
                            discovery_latency_seconds INTEGER,
                            discovered_at TEXT NOT NULL
                        )
                    """)
                    conn.executemany(
                        "INSERT INTO jobs (source, discovery_latency_seconds, discovered_at) VALUES (?, ?, ?)",
                        [
                            ("ashby", 60, "2026-10-12T10:00:00+00:00"),
                            ("ashby", 120, "2026-10-12T10:30:00+00:00"),
                            ("naukri", 30, "2026-10-12T10:30:00+00:00"),
                        ],
                    )
                fixed_now = radar.dt.datetime(2026, 10, 12, 12, tzinfo=radar.UTC)
                with patch.object(radar, "now", return_value=fixed_now):
                    payload = radar.latency_summary(hours=24)
                ashby = payload["sources"]["ashby"]
                self.assertEqual(ashby["samples"], 2)
                self.assertEqual(ashby["max_seconds"], 120)
                self.assertEqual(ashby["under_60_seconds"], 1)
            finally:
                radar.DB_PATH = original_db


    def test_init_db_migrates_legacy_source_run_table(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "jobs.db"
            detected_at = radar.now() - radar.dt.timedelta(minutes=2)
            with closing(sqlite3.connect(db_path)) as conn, conn:
                conn.execute("""
                    CREATE TABLE source_runs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        source TEXT NOT NULL,
                        started_at TEXT NOT NULL,
                        finished_at TEXT NOT NULL,
                        jobs_seen INTEGER NOT NULL,
                        new_jobs INTEGER NOT NULL,
                        error TEXT,
                        http_status INTEGER,
                        retry_after_seconds REAL,
                        cooldown_seconds INTEGER
                    )
                """)
                conn.execute(
                    """INSERT INTO source_runs
                       (source, started_at, finished_at, jobs_seen, new_jobs,
                        error, http_status, retry_after_seconds, cooldown_seconds)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        "linkedin",
                        radar.iso(detected_at - radar.dt.timedelta(seconds=2)),
                        radar.iso(detected_at),
                        0,
                        0,
                        "HTTP 429",
                        429,
                        900.0,
                        900,
                    ),
                )
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = db_path
                radar.init_db()
                with closing(sqlite3.connect(db_path)) as conn, conn:
                    columns = {
                        row[1] for row in conn.execute("PRAGMA table_info(source_runs)")
                    }
                    indexes = {
                        row[1] for row in conn.execute("PRAGMA index_list(source_runs)")
                    }
                    preserved = conn.execute(
                        "SELECT source, jobs_seen, new_jobs, error, http_status, cooldown_seconds "
                        "FROM source_runs"
                    ).fetchone()
                self.assertTrue({
                    "run_id", "outcome", "duration_seconds", "error_type",
                    "http_status", "retry_after_seconds", "cooldown_seconds",
                    "rate_limit_detected_at", "requests_attempted",
                    "http_status_counts_json", "pages_attempted", "boards_attempted",
                    "request_duration_ms_total",
                }.issubset(columns))
                self.assertEqual(
                    preserved,
                    ("linkedin", 0, 0, "HTTP 429", 429, 900),
                )
                self.assertIn("idx_source_runs_linkedin_429", indexes)
                with patch.object(radar.time, "monotonic", return_value=60000.0):
                    radar.restore_linkedin_rate_limit_state()
                    self.assertEqual(radar.linkedin_rate_limit_streak, 1)
                    remaining = radar._linkedin_cooldown_remaining()
                    self.assertGreater(remaining, 770)
                    self.assertLess(remaining, 780)
            finally:
                radar.DB_PATH = original_db

    def test_run_source_records_429_caught_inside_collector_as_partial_success(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "jobs.db"
            with closing(sqlite3.connect(db_path)) as conn, conn:
                conn.execute("""
                    CREATE TABLE source_runs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        source TEXT NOT NULL,
                        started_at TEXT NOT NULL,
                        finished_at TEXT NOT NULL,
                        jobs_seen INTEGER NOT NULL,
                        new_jobs INTEGER NOT NULL,
                        error TEXT,
                        run_id TEXT,
                        outcome TEXT,
                        duration_seconds REAL,
                        error_type TEXT,
                        http_status INTEGER,
                        retry_after_seconds REAL,
                        cooldown_seconds INTEGER,
                        rate_limit_detected_at TEXT,
                        requests_attempted INTEGER,
                        responses_received INTEGER,
                        request_exceptions INTEGER,
                        http_2xx INTEGER,
                        http_3xx INTEGER,
                        http_4xx INTEGER,
                        http_5xx INTEGER,
                        http_429 INTEGER,
                        retry_attempts INTEGER,
                        request_duration_ms_total REAL,
                        request_duration_ms_min REAL,
                        request_duration_ms_max REAL,
                        request_latency_buckets_json TEXT,
                        collector_duration_ms REAL,
                        shadow_duration_ms REAL,
                        upsert_duration_ms REAL,
                        evaluation_duration_ms REAL,
                        notification_duration_ms REAL,
                        http_status_counts_json TEXT,
                        pages_attempted INTEGER,
                        pages_succeeded INTEGER,
                        pages_failed INTEGER,
                        boards_attempted INTEGER,
                        boards_succeeded INTEGER,
                        boards_failed INTEGER
                    )
                """)
            original_rate_state = (
                radar.linkedin_last_http_request_monotonic,
                radar.linkedin_rate_limited_until_monotonic,
                radar.linkedin_last_rate_limit_monotonic,
                radar.linkedin_rate_limit_streak,
                radar.linkedin_rate_limit_generation,
            )
            radar.linkedin_last_http_request_monotonic = 0.0
            radar.linkedin_rate_limited_until_monotonic = 0.0
            radar.linkedin_last_rate_limit_monotonic = 0.0
            radar.linkedin_rate_limit_streak = 0
            radar.linkedin_rate_limit_generation = 0
            response = type(
                "Response",
                (),
                {"status_code": 429, "headers": {"Retry-After": "600"}},
            )()
            job = {
                "title": "Backend Engineer",
                "description": "Python backend role",
                "location": "Bengaluru, India",
            }

            def collector(_config):
                radar._activate_linkedin_rate_limit(response)
                return [job]

            collectors = dict(radar.COLLECTORS)
            collectors["linkedin"] = collector
            cooldown_values = iter([0.0, 575.0])
            try:
                with (
                    patch.object(radar, "DB_PATH", db_path),
                    patch.object(radar, "COLLECTORS", collectors),
                    patch.object(
                        radar,
                        "source_state",
                        {"linkedin": {"last_success": "2026-11-05T09:00:00+00:00"}},
                    ),
                    patch.object(
                        radar,
                        "_linkedin_cooldown_remaining",
                        side_effect=lambda: next(cooldown_values),
                    ),
                    patch.object(radar, "title_allowed", return_value=False),
                    patch.object(radar, "shadow_extract_jobs"),
                    patch.object(radar, "upsert_jobs", return_value=1),
                    patch.object(radar, "refresh_job_evaluations"),
                    patch.object(radar, "refresh_notification_decisions"),
                    patch("v2.telegram.credentials_available", return_value=False),
                ):
                    radar.run_source("linkedin", {})
                    with closing(sqlite3.connect(db_path)) as conn, conn:
                        row = conn.execute(
                            """
                            SELECT jobs_seen, new_jobs, outcome, http_status,
                                   retry_after_seconds, cooldown_seconds, error,
                                   rate_limit_detected_at
                            FROM source_runs WHERE source='linkedin'
                            """
                        ).fetchone()
                    runtime = radar.source_state["linkedin"]
                self.assertEqual(row[:4], (1, 1, "partial_rate_limited", 429))
                self.assertEqual(row[4], 600.0)
                self.assertEqual(row[5], 600)
                self.assertEqual(row[6], "HTTP 429")
                self.assertIsNotNone(row[7])
                self.assertEqual(
                    row[7],
                    runtime["rate_limit_detected_at"],
                )
                self.assertEqual(runtime["last_run_outcome"], "partial_rate_limited")
                self.assertEqual(runtime["last_success"], "2026-11-05T09:00:00+00:00")
                self.assertEqual(runtime["rate_limit_retry_after_seconds"], 600.0)
                self.assertGreater(runtime["rate_limit_cooldown_seconds"], 0)
            finally:
                (
                    radar.linkedin_last_http_request_monotonic,
                    radar.linkedin_rate_limited_until_monotonic,
                    radar.linkedin_last_rate_limit_monotonic,
                    radar.linkedin_rate_limit_streak,
                    radar.linkedin_rate_limit_generation,
                ) = original_rate_state

    def test_run_source_persists_sanitized_429_and_preserves_cooldown(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "jobs.db"
            with closing(sqlite3.connect(db_path)) as conn, conn:
                conn.execute("""
                    CREATE TABLE source_runs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        source TEXT NOT NULL,
                        started_at TEXT NOT NULL,
                        finished_at TEXT NOT NULL,
                        jobs_seen INTEGER NOT NULL,
                        new_jobs INTEGER NOT NULL,
                        error TEXT,
                        run_id TEXT,
                        outcome TEXT,
                        duration_seconds REAL,
                        error_type TEXT,
                        http_status INTEGER,
                        retry_after_seconds REAL,
                        cooldown_seconds INTEGER,
                        rate_limit_detected_at TEXT,
                        requests_attempted INTEGER,
                        responses_received INTEGER,
                        request_exceptions INTEGER,
                        http_2xx INTEGER,
                        http_3xx INTEGER,
                        http_4xx INTEGER,
                        http_5xx INTEGER,
                        http_429 INTEGER,
                        retry_attempts INTEGER,
                        request_duration_ms_total REAL,
                        request_duration_ms_min REAL,
                        request_duration_ms_max REAL,
                        request_latency_buckets_json TEXT,
                        collector_duration_ms REAL,
                        shadow_duration_ms REAL,
                        upsert_duration_ms REAL,
                        evaluation_duration_ms REAL,
                        notification_duration_ms REAL,
                        http_status_counts_json TEXT,
                        pages_attempted INTEGER,
                        pages_succeeded INTEGER,
                        pages_failed INTEGER,
                        boards_attempted INTEGER,
                        boards_succeeded INTEGER,
                        boards_failed INTEGER
                    )
                """)
            response = type(
                "Response",
                (),
                {"status_code": 429, "headers": {"Retry-After": "600"}},
            )()
            error = radar.requests.HTTPError(
                "429 Too Many Requests for https://example.test/jobs?token=must-not-persist",
                response=response,
            )
            original_generation = radar.linkedin_rate_limit_generation
            try:
                radar.linkedin_rate_limit_generation = 0
                detected_at = radar.iso(radar.now() - radar.dt.timedelta(seconds=1))
                source_runtime = {
                    "rate_limited_until": "2026-11-05T10:10:00+00:00",
                    "rate_limit_cooldown_seconds": 600,
                    "rate_limit_retry_after_seconds": 600.0,
                    "rate_limit_detected_at": detected_at,
                }
                collectors = dict(radar.COLLECTORS)
                collectors["linkedin"] = lambda _config: (_ for _ in ()).throw(error)
                with (
                    patch.object(radar, "DB_PATH", db_path),
                    patch.object(radar, "COLLECTORS", collectors),
                    patch.object(radar, "source_state", {"linkedin": source_runtime}),
                    patch.object(radar, "_linkedin_cooldown_remaining", return_value=599.0),
                ):
                    radar.run_source("linkedin", {})
                    with closing(sqlite3.connect(db_path)) as conn, conn:
                        row = conn.execute(
                            """
                            SELECT error, run_id, outcome, duration_seconds, error_type,
                                   http_status, retry_after_seconds, cooldown_seconds,
                                   rate_limit_detected_at
                            FROM source_runs
                            WHERE source='linkedin'
                        """
                        ).fetchone()
                    runtime = radar.source_state["linkedin"]
                self.assertEqual(row[0], "HTTP 429")
                self.assertTrue(row[1])
                self.assertEqual(row[2], "rate_limited")
                self.assertGreaterEqual(row[3], 0.0)
                self.assertEqual(row[4], "HTTPError")
                self.assertEqual(row[5], 429)
                self.assertEqual(row[6], 600.0)
                self.assertEqual(row[7], 600)
                self.assertEqual(row[8], detected_at)
                self.assertNotIn("must-not-persist", row[0])
                rate_limited_until = radar.parse_relative(runtime["rate_limited_until"])
                remaining_seconds = (rate_limited_until - radar.now()).total_seconds()
                self.assertGreaterEqual(remaining_seconds, 598)
                self.assertLessEqual(remaining_seconds, 600)
                self.assertEqual(runtime["rate_limit_cooldown_seconds"], 600)
                self.assertFalse(runtime["running"])
                self.assertEqual(runtime["run_id"], row[1])
            finally:
                radar.linkedin_rate_limit_generation = original_generation


class LinkedInCooldownPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.original_db = radar.DB_PATH
        self.original_state = radar.source_state
        self.original_rate_state = (
            radar.linkedin_last_http_request_monotonic,
            radar.linkedin_rate_limited_until_monotonic,
            radar.linkedin_last_rate_limit_monotonic,
            radar.linkedin_rate_limit_streak,
            radar.linkedin_rate_limit_generation,
        )
        radar.DB_PATH = Path(self.temp_dir.name) / "jobs.db"
        radar.source_state = {}
        radar.linkedin_last_http_request_monotonic = 0.0
        radar.linkedin_rate_limited_until_monotonic = 0.0
        radar.linkedin_last_rate_limit_monotonic = 0.0
        radar.linkedin_rate_limit_streak = 0
        radar.linkedin_rate_limit_generation = 0
        radar.init_db()
        self.addCleanup(self._restore_globals)

    def _restore_globals(self):
        radar.DB_PATH = self.original_db
        radar.source_state = self.original_state
        (
            radar.linkedin_last_http_request_monotonic,
            radar.linkedin_rate_limited_until_monotonic,
            radar.linkedin_last_rate_limit_monotonic,
            radar.linkedin_rate_limit_streak,
            radar.linkedin_rate_limit_generation,
        ) = self.original_rate_state

    def _record_429(self, detected_at, cooldown_seconds, retry_after_seconds=None):
        finished = detected_at + radar.dt.timedelta(seconds=2)
        radar.record_run(
            "linkedin",
            detected_at,
            finished,
            0,
            0,
            "HTTP 429",
            outcome="rate_limited",
            http_status=429,
            retry_after_seconds=retry_after_seconds,
            cooldown_seconds=cooldown_seconds,
            rate_limit_detected_at=radar.iso(detected_at),
            request_metrics={},
        )

    def test_record_run_persists_rate_limit_detection_timestamp(self):
        detected_at = radar.now() - radar.dt.timedelta(minutes=3)
        self._record_429(detected_at, 600, retry_after_seconds=900)

        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            row = conn.execute(
                "SELECT http_status, cooldown_seconds, retry_after_seconds, "
                "rate_limit_detected_at FROM source_runs WHERE source='linkedin'"
            ).fetchone()
        self.assertEqual(row[0:3], (429, 600, 900))
        self.assertEqual(row[3], radar.iso(detected_at))

    def test_startup_restore_reconstructs_active_cooldown_and_streak(self):
        current = radar.now()
        self._record_429(current - radar.dt.timedelta(hours=3), 1200)
        latest = current - radar.dt.timedelta(minutes=20)
        self._record_429(latest, 3000, retry_after_seconds=3000)

        with patch.object(radar.time, "monotonic", return_value=10000.0):
            radar.restore_linkedin_rate_limit_state()
            self.assertEqual(radar.linkedin_rate_limit_streak, 2)
            remaining = radar._linkedin_cooldown_remaining()
            self.assertGreater(remaining, 1790)
            self.assertLess(remaining, 1800)
            runtime = radar.source_state["linkedin"]
            self.assertEqual(runtime["rate_limit_detected_at"], radar.iso(latest))
            self.assertEqual(runtime["rate_limit_cooldown_seconds"], 3000)
            self.assertEqual(runtime["rate_limit_retry_after_seconds"], 3000)
            self.assertGreater(radar.parse_relative(runtime["rate_limited_until"]), radar.now())

    def test_expired_cooldown_still_restores_escalation_until_24h_clean_window(self):
        detected_at = radar.now() - radar.dt.timedelta(hours=3)
        self._record_429(detected_at, 600)

        with patch.object(radar.time, "monotonic", return_value=20000.0):
            radar.restore_linkedin_rate_limit_state()
            self.assertEqual(radar.linkedin_rate_limit_streak, 1)
            self.assertEqual(radar._linkedin_cooldown_remaining(), 0)
            response = type("Response", (), {"status_code": 429, "headers": {}})()
            cooldown = radar._activate_linkedin_rate_limit(response)
            self.assertEqual(radar.linkedin_rate_limit_streak, 2)
            self.assertEqual(cooldown, 600)

    def test_legacy_429_row_without_detection_column_uses_finished_at(self):
        detected_at = radar.now() - radar.dt.timedelta(minutes=4)
        radar.record_run(
            "linkedin",
            detected_at - radar.dt.timedelta(seconds=2),
            detected_at,
            0,
            0,
            "HTTP 429",
            outcome="rate_limited",
            http_status=429,
            cooldown_seconds=900,
        )
        with patch.object(radar.time, "monotonic", return_value=30000.0):
            radar.restore_linkedin_rate_limit_state()
            self.assertEqual(radar.linkedin_rate_limit_streak, 1)
            remaining = radar._linkedin_cooldown_remaining()
            self.assertGreater(remaining, 650)
            self.assertLess(remaining, 661)

    def test_streak_is_cleared_after_a_full_24_hours_without_429(self):
        old = radar.now() - radar.dt.timedelta(
            seconds=radar.LINKEDIN_RATE_LIMIT_STREAK_RESET_SECONDS + 1
        )
        self._record_429(old, 4 * 3600)
        with patch.object(radar.time, "monotonic", return_value=50000.0):
            radar.restore_linkedin_rate_limit_state()
            self.assertEqual(radar.linkedin_rate_limit_streak, 0)
            self.assertEqual(radar._linkedin_cooldown_remaining(), 0)
            self.assertNotIn("rate_limited_until", radar.source_state["linkedin"])

    def test_naukri_429_history_does_not_restore_linkedin_breaker(self):
        detected_at = radar.now() - radar.dt.timedelta(minutes=1)
        finished = detected_at + radar.dt.timedelta(seconds=1)
        radar.record_run(
            "naukri", detected_at, finished, 0, 0, "HTTP 429",
            outcome="rate_limited", http_status=429,
            cooldown_seconds=600,
            rate_limit_detected_at=radar.iso(detected_at),
        )
        radar.restore_linkedin_rate_limit_state()
        self.assertEqual(radar.linkedin_rate_limit_streak, 0)
        self.assertEqual(radar._linkedin_cooldown_remaining(), 0)


class SourceRegistryApiCoverageTests(unittest.TestCase):
    def test_source_status_includes_every_registered_collector(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    conn.execute("""
                        CREATE TABLE source_runs (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            source TEXT NOT NULL,
                            started_at TEXT NOT NULL,
                            finished_at TEXT NOT NULL,
                            jobs_seen INTEGER NOT NULL,
                            new_jobs INTEGER NOT NULL,
                            error TEXT,
                            run_id TEXT,
                            outcome TEXT,
                            duration_seconds REAL,
                            error_type TEXT,
                            http_status INTEGER,
                            retry_after_seconds REAL,
                            cooldown_seconds INTEGER,
                        rate_limit_detected_at TEXT,
                        requests_attempted INTEGER,
                        responses_received INTEGER,
                        request_exceptions INTEGER,
                        http_2xx INTEGER,
                        http_3xx INTEGER,
                        http_4xx INTEGER,
                        http_5xx INTEGER,
                        http_429 INTEGER,
                        retry_attempts INTEGER,
                        request_duration_ms_total REAL,
                        request_duration_ms_min REAL,
                        request_duration_ms_max REAL,
                        request_latency_buckets_json TEXT,
                        collector_duration_ms REAL,
                        shadow_duration_ms REAL,
                        upsert_duration_ms REAL,
                        evaluation_duration_ms REAL,
                        notification_duration_ms REAL,
                        http_status_counts_json TEXT,
                        pages_attempted INTEGER,
                        pages_succeeded INTEGER,
                        pages_failed INTEGER,
                        boards_attempted INTEGER,
                        boards_succeeded INTEGER,
                        boards_failed INTEGER
                        )
                    """)
                with patch.object(
                    radar,
                    "get_config",
                    return_value={"source_enabled": {}},
                ), patch.object(radar, "source_state", {}):
                    payload = radar.source_status()
                self.assertEqual(
                    {item["source"] for item in payload["sources"]},
                    set(radar.SOURCE_NAMES),
                )
                self.assertIn("ashby", {item["source"] for item in payload["sources"]})
            finally:
                radar.DB_PATH = original_db

    def test_latency_summary_includes_ashby(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    conn.execute("""
                        CREATE TABLE jobs (
                            source TEXT NOT NULL,
                            discovery_latency_seconds INTEGER,
                            discovered_at TEXT NOT NULL
                        )
                    """)
                    conn.execute(
                        "INSERT INTO jobs (source, discovery_latency_seconds, discovered_at) "
                        "VALUES (?, ?, ?)",
                        ("ashby", 125, radar.iso(radar.now())),
                    )
                payload = radar.latency_summary(hours=24)
                self.assertIn("ashby", payload["sources"])
                self.assertEqual(payload["sources"]["ashby"]["samples"], 1)
                self.assertEqual(payload["sources"]["ashby"]["p50_seconds"], 125)
            finally:
                radar.DB_PATH = original_db

    def test_dedupe_candidates_includes_ashby_observations(self):
        with TemporaryDirectory() as tmp:
            original_db = radar.DB_PATH
            try:
                radar.DB_PATH = Path(tmp) / "jobs.db"
                with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
                    conn.execute("""
                        CREATE TABLE jobs (
                            id INTEGER PRIMARY KEY,
                            source TEXT NOT NULL,
                            source_job_id TEXT NOT NULL,
                            company TEXT NOT NULL,
                            title TEXT NOT NULL,
                            location TEXT NOT NULL,
                            url TEXT NOT NULL,
                            description TEXT NOT NULL
                        )
                    """)
                    conn.executemany(
                        """
                        INSERT INTO jobs
                        (id, source, source_job_id, company, title, location, url, description)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                1, "linkedin", "li-123", "Example Corp",
                                "Backend Engineer", "Bengaluru, India",
                                "https://www.linkedin.com/jobs/view/123", "Python backend role",
                            ),
                            (
                                2, "ashby", "ashby-example-123", "Example Corp",
                                "Backend Engineer", "Bengaluru, India",
                                "https://jobs.example.com/backend-engineer", "Python backend role",
                            ),
                        ],
                    )
                payload = radar.dedupe_candidates(limit=100)
                self.assertEqual(payload["jobs_considered"], 2)
            finally:
                radar.DB_PATH = original_db


class AshbyCollectorTests(unittest.TestCase):
    def _response(self, payload):
        class Response:
            def raise_for_status(self): return None
            def json(self): return payload
        return Response()

    def _job(self, **overrides):
        item={"id":"role-123","title":"Software Engineer","location":{"name":"Remote - India"},
              "jobUrl":"https://jobs.ashbyhq.com/openai/role-123","descriptionHtml":"<p>Build Python systems.</p>",
              "publishedAt":"2026-10-12T10:20:30.123Z"}
        item.update(overrides)
        return item

    def test_valid_job_normalizes_id_url_and_description(self):
        with patch.object(radar.requests,"get",return_value=self._response({"jobs":[self._job()]})) as req:
            jobs=radar.ashby_collect({"ashby_boards":[{"board":"openai","company":"OpenAI"}]})
        self.assertEqual(len(jobs),1)
        self.assertEqual(jobs[0]["source"],"ashby")
        self.assertEqual(jobs[0]["source_job_id"],"ashby-openai-role-123")
        self.assertEqual(jobs[0]["company"],"OpenAI")
        self.assertEqual(jobs[0]["title"],"Software Engineer")
        self.assertEqual(jobs[0]["location"],"Remote - India")
        self.assertEqual(jobs[0]["url"],"https://jobs.ashbyhq.com/openai/role-123")
        self.assertIn("Build Python systems.",jobs[0]["description"])
        self.assertEqual(jobs[0]["posted_precision"],"minute")
        self.assertEqual(req.call_args.kwargs["timeout"],15)

    def test_uses_direct_application_url_when_available(self):
        apply_url = "https://jobs.ashbyhq.com/openai/role-123/application"
        with patch.object(radar.requests, "get", return_value=self._response({"jobs": [self._job(applyUrl=apply_url)]})):
            jobs = radar.ashby_collect({"ashby_boards": [{"board": "openai", "company": "OpenAI"}]})
        self.assertEqual(jobs[0]["url"], apply_url)

    def test_empty_jobs_list_returns_empty(self):
        with patch.object(radar.requests,"get",return_value=self._response({"jobs":[]})):
            self.assertEqual(radar.ashby_collect({"ashby_boards":[{"board":"openai","company":"OpenAI"}]}),[])

    def test_dotted_board_name_is_supported_by_config_and_collector(self):
        config = radar._default_config()
        config["ashby_boards"] = [{"board": "mistral.ai", "company": "Mistral AI"}]
        config = radar.validate_config(config)
        item = self._job(jobUrl="https://jobs.ashbyhq.com/mistral.ai/role-123")
        with patch.object(radar.requests, "get", return_value=self._response({"jobs": [item]})) as request:
            jobs = radar.ashby_collect(config)
        self.assertEqual(jobs[0]["source_job_id"], "ashby-mistral.ai-role-123")
        self.assertEqual(request.call_args.args[0], "https://api.ashbyhq.com/posting-api/job-board/mistral.ai")

    def test_malformed_board_payload_does_not_discard_good_board(self):
        cfg={"ashby_boards":[{"board":"bad","company":"Bad"},{"board":"good","company":"Good"}]}
        def get(url,**kwargs):
            return self._response({"bad":True}) if "/bad" in url else self._response({"jobs":[self._job(id="ok")]})
        with patch.object(radar.requests,"get",side_effect=get):
            jobs=radar.ashby_collect(cfg)
        self.assertEqual([x["source_job_id"] for x in jobs],["ashby-good-ok"])

    def test_duplicate_ids_are_skipped(self):
        item=self._job()
        with patch.object(radar.requests,"get",return_value=self._response({"jobs":[item,item]})):
            jobs=radar.ashby_collect({"ashby_boards":[{"board":"openai","company":"OpenAI"}]})
        self.assertEqual(len(jobs),1)

    def test_missing_or_invalid_published_at_stays_unknown(self):
        self.assertEqual(radar._parse_ashby_published_at(None),(None,"unknown"))
        self.assertEqual(radar._parse_ashby_published_at("bad"),(None,"unknown"))
        item=self._job(publishedAt=None,updatedAt="2026-10-12T10:20:30Z")
        with patch.object(radar.requests,"get",return_value=self._response({"jobs":[item]})):
            jobs=radar.ashby_collect({"ashby_boards":[{"board":"openai","company":"OpenAI"}]})
        self.assertIsNone(jobs[0]["source_posted_at"])
        self.assertEqual(jobs[0]["posted_precision"],"unknown")

    def test_all_boards_failed_raises_source_error(self):
        with patch.object(radar.requests,"get",side_effect=RuntimeError("fixture failure")):
            with self.assertRaisesRegex(RuntimeError,"All configured Ashby boards failed"):
                radar.ashby_collect({"ashby_boards":[{"board":"bad","company":"Bad"}]})

    def test_v11_migration_forces_ashby_off(self):
        defaults={"config_version":11,"source_enabled":{"linkedin":True,"naukri":True,"instahyre":False,"greenhouse":False,"ashby":False},
                  "poll_seconds":{"linkedin":180,"naukri":300,"instahyre":600,"greenhouse":900,"ashby":1800},
                  "ashby_boards":[{"board":"openai","company":"OpenAI"}]}
        old={"config_version":10,"source_enabled":{"linkedin":True,"naukri":True,"instahyre":False,"greenhouse":False,"ashby":True},
             "poll_seconds":{"ashby":90}}
        migrated=_merge_config(defaults,old)
        self.assertEqual(migrated["config_version"],11)
        self.assertFalse(migrated["source_enabled"]["ashby"])
        self.assertEqual(migrated["ashby_boards"],defaults["ashby_boards"])

    def test_board_allowlist_rejects_duplicate_or_unsafe_names(self):
        base={**BASE_CONFIG,"source_enabled":{"linkedin":True,"naukri":True,"instahyre":False,"greenhouse":False,"ashby":False},
              "ashby_boards":[{"board":"safe","company":"OpenAI"},{"board":"SAFE","company":"Duplicate"}]}
        with self.assertRaises(radar.HTTPException): radar.validate_config(base)
        with self.assertRaises(radar.HTTPException):
            radar.validate_config({**BASE_CONFIG,"ashby_boards":[{"board":"../unsafe","company":"Bad"}]})



class InitialSourceBaselineMarkerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.original_db = radar.DB_PATH
        radar.DB_PATH = Path(self.temp_dir.name) / "baseline.sqlite3"
        self.addCleanup(setattr, radar, "DB_PATH", self.original_db)
        radar.init_db()

    def _job(self, source, source_id, url=None, discovered_at=None):
        job = radar.normalize_job(
            source,
            source_id,
            "Baseline Example",
            "Software Engineer",
            "Bengaluru, India",
            url or f"https://example.invalid/{source}/{source_id}",
            None,
            "unknown",
            "Build Python backend APIs and services. 2 years of professional experience required.",
        )
        if discovered_at:
            job["discovered_at"] = radar.iso(discovered_at)
        return job

    def _flag(self, source, source_id):
        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            row = conn.execute(
                "SELECT source_initial_baseline FROM jobs WHERE source=? AND source_job_id=?",
                (source, source_id),
            ).fetchone()
        return int(row[0])

    def _record_source_run(self, source, started_at, outcome):
        radar.record_run(
            source,
            started_at,
            radar.now(),
            1,
            1,
            None if outcome == "success" else "partial source scan",
            run_id=f"{source}-{outcome}-{started_at.timestamp()}",
            outcome=outcome,
            duration_seconds=1.0,
        )

    def test_lever_partial_initial_runs_are_marked_before_user_evaluation_then_success_completes_baseline(self):
        first_start = radar.now() - radar.dt.timedelta(seconds=2)
        first_job = self._job(
            "lever", "posting-one",
            discovered_at=first_start + radar.dt.timedelta(seconds=1),
        )
        radar.upsert_jobs(
            [first_job],
            BASE_CONFIG,
            source_run_started_at=first_start,
        )
        self.assertEqual(self._flag("lever", "posting-one"), 1)

        # A partial run is not a successful baseline; new items on the next
        # partial cycle are also marked before per-user evaluation refresh.
        self._record_source_run("lever", first_start, "partial_failed")
        second_start = radar.now() - radar.dt.timedelta(seconds=1)
        second_job = self._job(
            "lever", "posting-two",
            discovered_at=second_start + radar.dt.timedelta(milliseconds=100),
        )
        radar.upsert_jobs(
            [second_job],
            BASE_CONFIG,
            source_run_started_at=second_start,
        )
        self.assertEqual(self._flag("lever", "posting-two"), 1)

        # The first successful run completes the baseline. Later postings are
        # not initial inventory and remain eligible for ordinary user alerts.
        self._record_source_run("lever", second_start, "success")
        third_start = radar.now() - radar.dt.timedelta(seconds=1)
        third_job = self._job(
            "lever", "posting-three",
            discovered_at=third_start + radar.dt.timedelta(milliseconds=100),
        )
        radar.upsert_jobs(
            [third_job],
            BASE_CONFIG,
            source_run_started_at=third_start,
        )
        self.assertEqual(self._flag("lever", "posting-three"), 0)

    def test_existing_cross_source_canonical_opportunity_is_not_baseline_suppressed(self):
        old_start = radar.now() - radar.dt.timedelta(hours=1)
        shared_url = "https://example.invalid/shared-opportunity"
        radar.upsert_jobs(
            [self._job("greenhouse", "existing-1", url=shared_url, discovered_at=old_start)],
            BASE_CONFIG,
        )
        run_start = radar.now() - radar.dt.timedelta(seconds=1)
        radar.upsert_jobs(
            [self._job(
                "lever",
                "same-opportunity",
                url=shared_url,
                discovered_at=run_start + radar.dt.timedelta(milliseconds=100),
            )],
            BASE_CONFIG,
            source_run_started_at=run_start,
        )
        # Only the new Lever source row is initial inventory. The older
        # Greenhouse row for the same canonical opportunity stays untouched.
        self.assertEqual(self._flag("lever", "same-opportunity"), 1)
        self.assertEqual(self._flag("greenhouse", "existing-1"), 0)
        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            canonical_ids = conn.execute(
                "SELECT COUNT(DISTINCT canonical_opportunity_id) FROM jobs"
            ).fetchone()[0]
        self.assertEqual(canonical_ids, 1)

    def test_baseline_policy_does_not_change_naukri_or_other_sources(self):
        start = radar.now() - radar.dt.timedelta(seconds=1)
        jobs = [
            self._job("naukri", "naukri-one", discovered_at=start + radar.dt.timedelta(milliseconds=100)),
            self._job("greenhouse", "greenhouse-one", discovered_at=start + radar.dt.timedelta(milliseconds=100)),
        ]
        radar.upsert_jobs(jobs, BASE_CONFIG, source_run_started_at=start)
        self.assertEqual(self._flag("naukri", "naukri-one"), 0)
        self.assertEqual(self._flag("greenhouse", "greenhouse-one"), 0)

    def test_legacy_jobs_table_migration_adds_baseline_column_default_zero(self):
        with TemporaryDirectory() as tmp:
            database = Path(tmp) / "legacy.sqlite3"
            with closing(sqlite3.connect(database)) as conn, conn:
                conn.execute("""
                    CREATE TABLE jobs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        source TEXT NOT NULL,
                        source_job_id TEXT NOT NULL,
                        company TEXT NOT NULL,
                        title TEXT NOT NULL,
                        location TEXT NOT NULL,
                        url TEXT NOT NULL,
                        source_posted_at TEXT,
                        posted_precision TEXT NOT NULL DEFAULT 'unknown',
                        discovered_at TEXT NOT NULL,
                        discovery_latency_seconds INTEGER,
                        description TEXT NOT NULL DEFAULT '',
                        first_seen_at TEXT NOT NULL,
                        last_seen_at TEXT NOT NULL,
                        UNIQUE(source, source_job_id)
                    )
                """)
                conn.execute(
                    "INSERT INTO jobs(source,source_job_id,company,title,location,url,discovered_at,first_seen_at,last_seen_at) "
                    "VALUES('naukri','legacy','Acme','Engineer','India','https://example.invalid/legacy',"
                    "'2026-11-07T00:00:00+00:00','2026-11-07T00:00:00+00:00','2026-11-07T00:00:00+00:00')"
                )
            original = radar.DB_PATH
            try:
                radar.DB_PATH = database
                radar.init_db()
                with closing(sqlite3.connect(database)) as conn, conn:
                    columns = {
                        row[1] for row in conn.execute("PRAGMA table_info(jobs)")
                    }
                    value = conn.execute(
                        "SELECT source_initial_baseline, experience_extraction_version "
                        "FROM jobs WHERE source_job_id='legacy'"
                    ).fetchone()
                self.assertIn("source_initial_baseline", columns)
                self.assertEqual(value[0], 0)
                self.assertIn("experience_extraction_version", columns)
                # Adding the column does not run extraction on the legacy description.
                self.assertEqual(value[1], 1)
            finally:
                radar.DB_PATH = original






class LeverCollectorTests(unittest.TestCase):
    def _response(self, payload, status_code=200):
        class Response:
            def __init__(self, value, status):
                self.value = value
                self.status_code = status

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise radar.requests.HTTPError(f"HTTP {self.status_code}")

            def json(self):
                return self.value

        return Response(payload, status_code)

    def _job(self, **overrides):
        item = {
            "id": "posting-123",
            "text": "Software Engineer",
            "categories": {
                "location": "Bengaluru, India",
                "allLocations": ["Bengaluru, India", "Remote - India"],
                "team": "Engineering",
                "department": "Product",
                "commitment": "Fulltime",
                "level": "Mid-Level",
            },
            "hostedUrl": "https://jobs.lever.co/example/posting-123",
            "applyUrl": "https://jobs.lever.co/example/posting-123/apply",
            "descriptionPlain": "Build Python APIs and distributed systems.",
            "workplaceType": "hybrid",
            "salaryRange": {"currency": "INR", "min": 1000000, "max": 1800000},
            "createdAt": 1790000000000,
        }
        item.update(overrides)
        return item

    def _collect_with_metrics(self, config, side_effect):
        radar._begin_source_run_metrics("lever")
        try:
            with patch.object(radar.requests, "get", side_effect=side_effect) as request:
                jobs = radar.lever_collect(config)
            metrics = radar._finish_source_run_metrics("lever")
            return jobs, metrics, request
        except Exception:
            radar._finish_source_run_metrics("lever")
            raise

    def test_public_global_board_normalizes_documented_fields_and_keeps_timestamp_unknown(self):
        config = {"lever_boards": [{"site": "example", "company": "Example Labs"}]}
        jobs, metrics, request = self._collect_with_metrics(
            config,
            lambda url, **kwargs: self._response([self._job()]),
        )

        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job["source"], "lever")
        self.assertEqual(job["source_job_id"], "lever-global-example-posting-123")
        self.assertEqual(job["company"], "Example Labs")
        self.assertEqual(job["title"], "Software Engineer")
        self.assertEqual(job["location"], "Bengaluru, India")
        self.assertEqual(job["url"], "https://jobs.lever.co/example/posting-123")
        self.assertIn("Build Python APIs", job["description"])
        self.assertIn("Team: Engineering", job["description"])
        self.assertIn("Workplace type: hybrid", job["description"])
        self.assertEqual(job["source_details"]["salary_range"]["currency"], "INR")
        self.assertIsNone(job["source_posted_at"])
        self.assertEqual(job["posted_precision"], "unknown")
        self.assertIsNone(job["discovery_latency_seconds"])

        args, kwargs = request.call_args
        self.assertEqual(args[0], "https://api.lever.co/v0/postings/example")
        self.assertEqual(kwargs["params"], {"mode": "json", "limit": 100, "skip": 0})
        self.assertEqual(kwargs["timeout"], 20)
        self.assertEqual(kwargs["headers"]["Accept"], "application/json")
        self.assertNotIn("Authorization", kwargs["headers"])
        self.assertEqual(metrics["pages_attempted"], 1)
        self.assertEqual(metrics["pages_succeeded"], 1)
        self.assertEqual(metrics["boards_attempted"], 1)
        self.assertEqual(metrics["boards_succeeded"], 1)

    def test_eu_instance_uses_eu_api_and_hosted_domain(self):
        item = self._job(hostedUrl="https://jobs.eu.lever.co/example/posting-123")
        jobs, _, request = self._collect_with_metrics(
            {"lever_boards": [{"site": "example", "company": "Example EU", "instance": "eu"}]},
            lambda url, **kwargs: self._response([item]),
        )
        self.assertEqual(request.call_args.args[0], "https://api.eu.lever.co/v0/postings/example")
        self.assertEqual(jobs[0]["source_job_id"], "lever-eu-example-posting-123")
        self.assertEqual(jobs[0]["url"], "https://jobs.eu.lever.co/example/posting-123")

    def test_paginates_until_a_short_page_and_deduplicates_ids(self):
        first_page = [self._job(id=f"posting-{i}") for i in range(100)]
        second_page = [self._job(id="posting-100"), self._job(id="posting-100")]
        def get(url, **kwargs):
            return self._response(first_page if kwargs["params"]["skip"] == 0 else second_page)

        jobs, metrics, request = self._collect_with_metrics(
            {"lever_boards": [{"site": "example", "company": "Example Labs"}]},
            get,
        )
        self.assertEqual(len(jobs), 101)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(
            [call.kwargs["params"]["skip"] for call in request.call_args_list],
            [0, 100],
        )
        self.assertEqual(metrics["pages_attempted"], 2)
        self.assertEqual(metrics["pages_succeeded"], 2)
        self.assertEqual(metrics["pages_failed"], 0)

    def test_partial_page_failure_retains_previous_page_jobs_and_reports_page_failure(self):
        first_page = [self._job(id=f"posting-{i}") for i in range(100)]
        def get(url, **kwargs):
            if kwargs["params"]["skip"] == 0:
                return self._response(first_page)
            raise radar.requests.Timeout("simulated page timeout")

        jobs, metrics, _ = self._collect_with_metrics(
            {"lever_boards": [{"site": "example", "company": "Example Labs"}]},
            get,
        )
        self.assertEqual(len(jobs), 100)
        self.assertEqual(metrics["pages_attempted"], 2)
        self.assertEqual(metrics["pages_succeeded"], 1)
        self.assertEqual(metrics["pages_failed"], 1)
        self.assertEqual(metrics["boards_succeeded"], 1)
        self.assertEqual(metrics["boards_failed"], 0)

    def test_failed_board_does_not_discard_successful_board(self):
        def get(url, **kwargs):
            if "/bad" in url:
                raise radar.requests.HTTPError("404 board not found")
            return self._response([self._job(id="good-posting")])

        jobs, metrics, _ = self._collect_with_metrics(
            {"lever_boards": [
                {"site": "bad", "company": "Bad Board"},
                {"site": "good", "company": "Good Board"},
            ]},
            get,
        )
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["company"], "Good Board")
        self.assertEqual(jobs[0]["source_job_id"], "lever-global-good-good-posting")
        self.assertEqual(metrics["boards_attempted"], 2)
        self.assertEqual(metrics["boards_succeeded"], 1)
        self.assertEqual(metrics["boards_failed"], 1)

    def test_rejects_malformed_response_when_all_boards_fail(self):
        with self.assertRaisesRegex(RuntimeError, "All configured Lever boards failed"):
            self._collect_with_metrics(
                {"lever_boards": [{"site": "bad", "company": "Bad Board"}]},
                lambda url, **kwargs: self._response({"jobs": []}),
            )

    def test_untrusted_hosted_url_is_replaced_with_canonical_lever_url(self):
        item = self._job(hostedUrl="https://attacker.example/collect")
        jobs, _, _ = self._collect_with_metrics(
            {"lever_boards": [{"site": "example", "company": "Example Labs"}]},
            lambda url, **kwargs: self._response([item]),
        )
        self.assertEqual(jobs[0]["url"], "https://jobs.lever.co/example/posting-123")

    def test_pagination_is_bounded_to_five_full_pages_per_board(self):
        def get(url, **kwargs):
            page_start = kwargs["params"]["skip"]
            full_page = [
                self._job(id=f"posting-{page_start + index}")
                for index in range(radar.LEVER_PAGE_SIZE)
            ]
            return self._response(full_page)

        jobs, metrics, request = self._collect_with_metrics(
            {"lever_boards": [{"site": "example", "company": "Example Labs"}]},
            get,
        )
        self.assertEqual(request.call_count, radar.LEVER_MAX_PAGES_PER_BOARD)
        self.assertEqual(len(jobs), radar.LEVER_PAGE_SIZE * radar.LEVER_MAX_PAGES_PER_BOARD)
        self.assertEqual(metrics["pages_attempted"], radar.LEVER_MAX_PAGES_PER_BOARD)
        self.assertEqual(metrics["pages_succeeded"], radar.LEVER_MAX_PAGES_PER_BOARD)

    def test_unsafe_posting_id_is_skipped_without_url_construction(self):
        item = self._job(id="../other-company/secret")
        jobs, _, _ = self._collect_with_metrics(
            {"lever_boards": [{"site": "example", "company": "Example Labs"}]},
            lambda url, **kwargs: self._response([item]),
        )
        self.assertEqual(jobs, [])

    def test_hosted_url_path_traversal_falls_back_to_safe_canonical_url(self):
        item = self._job(hostedUrl="https://jobs.lever.co/example/../other-company/posting-123")
        jobs, _, _ = self._collect_with_metrics(
            {"lever_boards": [{"site": "example", "company": "Example Labs"}]},
            lambda url, **kwargs: self._response([item]),
        )
        self.assertEqual(jobs[0]["url"], "https://jobs.lever.co/example/posting-123")

    def test_no_public_boards_configured_is_a_clear_source_error(self):
        with self.assertRaisesRegex(RuntimeError, "no public lever_boards"):
            radar.lever_collect({"lever_boards": []})


class LeverInitialSnapshotBaselineTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.original_db = radar.DB_PATH
        radar.DB_PATH = Path(self.temp_dir.name) / "jobs.db"
        self.addCleanup(setattr, radar, "DB_PATH", self.original_db)
        radar.init_db()
        self.config = {
            **BASE_CONFIG,
            "require_explicit_experience_for_alerts": False,
            "notifications_enabled": True,
        }

    def _job(self, source_id):
        return radar.normalize_job(
            "lever",
            source_id,
            "Example Labs",
            "Software Engineer",
            "Bengaluru, India",
            f"https://jobs.lever.co/example/{source_id}",
            None,
            "unknown",
            COMPLETE_ALERT_DESCRIPTION + " Requires 2 years of professional experience.",
        )

    def _ledger_rows(self):
        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            return conn.execute(
                "SELECT nl.canonical_opportunity_id, nl.status, nl.baseline_suppressed, "
                "j.source, j.source_job_id "
                "FROM notification_ledger nl "
                "JOIN jobs j ON j.canonical_opportunity_id=nl.canonical_opportunity_id "
                "ORDER BY j.source_job_id"
            ).fetchall()

    def _record(self, started_at, outcome):
        radar.record_run(
            "lever",
            started_at,
            radar.now(),
            1,
            1,
            "partial source scan" if outcome != "success" else None,
            run_id=f"lever-{outcome}-{started_at.timestamp()}",
            outcome=outcome,
            duration_seconds=1.0,
        )

    def test_first_inventory_and_partial_runs_are_durable_baseline_not_alerts(self):
        first_started = radar.now() - radar.dt.timedelta(seconds=2)
        radar.upsert_jobs([self._job("posting-one")], self.config)
        self.assertEqual(
            radar.suppress_initial_source_snapshot_alerts("lever", first_started),
            1,
        )
        radar.refresh_job_evaluations(self.config)
        radar.refresh_notification_decisions(self.config)
        rows = self._ledger_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1:3], ("suppressed", 1))

        # A partial first run does not complete the source baseline. New rows
        # from another partial scan are also inventory, not alert candidates.
        self._record(first_started, "partial_failed")
        second_started = radar.now() - radar.dt.timedelta(seconds=1)
        radar.upsert_jobs([self._job("posting-two")], self.config)
        self.assertEqual(
            radar.suppress_initial_source_snapshot_alerts("lever", second_started),
            1,
        )
        radar.refresh_job_evaluations(self.config)
        radar.refresh_notification_decisions(self.config)
        rows = self._ledger_rows()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row[1] == "suppressed" and row[2] == 1 for row in rows))

        # Once a successful source run is persisted, later new jobs must follow
        # normal matching and notification rules.
        self._record(second_started, "success")
        third_started = radar.now() - radar.dt.timedelta(seconds=1)
        radar.upsert_jobs([self._job("posting-three")], self.config)
        self.assertEqual(
            radar.suppress_initial_source_snapshot_alerts("lever", third_started),
            0,
        )
        radar.refresh_job_evaluations(self.config)
        radar.refresh_notification_decisions(self.config)
        rows = self._ledger_rows()
        third = next(row for row in rows if row[4] == "posting-three")
        self.assertEqual(third[1:3], ("queued", 0))

    def test_initial_baseline_does_not_suppress_existing_canonical_opportunity(self):
        old_started = radar.now() - radar.dt.timedelta(hours=1)
        old_job = radar.normalize_job(
            "greenhouse", "gh-existing", "Example Labs", "Software Engineer",
            "Bengaluru, India", "https://jobs.lever.co/example/shared-posting",
            None, "unknown", "Python backend APIs",
        )
        old_job["discovered_at"] = radar.iso(old_started)
        radar.upsert_jobs([old_job], self.config)

        new_started = radar.now() - radar.dt.timedelta(seconds=1)
        lever_job = self._job("shared-posting")
        lever_job["url"] = old_job["url"]
        lever_job["discovered_at"] = radar.iso(new_started)
        radar.upsert_jobs([lever_job], self.config)

        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            rows = conn.execute(
                "SELECT COUNT(DISTINCT canonical_opportunity_id), "
                "MIN(first_seen_at), MAX(first_seen_at) FROM jobs"
            ).fetchone()
        self.assertEqual(rows[0], 1)
        self.assertLess(
            radar.parse_relative(rows[1]),
            new_started,
        )
        self.assertEqual(
            radar.suppress_initial_source_snapshot_alerts("lever", new_started),
            0,
        )
        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            flag = conn.execute(
                "SELECT baseline_suppressed FROM notification_ledger"
            ).fetchone()[0]
        self.assertEqual(flag, 0)

    def test_other_sources_are_never_baselined_by_lever_policy(self):
        started = radar.now() - radar.dt.timedelta(seconds=1)
        self.assertEqual(
            radar.suppress_initial_source_snapshot_alerts("naukri", started),
            0,
        )

    def test_legacy_notification_ledger_migration_adds_baseline_flag(self):
        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "legacy.db"
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("""
                    CREATE TABLE notification_ledger (
                        canonical_opportunity_id INTEGER PRIMARY KEY,
                        status TEXT NOT NULL,
                        candidate_job_id INTEGER,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        decision_reason_json TEXT NOT NULL DEFAULT '[]',
                        attempt_count INTEGER NOT NULL DEFAULT 0,
                        next_attempt_at TEXT,
                        claimed_at TEXT,
                        sent_at TEXT,
                        last_error TEXT
                    )
                """)
                conn.execute(
                    "INSERT INTO notification_ledger "
                    "(canonical_opportunity_id,status,created_at,updated_at) "
                    "VALUES (1,'pending','2026-11-01T00:00:00+00:00','2026-11-01T00:00:00+00:00')"
                )
            original = radar.DB_PATH
            try:
                radar.DB_PATH = db
                radar.init_db()
                with closing(sqlite3.connect(db)) as conn, conn:
                    columns = {row[1] for row in conn.execute("PRAGMA table_info(notification_ledger)")}
                    value = conn.execute(
                        "SELECT status, baseline_suppressed FROM notification_ledger "
                        "WHERE canonical_opportunity_id=1"
                    ).fetchone()
                self.assertIn("baseline_suppressed", columns)
                self.assertEqual(value, ("pending", 0))
            finally:
                radar.DB_PATH = original


class LeverConfigTests(unittest.TestCase):
    def test_v12_migration_forces_lever_off_even_if_old_config_enabled_it(self):
        defaults = {
            "config_version": 12,
            "source_enabled": {"linkedin": True, "naukri": True, "instahyre": False,
                               "greenhouse": False, "ashby": False, "lever": False},
            "poll_seconds": {"linkedin": 180, "naukri": 300, "instahyre": 600,
                             "greenhouse": 900, "ashby": 1800, "lever": 1800},
            "lever_boards": [],
        }
        previous = {
            "config_version": 11,
            "source_enabled": {"linkedin": True, "naukri": True, "lever": True},
            "poll_seconds": {"lever": 300},
            "lever_boards": [{"site": "example", "company": "Example Labs"}],
        }
        merged = radar._merge_config(defaults, previous)
        self.assertEqual(merged["config_version"], 12)
        self.assertFalse(merged["source_enabled"]["lever"])
        self.assertEqual(
            merged["lever_boards"],
            [{"site": "example", "company": "Example Labs"}],
        )
        self.assertEqual(merged["poll_seconds"]["lever"], 300)

    def test_config_validation_accepts_allowlisted_global_and_eu_sites(self):
        config = {**BASE_CONFIG, "lever_boards": [
            {"site": "example-global", "company": "Example Global"},
            {"site": "example-eu", "company": "Example EU", "instance": "eu"},
        ]}
        validated = radar.validate_config(config)
        self.assertEqual(validated["lever_boards"][0]["instance"], "global")
        self.assertEqual(validated["lever_boards"][1]["instance"], "eu")
        self.assertFalse(validated["source_enabled"]["lever"])
        self.assertEqual(validated["poll_seconds"]["lever"], 1800)

    def test_config_validation_keeps_board_interval_overrides(self):
        config = {**BASE_CONFIG, "source_enabled": {"lever": True}, "lever_boards": [
            {"site": "example", "company": "Example Global"},
        ], "poll_seconds": {"lever": 1800, "lever/global:example": 90}}
        validated = radar.validate_config(config)
        self.assertEqual(validated["poll_seconds"]["lever"], 1800)
        self.assertEqual(radar.board_scheduler.configured_boards(validated)[0]["poll_interval_seconds"], 90)
        with self.assertRaises(radar.HTTPException):
            radar.validate_config({**config, "poll_seconds": {"lever/global:example": 59}})

    def test_config_validation_rejects_duplicate_sites_and_invalid_instance(self):
        base = {**BASE_CONFIG, "lever_boards": [
            {"site": "Example", "company": "Example A"},
            {"site": "example", "company": "Example B"},
        ]}
        with self.assertRaises(radar.HTTPException):
            radar.validate_config(base)
        invalid_instance = {**BASE_CONFIG, "lever_boards": [
            {"site": "example", "company": "Example", "instance": "unknown"},
        ]}
        with self.assertRaises(radar.HTTPException):
            radar.validate_config(invalid_instance)

    def test_config_validation_rejects_unsafe_site_name(self):
        with self.assertRaises(radar.HTTPException):
            radar.validate_config({**BASE_CONFIG, "lever_boards": [
                {"site": "../unsafe", "company": "Bad"},
            ]})
class WorkdayCollectorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self._db_patch = patch.object(radar, "DB_PATH", Path(self._tmp.name) / "workday-test.sqlite3")
        self._db_patch.start()
        radar.init_db()
        self._prior_workday_runtime = dict(radar.source_state.get("workday", {}))
        radar.source_state["workday"] = {}

    def tearDown(self):
        radar.source_state["workday"] = self._prior_workday_runtime
        self._db_patch.stop()
        self._tmp.cleanup()

    def test_board_url_parser_derives_tenant_cluster_and_site(self):
        parsed = radar._parse_workday_board_url(
            "https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite/"
        )
        self.assertEqual(parsed["tenant"], "nvidia")
        self.assertEqual(parsed["cluster"], "5")
        self.assertEqual(parsed["site"], "NVIDIAExternalCareerSite")
        self.assertEqual(
            parsed["url"],
            "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite",
        )

    def test_workday_reuses_successful_details_on_the_next_scheduled_poll(self):
        url = "https://cisco.wd5.myworkdayjobs.com/Cisco_Careers"
        config = {"workday_boards": [{"url": url, "company": "Cisco"}]}
        listing = Mock(status_code=200)
        listing.json.return_value = {"total": 1, "jobPostings": [{
            "title": "Software Engineer", "externalPath": "/job/Software-Engineer_123",
            "locationsText": "Bengaluru", "postedOn": "Posted Today",
        }]}
        detail = Mock(status_code=200)
        detail.json.return_value = {"jobPostingInfo": {
            "jobReqId": "123", "location": "Bengaluru, India",
            "jobDescription": "<p>Requires three (3) years of Python development.</p>",
        }}
        with patch.object(radar.requests, "post", return_value=listing), patch.object(
            radar.requests, "get", return_value=detail,
        ) as get:
            first, = radar.workday_collect(config)
            radar.upsert_jobs([first])
            second, = radar.workday_collect(config)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(second["source_job_id"], first["source_job_id"])
        self.assertEqual(second["description"], first["description"])
        self.assertEqual(second["location"], "Bengaluru, India")
        self.assertEqual(second["source_details"]["details_fetched_at"], first["source_details"]["details_fetched_at"])

    def test_board_url_parser_rejects_non_workday_or_unsafe_urls(self):
        for value in (
            "http://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite",
            "https://nvidia.example.com/NVIDIAExternalCareerSite",
            "https://nvidia.wd5.myworkdayjobs.com/site/job/123",
            "https://user@nvidia.wd5.myworkdayjobs.com/site",
            "https://nvidia.wd5.myworkdayjobs.com/site?search=secret",
        ):
            with self.subTest(value=value):
                self.assertIsNone(radar._parse_workday_board_url(value))

    def test_config_keeps_workday_opt_in_and_validates_employer_boards(self):
        validated = radar.validate_config({
            **BASE_CONFIG,
            "workday_boards": [{
                "url": "https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite",
                "company": "NVIDIA",
            }],
        })
        self.assertEqual(validated["workday_boards"], [{
            "url": "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite",
            "company": "NVIDIA",
        }])
        self.assertFalse(validated["source_enabled"]["workday"])
        self.assertEqual(validated["poll_seconds"]["workday"], 120)
        with self.assertRaises(radar.HTTPException):
            radar.validate_config({
                **BASE_CONFIG,
                "workday_boards": [{"url": "https://evil.example/jobs", "company": "Evil"}],
            })

    def test_config_v13_migrates_workday_to_disabled(self):
        defaults = {
            "config_version": 13,
            "source_enabled": {"workday": False, "linkedin": True},
            "poll_seconds": {"workday": 120, "linkedin": 180},
            "workday_boards": [],
        }
        prior = {
            "config_version": 12,
            "source_enabled": {"workday": True, "linkedin": True},
            "poll_seconds": {"linkedin": 180},
        }
        merged = radar._merge_config(defaults, prior)
        self.assertFalse(merged["source_enabled"]["workday"])
        self.assertEqual(merged["poll_seconds"]["workday"], 120)
        self.assertEqual(merged["workday_boards"], [])

    def test_collector_pages_board_bounds_details_and_preserves_unknown_post_time(self):
        board_url = "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"
        first_page = [{
            "title": "Software Engineer",
            "externalPath": "/job/US-California/Software-Engineer_JR12345",
            "locationsText": "2 Locations",
            "postedOn": "Posted Today",
            "bulletFields": ["JR12345"],
        }] + [{
            "title": f"Sales Consultant {index}",
            "externalPath": f"/job/US-California/Sales-Consultant_{index}",
            "locationsText": "California",
            "postedOn": "Posted 2 Days Ago",
            "bulletFields": [f"REQ-{index}"],
        } for index in range(19)]
        post_calls = []
        get_calls = []

        class Response:
            status_code = 200
            def __init__(self, payload): self.payload = payload
            def raise_for_status(self): return None
            def json(self): return self.payload

        def fake_post(source, url, *, json_body, headers, timeout, **kwargs):
            self.assertEqual(source, "workday")
            post_calls.append((url, dict(json_body)))
            if json_body["offset"] == 0:
                return Response({"jobPostings": first_page, "total": 2000})
            return Response({"jobPostings": [], "total": 2000})

        def fake_get(url, *, params=None, headers=None, timeout=20):
            get_calls.append(url)
            slug = url.rsplit("/", 1)[-1]
            requisition = slug.rsplit("_", 1)[-1]
            title = "Software Engineer" if requisition == "JR12345" else f"Sales Consultant {requisition}"
            return Response({"jobPostingInfo": {
                "title": title,
                "jobReqId": requisition,
                "jobPostingId": slug,
                "externalUrl": "https://attacker.example/replace-me",
                "location": "California, United States",
                "additionalLocations": ["Remote, United States"],
                "jobDescription": "<p>Build software using Python and React.</p>",
                "postedOn": "Posted Today",
                "startDate": "2026-11-08",
                "timeType": "Full time",
            }})

        config = {
            "workday_boards": [{"url": board_url, "company": "NVIDIA"}],
            "target_roles": ["software engineer"],
            "title_exclude": ["senior"],
            "locations": ["California, United States"],
            "remote_only": False,
        }
        def tracked_get(source, url, **kwargs):
            self.assertEqual(source, "workday")
            return fake_get(url, params=kwargs.get("params"), headers=kwargs.get("headers"), timeout=kwargs.get("timeout", 20))

        with patch.object(
            radar, "_tracked_source_post", side_effect=fake_post
        ), patch.object(radar, "_tracked_source_get", side_effect=tracked_get), patch.object(
            radar.time, "sleep", return_value=None
        ):
            jobs = radar.workday_collect(config)

        self.assertEqual([call[1]["offset"] for call in post_calls], [0, 20])
        self.assertEqual(len(get_calls), 20)
        self.assertEqual(len(jobs), 20)
        software_job = next(job for job in jobs if job["title"] == "Software Engineer")
        self.assertEqual(software_job["source_job_id"], "workday-nvidia-NVIDIAExternalCareerSite-JR12345")
        self.assertEqual(software_job["url"], board_url + first_page[0]["externalPath"])
        self.assertNotIn("attacker.example", software_job["url"])
        self.assertEqual(software_job["location"], "California, United States")
        self.assertEqual(software_job["source_details"]["additional_locations"], ["Remote, United States"])
        self.assertIn("Python and React", software_job["description"])
        self.assertIsNone(software_job["source_posted_at"])
        self.assertEqual(software_job["posted_precision"], "unknown")
        self.assertEqual(software_job["source_details"]["posted_on_label"], "Posted Today")
        self.assertEqual(software_job["source_details"]["start_date"], "2026-11-08")
        self.assertTrue(software_job["source_details"]["details_fetched"])
        self.assertTrue(jobs[10]["source_details"]["details_fetched"])
        # The reported 2,000 total is capped/ambiguous. This is never marked
        # complete; the cursor stops and exposes the need for facet subdivision.
        self.assertEqual(
            radar.source_state["workday"]["pending_board_states"]["nvidia:NVIDIAExternalCareerSite"]["truncated_reason"],
            "empty_page_before_reported_total_cap_requires_review",
        )
        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM workday_board_poll_state").fetchone()[0],
                0,
            )  # Pending cursor is not persisted before the job upsert transaction.
        radar._workday_commit_pending_board_states()
        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            row = conn.execute(
                "SELECT next_inventory_offset,inventory_complete,truncated_reason FROM workday_board_poll_state WHERE board_key=?",
                ("nvidia:NVIDIAExternalCareerSite",),
            ).fetchone()
        self.assertEqual(row, (0, 0, "empty_page_before_reported_total_cap_requires_review"))

    def test_workday_freshness_page_runs_every_cycle_but_inventory_cursor_is_throttled(self):
        board_url = "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"
        board_key = "nvidia:NVIDIAExternalCareerSite"
        now = radar.now()
        radar._workday_set_board_poll_state(board_key, {
            "next_inventory_offset": 40,
            "last_inventory_attempt_at": radar.iso(now - radar.dt.timedelta(minutes=5)),
            "last_full_inventory_at": None,
            "reported_total": 500,
            "facets": [],
            "inventory_complete": False,
            "truncated_reason": None,
        })
        calls = []
        class Response:
            status_code = 200
            def __init__(self, postings): self.postings = postings
            def raise_for_status(self): return None
            def json(self): return {"jobPostings": self.postings, "total": 500, "facets": []}
        def fake_post(source, url, *, json_body, **kwargs):
            calls.append(json_body["offset"])
            postings = ([{
                "title": f"Inventory Engineer {index}",
                "externalPath": f"/job/US-California/Inventory-Engineer_{index}",
                "bulletFields": [f"INV-{index}"],
            } for index in range(20)] if json_body["offset"] == 40 else [])
            return Response(postings)
        config = {"workday_boards": [{"url": board_url, "company": "NVIDIA"}]}
        with patch.object(radar, "_tracked_source_post", side_effect=fake_post):
            radar.workday_collect(config)
        self.assertEqual(calls, [0])

        calls.clear()
        with patch.object(radar, "WORKDAY_INVENTORY_PAGE_INTERVAL_SECONDS", 60), patch.object(
            radar, "_tracked_source_post", side_effect=fake_post
        ):
            radar.workday_collect(config)
        self.assertEqual(calls, [0, 40])
        pending = radar.source_state["workday"]["pending_board_states"][board_key]
        self.assertEqual(pending["next_inventory_offset"], 60)
        radar._workday_commit_pending_board_states()
        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            row = conn.execute(
                "SELECT next_inventory_offset FROM workday_board_poll_state WHERE board_key=?",
                (board_key,),
            ).fetchone()
        self.assertEqual(row[0], 60)

    def test_failed_workday_inventory_page_is_throttled_without_advancing_cursor(self):
        board_url = "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"
        board_key = "nvidia:NVIDIAExternalCareerSite"
        calls = []
        class Response:
            status_code = 200
            def raise_for_status(self): return None
            def json(self): return {"jobPostings": [], "total": 500, "facets": []}
        def fail_inventory(source, url, *, json_body, **kwargs):
            calls.append(json_body["offset"])
            if json_body["offset"]:
                raise RuntimeError("temporary inventory failure")
            return Response()
        config = {"workday_boards": [{"url": board_url, "company": "NVIDIA"}]}
        with patch.object(radar, "_tracked_source_post", side_effect=fail_inventory):
            radar.workday_collect(config)
        self.assertEqual(calls, [0, 20])
        pending = radar.source_state["workday"]["pending_board_states"][board_key]
        self.assertEqual(pending["next_inventory_offset"], 20)
        radar._workday_commit_pending_board_states()

        calls.clear()
        with patch.object(radar, "_tracked_source_post", side_effect=fail_inventory):
            radar.workday_collect(config)
        self.assertEqual(calls, [0])  # 120-second source poll cannot retry a failed deep page.

    def test_workday_facet_selector_prefers_job_family_then_uses_next_unapplied_facet(self):
        facets = [
            {"facetParameter": "workerSubType", "values": [
                {"id": "SKILL_A", "count": 20}, {"id": "SKILL_B", "count": 10},
            ]},
            {"facetParameter": "timeType", "values": [
                {"id": "FULL_TIME", "count": 1200}, {"id": "PART_TIME", "count": 800},
            ]},
            {"facetParameter": "jobFamilyGroup", "values": [
                {"id": "ENGINEERING", "count": 1500}, {"id": "SALES", "count": 500},
            ]},
        ]
        selected = radar._workday_pick_subdivision_facet(facets, already_applied=set())
        self.assertEqual(selected[0], "jobFamilyGroup")
        self.assertEqual(selected[1], [("ENGINEERING", 1500), ("SALES", 500)])
        next_selected = radar._workday_pick_subdivision_facet(
            facets, already_applied={"jobFamilyGroup"}
        )
        self.assertEqual(next_selected[0], "timeType")
        children, reason = radar._workday_facet_children(
            {"jobFamilyGroup": ["ENGINEERING"]}, 1, facets, 0
        )
        self.assertIsNone(reason)
        self.assertEqual(children, [
            {"applied_facets": {"jobFamilyGroup": ["ENGINEERING"], "timeType": ["FULL_TIME"]}, "depth": 2},
            {"applied_facets": {"jobFamilyGroup": ["ENGINEERING"], "timeType": ["PART_TIME"]}, "depth": 2},
        ])

    def test_workday_facet_queue_resumes_partitions_and_paginates_each_leaf(self):
        board_url = "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"
        board_key = "nvidia:NVIDIAExternalCareerSite"
        root_facets = [{"facetParameter": "jobFamilyGroup", "values": [
            {"id": "ENGINEERING", "count": 2000},
            {"id": "SALES", "count": 80},
        ]}]
        calls = []

        class Response:
            status_code = 200
            def __init__(self, payload): self.payload = payload
            def raise_for_status(self): return None
            def json(self): return self.payload

        def postings(prefix, start, count):
            return [{
                "title": f"{prefix} Engineer {index}",
                "externalPath": f"/job/US-California/{prefix}-Engineer_{index}",
                "bulletFields": [f"{prefix}-{index}"],
            } for index in range(start, start + count)]

        def fake_post(source, url, *, json_body, **kwargs):
            filters = json_body["appliedFacets"]
            offset = json_body["offset"]
            calls.append((dict(filters), offset))
            if not filters:
                return Response({"jobPostings": [], "total": 2000, "facets": root_facets})
            group = filters["jobFamilyGroup"][0]
            if group == "ENGINEERING" and offset == 0:
                return Response({"jobPostings": postings("ENG", 0, 20), "total": 25, "facets": []})
            if group == "ENGINEERING" and offset == 20:
                return Response({"jobPostings": postings("ENG", 20, 5), "total": 25, "facets": []})
            if group == "SALES" and offset == 0:
                return Response({"jobPostings": postings("SALES", 0, 5), "total": 5, "facets": []})
            self.fail(f"Unexpected Workday facet request filters={filters} offset={offset}")

        config = {"workday_boards": [{"url": board_url, "company": "NVIDIA"}]}
        with patch.object(radar, "_tracked_source_post", side_effect=fake_post):
            first = radar.workday_collect(config)
        self.assertEqual(calls, [({}, 0)])
        self.assertEqual(first, [])
        pending = radar.source_state["workday"]["pending_board_states"][board_key]
        self.assertTrue(pending["facet_partition_started"])
        self.assertEqual(len(pending["facet_queue"]), 2)
        radar._workday_commit_pending_board_states()

        calls.clear()
        with patch.object(radar, "WORKDAY_INVENTORY_PAGE_INTERVAL_SECONDS", 0), patch.object(
            radar, "_tracked_source_post", side_effect=fake_post
        ):
            jobs = radar.workday_collect(config)
        self.assertEqual(calls, [({}, 0), ({"jobFamilyGroup": ["ENGINEERING"]}, 0)])
        self.assertEqual(len(jobs), 20)
        pending = radar.source_state["workday"]["pending_board_states"][board_key]
        self.assertTrue(pending["active_facet_query"])
        self.assertEqual(pending["active_facets"], {"jobFamilyGroup": ["ENGINEERING"]})
        self.assertEqual(pending["next_inventory_offset"], 20)
        radar._workday_commit_pending_board_states()

        calls.clear()
        with patch.object(radar, "WORKDAY_INVENTORY_PAGE_INTERVAL_SECONDS", 0), patch.object(
            radar, "_tracked_source_post", side_effect=fake_post
        ):
            jobs = radar.workday_collect(config)
        self.assertEqual(calls, [({}, 0), ({"jobFamilyGroup": ["ENGINEERING"]}, 20)])
        self.assertEqual(len(jobs), 5)
        pending = radar.source_state["workday"]["pending_board_states"][board_key]
        self.assertFalse(pending["active_facet_query"])
        self.assertEqual(len(pending["facet_queue"]), 1)
        radar._workday_commit_pending_board_states()

        calls.clear()
        with patch.object(radar, "WORKDAY_INVENTORY_PAGE_INTERVAL_SECONDS", 0), patch.object(
            radar, "_tracked_source_post", side_effect=fake_post
        ):
            jobs = radar.workday_collect(config)
        self.assertEqual(calls, [({}, 0), ({"jobFamilyGroup": ["SALES"]}, 0)])
        self.assertEqual(len(jobs), 5)
        pending = radar.source_state["workday"]["pending_board_states"][board_key]
        self.assertTrue(pending["inventory_complete"])
        self.assertEqual(pending["facet_queue"], [])
        self.assertFalse(pending["active_facet_query"])

    def test_workday_completed_inventory_is_rechecked_weekly(self):
        now = radar.now()
        state = {
            "inventory_complete": True,
            "last_full_inventory_at": radar.iso(now - radar.dt.timedelta(days=8)),
            "last_inventory_attempt_at": radar.iso(now - radar.dt.timedelta(days=8)),
            "truncated_reason": None,
        }
        self.assertTrue(radar._workday_inventory_is_due(state, now))
        state["last_full_inventory_at"] = radar.iso(now - radar.dt.timedelta(days=2))
        self.assertFalse(radar._workday_inventory_is_due(state, now))

    def test_workday_inventory_status_api_reports_truncation_without_claiming_completion(self):
        board_url = "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"
        radar._workday_set_board_poll_state("nvidia:NVIDIAExternalCareerSite", {
            "next_inventory_offset": 0,
            "last_inventory_attempt_at": radar.iso(radar.now()),
            "last_full_inventory_at": None,
            "reported_total": 2000,
            "facets": [{"facetParameter": "jobFamilyGroup"}],
            "inventory_complete": False,
            "truncated_reason": "reported_total_capped_at_2000_requires_facet_partition",
        })
        with patch.object(radar, "get_config", return_value={
            "poll_seconds": {"workday": 120},
            "workday_boards": [{"url": board_url, "company": "NVIDIA"}],
        }):
            status = radar.get_workday_inventory_status()
        self.assertEqual(status["boards_configured"], 1)
        self.assertFalse(status["boards"][0]["inventory_complete"])
        self.assertEqual(status["boards"][0]["status"], "truncated")
        self.assertEqual(status["boards"][0]["reported_total"], 2000)
        self.assertEqual(status["boards"][0]["facets_available"], 1)
        self.assertIn("2,000-result cap", status["coverage_note"])

    def test_workday_inventory_status_reports_partition_queue_and_active_filters(self):
        board_url = "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"
        radar._workday_set_board_poll_state("nvidia:NVIDIAExternalCareerSite", {
            "next_inventory_offset": 20,
            "last_inventory_attempt_at": radar.iso(radar.now()),
            "last_full_inventory_at": None,
            "reported_total": 2000,
            "facets": [{"facetParameter": "jobFamilyGroup"}],
            "inventory_complete": False,
            "truncated_reason": None,
            "facet_partition_started": True,
            "facet_queue": [{"applied_facets": {"jobFamilyGroup": ["SALES"]}, "depth": 1}],
            "active_facets": {"jobFamilyGroup": ["ENGINEERING"]},
            "active_facet_depth": 1,
            "active_facet_query": True,
        })
        with patch.object(radar, "get_config", return_value={
            "poll_seconds": {"workday": 120},
            "workday_boards": [{"url": board_url, "company": "NVIDIA"}],
        }):
            status = radar.get_workday_inventory_status()
        board = status["boards"][0]
        self.assertEqual(board["status"], "in_progress")
        self.assertTrue(board["facet_partitioned"])
        self.assertEqual(board["pending_facet_partitions"], 1)
        self.assertTrue(board["active_facet_query"])
        self.assertEqual(board["active_applied_facets"], {"jobFamilyGroup": ["ENGINEERING"]})

    def test_workday_inventory_status_shows_incomplete_while_other_partitions_remain(self):
        board_url = "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"
        radar._workday_set_board_poll_state("nvidia:NVIDIAExternalCareerSite", {
            "next_inventory_offset": 0,
            "last_inventory_attempt_at": radar.iso(radar.now()),
            "last_full_inventory_at": None,
            "reported_total": 2000,
            "facets": [],
            "inventory_complete": False,
            "truncated_reason": "workday_no_usable_subdivision_facet",
            "facet_partition_started": True,
            "facet_queue": [{"applied_facets": {"jobFamilyGroup": ["SALES"]}, "depth": 1}],
            "active_facets": {},
            "active_facet_depth": 0,
            "active_facet_query": False,
        })
        with patch.object(radar, "get_config", return_value={
            "poll_seconds": {"workday": 120},
            "workday_boards": [{"url": board_url, "company": "NVIDIA"}],
        }):
            status = radar.get_workday_inventory_status()
        board = status["boards"][0]
        self.assertEqual(board["status"], "in_progress_incomplete")
        self.assertEqual(board["pending_facet_partitions"], 1)
        self.assertIsNotNone(board["next_inventory_due_at"])

    def test_workday_old_inventory_table_migrates_facet_queue_columns(self):
        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            conn.execute("DROP TABLE workday_board_poll_state")
            conn.execute("""CREATE TABLE workday_board_poll_state (
                board_key TEXT PRIMARY KEY,
                next_inventory_offset INTEGER NOT NULL DEFAULT 20,
                last_inventory_attempt_at TEXT,
                last_full_inventory_at TEXT,
                reported_total INTEGER,
                facets_json TEXT NOT NULL DEFAULT '[]',
                inventory_complete INTEGER NOT NULL DEFAULT 0,
                truncated_reason TEXT,
                updated_at TEXT NOT NULL
            )""")
            conn.execute("INSERT INTO workday_board_poll_state(board_key,updated_at) VALUES('legacy:site','2026-11-01T00:00:00Z')")
        radar.init_db()
        state = radar._workday_get_board_poll_state("legacy:site")
        self.assertEqual(state["facet_queue"], [])
        self.assertEqual(state["active_facets"], {})
        self.assertFalse(state["facet_partition_started"])
        with closing(sqlite3.connect(radar.DB_PATH)) as conn, conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(workday_board_poll_state)")}
        self.assertTrue({"facet_queue_json", "active_facets_json", "active_facet_depth", "active_facet_query", "facet_partition_started"}.issubset(columns))

    def test_workday_truncated_inventory_is_not_scheduled_again_as_if_complete(self):
        state = {
            "inventory_complete": False,
            "last_inventory_attempt_at": radar.iso(radar.now() - radar.dt.timedelta(days=3)),
            "truncated_reason": "reported_total_capped_at_2000_requires_facet_partition",
        }
        self.assertFalse(radar._workday_inventory_is_due(state, radar.now()))

    def test_detail_failures_do_not_exceed_the_attempt_budget(self):
        class Response:
            status_code = 200
            def raise_for_status(self): return None
            def json(self):
                return {"jobPostings": [{
                    "title": f"Software Engineer {n}",
                    "externalPath": f"/job/US-California/Software-Engineer_{n}",
                    "bulletFields": [f"JR{n}"],
                } for n in range(20)], "total": 20}

        def fail_detail(*args, **kwargs):
            raise RuntimeError("transient detail error")

        with patch.object(radar.requests, "post", return_value=Response()), patch.object(
            radar.requests, "get", side_effect=fail_detail
        ) as get_call, patch.object(radar, "WORKDAY_MAX_DETAILS_PER_BOARD", 3), patch.object(
            radar.time, "sleep", return_value=None
        ):
            jobs = radar.workday_collect({
                "workday_boards": [{
                    "url": "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite",
                    "company": "NVIDIA",
                }],
            })
        self.assertEqual(get_call.call_count, 3)
        self.assertEqual(len(jobs), 20)
        self.assertEqual(
            sum(bool(job["source_details"]["details_fetched"]) for job in jobs), 0
        )

    def test_detail_rate_limit_stops_remaining_requests(self):
        class Response:
            status_code = 200
            def raise_for_status(self): return None
            def json(self):
                return {"jobPostings": [{
                    "title": f"Software Engineer {n}",
                    "externalPath": f"/job/US-California/Software-Engineer_{n}",
                    "bulletFields": [f"JR{n}"],
                } for n in range(20)], "total": 20}

        class RateLimited(Exception):
            response = type("HttpResponse", (), {"status_code": 429})()

        with patch.object(radar.requests, "post", return_value=Response()), patch.object(
            radar.requests, "get", side_effect=RateLimited("429")
        ) as get_call:
            jobs = radar.workday_collect({
                "workday_boards": [{
                    "url": "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite",
                    "company": "NVIDIA",
                }],
            })
        self.assertEqual(get_call.call_count, 1)
        self.assertEqual(len(jobs), 0)

    def test_collector_rejects_malformed_external_paths(self):
        class Response:
            status_code = 200
            def raise_for_status(self): return None
            def json(self):
                return {"jobPostings": [{
                    "title": "Software Engineer",
                    "externalPath": "https://evil.example/job/123",
                    "bulletFields": ["JR123"],
                }], "total": 1}

        with patch.object(radar.requests, "post", return_value=Response()):
            jobs = radar.workday_collect({
                "workday_boards": [{
                    "url": "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite",
                    "company": "NVIDIA",
                }],
                "target_roles": ["software engineer"],
            })
        self.assertEqual(jobs, [])

    def test_collector_requires_an_explicit_board_allowlist(self):
        with self.assertRaisesRegex(RuntimeError, "no public workday_boards"):
            radar.workday_collect({"workday_boards": []})

    def test_config_rejects_enabling_workday_without_a_verified_board(self):
        with self.assertRaisesRegex(radar.HTTPException, "Add at least one verified Workday"):
            radar.validate_config({**BASE_CONFIG, "source_enabled": {"workday": True}})

    def test_list_429_honours_retry_after_and_stops_workday_requests(self):
        class RateLimitedResponse:
            status_code = 429
            headers = {"Retry-After": "120"}
            def raise_for_status(self):
                raise radar.requests.HTTPError("429 rate limited", response=self)
            def json(self):
                return {}

        calls = []
        with patch.object(radar, "source_state", {}), patch.object(
            radar.requests, "post", side_effect=lambda *args, **kwargs: calls.append(args[0]) or RateLimitedResponse()
        ):
            with self.assertRaisesRegex(RuntimeError, "All configured Workday boards failed"):
                radar.workday_collect({
                    "workday_boards": [{
                        "url": "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite",
                        "company": "NVIDIA",
                    }],
                })
            runtime = radar.source_state["workday"]
            self.assertEqual(runtime["rate_limit_retry_after_seconds"], 120.0)
            self.assertEqual(runtime["rate_limit_cooldown_seconds"], 120)
            self.assertGreater(radar._workday_cooldown_remaining(), 100)
        self.assertEqual(len(calls), 1)

    def test_workday_preserves_retry_after_longer_than_one_hour(self):
        response = type("Response", (), {
            "status_code": 429, "headers": {"Retry-After": "7200"},
        })()
        with patch.object(radar, "source_state", {}):
            cooldown = radar._set_workday_rate_limit(response)
            self.assertEqual(cooldown, 7200)
            self.assertGreater(radar._workday_cooldown_remaining(), 7100)

    def test_workday_cooldown_is_restored_from_latest_source_run(self):
        from datetime import timedelta
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as tmp:
            database = Path(tmp) / "jobs.db"
            detected_at = radar.iso(radar.now() - timedelta(seconds=60))
            with closing(sqlite3.connect(database)) as conn, conn:
                conn.execute("""CREATE TABLE source_runs (
                    id INTEGER PRIMARY KEY, source TEXT, http_status INTEGER,
                    rate_limit_detected_at TEXT, finished_at TEXT,
                    cooldown_seconds INTEGER, retry_after_seconds REAL
                )""")
                conn.execute(
                    "INSERT INTO source_runs(source,http_status,rate_limit_detected_at,finished_at,cooldown_seconds,retry_after_seconds) VALUES(?,?,?,?,?,?)",
                    ("workday", 429, detected_at, detected_at, 300, 240.0),
                )
            with patch.object(radar, "DB_PATH", database), patch.object(radar, "source_state", {}):
                radar.restore_workday_rate_limit_state()
                remaining = radar._workday_cooldown_remaining()
                self.assertGreater(remaining, 200)
                self.assertLessEqual(remaining, 300)
                self.assertEqual(radar.source_state["workday"]["rate_limit_retry_after_seconds"], 240.0)


if __name__ == "__main__":
    unittest.main()
