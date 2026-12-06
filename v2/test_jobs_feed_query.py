"""Regression tests for filtering and paging before loading job details."""
import gc
import json
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
from unittest import TestCase
from unittest.mock import patch

from v2 import auth, profile_taxonomy, radar, user_preferences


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
        profile_taxonomy.init_schema(
            db_path, radar._JOB_ROLE_CATEGORIES, radar.resume_parser.SKILLS,
        )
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

    def test_hiring_posts_scope_includes_only_current_linked_posts(self):
        recent = radar.iso(radar.now() - timedelta(hours=1))
        old = radar.iso(radar.now() - timedelta(days=3))
        with radar.connect_sqlite(radar.DB_PATH) as conn:
            conn.executemany(
                """INSERT INTO jobs (
                       id, source, source_job_id, company, title, location, url, description,
                       discovered_at, first_seen_at, last_seen_at, source_owner_user_id,
                       canonical_opportunity_id
                   ) VALUES (?, 'hackernews', ?, ?, ?, 'India', '', '', ?, ?, ?, NULL, ?)""",
                [
                    (5, "hn-5", "Writer Co", "Content Writer", recent, recent, recent, 5),
                    (6, "hn-6", "Finance Co", "Accountant", recent, recent, recent, 6),
                ],
            )
            conn.executemany(
                """INSERT INTO hiring_posts
                   (id,company,title,location,posted_at,last_seen_at,job_id)
                   VALUES (?,?,?,?,?,?,?)""",
                [
                    (105, "Writer Co", "Content Writer", "India", recent, recent, 5),
                    (106, "Finance Co", "Accountant", "India", recent, old, 6),
                ],
            )
        result = radar.jobs(
            user=self.admin, all_time=True, source="hackernews",
            hiring_posts_only=True, per_page=20,
        )
        self.assertEqual([job["id"] for job in result["jobs"]], [5])

    def test_trigram_search_index_builds_and_tracks_job_edits(self):
        with radar.connect_sqlite(radar.DB_PATH) as conn:
            conn.execute("UPDATE jobs SET description='A unique needle in the job details' WHERE id=3")
        self.assertTrue(radar.build_job_search_fts_index())
        matches = radar.jobs(user=self.admin, all_time=True, search="needle")
        self.assertEqual([job["id"] for job in matches["jobs"]], [3])
        self.assertEqual(
            [job["id"] for job in radar.jobs(user=self.admin, all_time=True, search="Zeta Python")["jobs"]],
            [1],
        )
        self.assertEqual(
            {job["id"] for job in radar.jobs(user=self.admin, all_time=True, search="100%_remote")["jobs"]},
            {1, 4},
        )
        self.assertEqual(
            [job["id"] for job in radar.jobs(user=self.admin, all_time=True, search="Global evidence")["jobs"]],
            [4],
        )

        with radar.connect_sqlite(radar.DB_PATH) as conn:
            conn.execute("UPDATE jobs SET description='Now the needle moved here' WHERE id=4")
        updated = radar.jobs(user=self.admin, all_time=True, search="needle")
        self.assertEqual({job["id"] for job in updated["jobs"]}, {3, 4})
        with radar.connect_sqlite(radar.DB_PATH) as conn:
            conn.execute("DELETE FROM jobs WHERE id=3")
        remaining = radar.jobs(user=self.admin, all_time=True, search="needle")
        self.assertEqual([job["id"] for job in remaining["jobs"]], [4])

    def test_admin_search_and_score_filter_include_global_evaluation(self):
        radar.build_job_search_fts_index()
        result = radar.jobs(
            user=self.admin, all_time=True, sort="match", search="Global evidence",
            min_score=55, alertable_only=True, per_page=1,
        )
        self.assertEqual(result["pagination"]["total"], 1)
        self.assertEqual(result["jobs"][0]["id"], 4)
        self.assertTrue(result["jobs"][0]["likely_match"])
        self.assertEqual(result["jobs"][0]["match_score"], 90)
        self.assertIn("Global evidence", result["jobs"][0]["match_reasons"])
        self.assertTrue(result["jobs"][0]["alertable"])
        self.assertEqual(result["jobs"][0]["notification_status"], "sent")
        detail = radar.job_detail(4, user=self.admin)
        self.assertTrue(detail["likely_match"])
        self.assertEqual(detail["match_score"], 90)
        self.assertIn("Global evidence", detail["match_reasons"])
        self.assertTrue(detail["alertable"])

    def test_search_fts_indexes_user_reasons_without_cross_user_matches(self):
        with radar.connect_sqlite(radar.DB_PATH) as conn:
            conn.execute("""
                INSERT INTO user_job_evaluations (
                    user_id,job_id,preference_fingerprint,evaluated_at,match,score,
                    reasons_json,alertable,alertability_reasons_json
                ) VALUES (?,?,?,?,?,?,?,?,?)
            """, (
                self.member["id"], 1, "test-fingerprint", radar.iso(radar.now()),
                0, 0, '["UniqueMemberReasonNeedle"]', 0, "[]",
            ))
        radar.build_job_search_fts_index()
        other_user = auth.create_user(
            radar.DB_PATH, "other@example.com", "other-user-password-long",
        )

        own_matches = radar.jobs(
            user=self.member, all_time=True, search="UniqueMemberReasonNeedle",
        )
        other_user_matches = radar.jobs(
            user=other_user, all_time=True, search="UniqueMemberReasonNeedle",
        )
        self.assertIn(1, {job["id"] for job in own_matches["jobs"]})
        self.assertNotIn(1, {job["id"] for job in other_user_matches["jobs"]})

        with radar.connect_sqlite(radar.DB_PATH) as conn:
            conn.execute(
                "UPDATE user_job_evaluations SET reasons_json=? WHERE user_id=? AND job_id=1",
                ('["UpdatedMemberReasonNeedle"]', self.member["id"]),
            )
        updated_matches = radar.jobs(
            user=self.member, all_time=True, search="UpdatedMemberReasonNeedle",
        )
        self.assertIn(1, {job["id"] for job in updated_matches["jobs"]})

    def test_job_detail_remains_available_while_initial_evaluations_are_queued(self):
        user_preferences.save_user_preferences(
            radar.DB_PATH, self.member["id"],
            {"target_roles": ["Python Developer"], "locations": ["India"], "work_modes": ["Hybrid"]},
        )
        tasks = radar.BackgroundTasks()
        try:
            result = radar.job_detail(4, background_tasks=tasks, user=self.member)
            self.assertEqual(result["id"], 4)
            self.assertEqual(len(tasks.tasks), 1)
        finally:
            with radar._USER_EVALUATION_INIT_LOCK:
                radar._USER_EVALUATION_INIT_PENDING.discard(
                    radar._user_evaluation_init_key(self.member["id"], radar.DB_PATH)
                )

    def test_jobs_feed_returns_while_first_user_scoring_runs_in_background(self):
        preferences = user_preferences.save_user_preferences(
            radar.DB_PATH, self.member["id"],
            {"target_roles": ["Python Developer"], "locations": ["India"], "work_modes": ["Hybrid"]},
        )
        previous_fingerprint = user_preferences.preferences_fingerprint(
            radar._with_user_role_title_context(self.member["id"], preferences),
            radar.MATCHER_RULES_VERSION - 1,
        )
        with radar.connect_sqlite(radar.DB_PATH) as conn:
            conn.execute(
                """INSERT INTO user_job_evaluation_initializations
                   (user_id,preference_fingerprint,initialized_at) VALUES (?,?,?)""",
                (self.member["id"], previous_fingerprint, radar.iso(radar.now())),
            )
            conn.execute(
                """INSERT INTO user_job_evaluations (
                       user_id,job_id,preference_fingerprint,evaluated_at,match,score,
                       reasons_json,alertable,alertability_reasons_json,relevant,relevance_reasons_json
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (self.member["id"], 4, previous_fingerprint, radar.iso(radar.now()),
                 1, 90, "[]", 0, "[]", 1, "[]"),
            )
        tasks = radar.BackgroundTasks()
        started = Event()
        release = Event()

        def slow_initialization(*_args):
            started.set()
            release.wait(2)

        try:
            with patch.object(radar, "ensure_user_job_evaluations_initialized", side_effect=slow_initialization):
                before = time.perf_counter()
                result = radar.jobs(
                    user=self.member, all_time=True, per_page=1,
                    background_tasks=tasks,
                )
                # Existing evaluations remain visible while a new fingerprint
                # is populated; a new member with no rows still sees the wait state.
                self.assertEqual([job["id"] for job in result["jobs"]], [4])
                self.assertTrue(result["personalization_pending"])
                self.assertLess(time.perf_counter() - before, 3.0)
                self.assertEqual(len(tasks.tasks), 1)
                tasks.tasks[0].func(*tasks.tasks[0].args, **tasks.tasks[0].kwargs)
                self.assertTrue(started.wait(1))
        finally:
            release.set()
            with radar._USER_EVALUATION_INIT_LOCK:
                radar._USER_EVALUATION_INIT_PENDING.discard(
                    radar._user_evaluation_init_key(self.member["id"], radar.DB_PATH)
                )

    def test_location_and_work_mode_filter_before_pagination(self):
        with radar.connect_sqlite(radar.DB_PATH) as conn:
            conn.execute(
                """UPDATE jobs SET location='Hybrid',
                   description='**Available Locations:**
                   - Austin, TX
                   - London, UK

                   **Work arrangement:** Hybrid',
                   source_details_json='{"workplace_type":"remote"}' WHERE id=3"""
            )
        filters = dict(user=self.member, all_time=True, per_page=1, location="lOnDoN")
        result = radar.jobs(**filters, work_mode="hybrid")
        self.assertEqual(result["pagination"]["total"], 1)
        self.assertEqual(result["jobs"][0]["id"], 3)
        self.assertEqual(result["jobs"][0]["location"],
                         "Austin, Texas, United States / London, England, United Kingdom")
        self.assertEqual(result["jobs"][0]["work_mode"], "Hybrid")
        self.assertEqual(radar.jobs(**filters, work_mode="remote")["jobs"], [])
        self.assertEqual(
            radar.jobs(user=self.member, all_time=True, work_mode="remote")["jobs"], []
        )

    def test_location_catalog_search_is_shared_and_bounded(self):
        results = radar.job_locations(q="india", limit=20, user=self.member)["locations"]
        self.assertEqual(results[0], "India")
        self.assertLessEqual(len(results), 20)

        exact = radar.job_locations(q="India", limit=1, user=self.admin)["locations"]
        self.assertEqual(exact, ["India"])

    def test_full_feed_location_catalog_uses_the_shared_enabled_admin_taxonomy(self):
        profile_taxonomy.location_catalog_json(radar.DB_PATH)
        country = profile_taxonomy.add_item(radar.DB_PATH, "location", "Cache Testland")
        city = profile_taxonomy.add_item(
            radar.DB_PATH, "location", "Cache City", country["id"],
        )
        catalog_response = radar.job_locations(all=True, user=self.member)
        catalog = json.loads(catalog_response.body)
        self.assertIn(country["path"], catalog["countries"])
        self.assertIn(city["path"], catalog["locations"])

    def test_combined_feed_filters_apply_together(self):
        with radar.connect_sqlite(radar.DB_PATH) as conn:
            conn.execute(
                "UPDATE jobs SET title=?,location=?,description=? WHERE id=1",
                (
                    "Backend Engineer",
                    "Gurugram, Haryana, India",
                    "Backend Python engineering role\nWork arrangement: Hybrid",
                ),
            )
        category = radar._feed_role_category("Backend Engineer")
        result = radar.jobs(
            user=self.admin,
            minutes=4320,
            max_age_hours=24,
            search="Backend Python",
            experience_band="unknown",
            role_category=f"{category}||Software Development",
            location="India||Gurugram, Haryana, India",
            work_mode="hybrid",
        )
        self.assertEqual(result["pagination"]["total"], 1)
        self.assertEqual(result["jobs"][0]["id"], 1)

    def test_country_location_filter_includes_city_only_indian_jobs(self):
        with radar.connect_sqlite(radar.DB_PATH) as conn:
            conn.execute("UPDATE jobs SET location='Ahmedabad' WHERE id=3")
            conn.execute("UPDATE jobs SET location='Bengaluru' WHERE id=4")
        india = radar.jobs(user=self.admin, all_time=True, location="India", per_page=20)
        self.assertEqual({job["id"] for job in india["jobs"]}, {1, 3, 4})
        options = radar.job_locations(q="Ahmedabad", user=self.admin)["locations"]
        self.assertTrue(any("Ahmedabad" in option for option in options))

    def test_dropdown_location_is_always_selectable_against_its_source_job(self):
        with radar.connect_sqlite(radar.DB_PATH) as conn:
            conn.execute("UPDATE jobs SET location='Chandigarh' WHERE id=3")
        options = radar.job_locations(q="Chandigarh", user=self.admin)["locations"]
        self.assertTrue(any("Chandigarh" in option for option in options))
        matching = radar.jobs(
            user=self.admin, all_time=True, location="Chandigarh, India",
        )
        # Country-wide postings are valid matches for a selected city, so the
        # result can include more than the single city-specific test row.
        self.assertGreaterEqual(matching["pagination"]["total"], 1)
        self.assertIn(3, {job["id"] for job in matching["jobs"]})

    def test_city_filter_distinguishes_same_named_cities_and_keeps_broad_scopes(self):
        with radar.connect_sqlite(radar.DB_PATH) as conn:
            conn.execute("UPDATE jobs SET location='Springfield, Illinois, United States' WHERE id=1")
            conn.execute("UPDATE jobs SET location='Springfield, Missouri, United States' WHERE id=2")
            conn.execute("UPDATE jobs SET location='Illinois, United States' WHERE id=3")
            conn.execute("UPDATE jobs SET location='United States' WHERE id=4")
        result = radar.jobs(user=self.admin, all_time=True,
                            location="Springfield, Illinois, United States", per_page=20)
        self.assertEqual({job["id"] for job in result["jobs"]}, {1, 3, 4})

    def test_title_based_city_location_is_filterable_when_card_says_remote(self):
        with radar.connect_sqlite(radar.DB_PATH) as conn:
            conn.execute(
                "UPDATE jobs SET title=?, location='Remote', description='Location: Remote' WHERE id=3",
                ("Senior Customer Engineer, Strategic Pursuits, ANZ (Based in Melbourne)",),
            )

        result = radar.jobs(
            user=self.admin, all_time=True, location="Melbourne, Victoria, Australia",
        )
        self.assertIn(3, {job["id"] for job in result["jobs"]})

    def test_multiple_locations_and_work_modes_are_or_filters(self):
        with radar.connect_sqlite(radar.DB_PATH) as conn:
            conn.execute("UPDATE jobs SET location=?, source_details_json=? WHERE id=1", (
                "Austin, TX orSan Francisco, CA", '{"workplace_type":"remote"}',
            ))
            conn.execute("UPDATE jobs SET location=?, description=?, source_owner_user_id=1 WHERE id=2", (
                "Bengaluru", "**Work arrangement:** Hybrid",
            ))
        result = radar.jobs(
            user=self.member, all_time=True, per_page=20,
            location="Austin, TX||Bengaluru", work_mode="remote||hybrid",
        )
        self.assertEqual({job["id"] for job in result["jobs"]}, {1, 2})

    def test_complete_preferences_bootstrap_once_and_keep_matched_visibility(self):
        user_preferences.save_user_preferences(
            radar.DB_PATH, self.member["id"],
            {"target_roles": ["Python Developer"], "locations": ["India"], "work_modes": ["Hybrid"]},
        )
        with patch.object(
            radar, "ensure_user_job_evaluations_initialized",
            wraps=radar.ensure_user_job_evaluations_initialized,
        ) as initialize:
            first = radar.jobs(user=self.member, status="matched", all_time=True, per_page=1)
            second = radar.jobs(user=self.member, status="matched", all_time=True, per_page=1, page=2)
        initialize.assert_called_once()
        self.assertEqual(first["pagination"]["total"], 3)
        self.assertEqual([job["id"] for job in first["jobs"]], [4])
        self.assertEqual([job["id"] for job in second["jobs"]], [1])
        self.assertTrue(second["jobs"][0]["likely_match"])

    def test_evaluation_initialization_marker_skips_inventory_scan_and_invalidates_on_preferences_change(self):
        preferences = user_preferences.save_user_preferences(
            radar.DB_PATH, self.member["id"],
            {"target_roles": ["Python Developer"], "locations": ["India"], "work_modes": ["Hybrid"]},
        )
        radar.ensure_user_job_evaluations_initialized(self.member["id"], preferences)

        with patch.object(radar, "refresh_user_job_evaluations") as refresh:
            self.assertEqual(
                radar.ensure_user_job_evaluations_initialized(
                    self.member["id"], preferences
                ),
                0,
            )
            refresh.assert_not_called()
            radar.schedule_user_job_evaluation_initialization(None, self.member["id"], preferences)
            refresh.assert_not_called()

        updated = user_preferences.save_user_preferences(
            radar.DB_PATH, self.member["id"],
            {"target_roles": ["Backend Engineer"], "locations": ["India"], "work_modes": ["Hybrid"]},
        )
        tasks = radar.BackgroundTasks()
        try:
            radar.schedule_user_job_evaluation_initialization(tasks, self.member["id"], updated)
            self.assertEqual(len(tasks.tasks), 1)
        finally:
            with radar._USER_EVALUATION_INIT_LOCK:
                radar._USER_EVALUATION_INIT_PENDING.discard(
                    radar._user_evaluation_init_key(int(self.member["id"]), radar.DB_PATH)
                )

    def test_members_can_browse_all_jobs_and_filter_role_and_experience_server_side(self):
        preferences = user_preferences.save_user_preferences(
            radar.DB_PATH, self.member["id"],
            {"target_roles": ["Python Developer"], "locations": ["India"], "work_modes": ["Hybrid"]},
        )
        radar.ensure_user_job_evaluations_initialized(self.member["id"], preferences)
        with radar.connect_sqlite(radar.DB_PATH) as conn:
            conn.execute("UPDATE user_job_evaluations SET match=0 WHERE user_id=?", (self.member["id"],))
            conn.execute("UPDATE jobs SET title='Backend Engineer', experience_min_years=2, experience_max_years=3 WHERE id=1")
            conn.execute("UPDATE jobs SET experience_min_years=NULL, experience_max_years=NULL WHERE id=3")

        all_jobs = radar.jobs(user=self.member, all_time=True, per_page=20)
        self.assertEqual(all_jobs["pagination"]["total"], 3)
        self.assertEqual(len(all_jobs["jobs"]), 3)
        self.assertEqual(radar.jobs(user=self.member, status="matched", all_time=True)["jobs"], [])

        categorized = radar.jobs(
            user=self.member, all_time=True, role_category="Backend", experience_band="junior",
        )
        self.assertEqual([job["id"] for job in categorized["jobs"]], [1])
        self.assertEqual(categorized["jobs"][0]["role_category"], "Backend")
        unknown_exp = radar.jobs(user=self.member, all_time=True, experience_band="unknown")
        self.assertIn(3, {job["id"] for job in unknown_exp["jobs"]})

    def test_all_relevant_view_does_not_expose_inventory_without_preferences(self):
        result = radar.jobs(user=self.member, status="all", all_time=True, per_page=20)
        self.assertEqual(result["jobs"], [])
        self.assertEqual(result["pagination"]["total"], 0)

    def test_experience_bands_use_inclusive_lower_and_exclusive_upper_minimum(self):
        with radar.connect_sqlite(radar.DB_PATH) as conn:
            conn.executemany(
                "UPDATE jobs SET experience_min_years=?, experience_max_years=? WHERE id=?",
                [(1, 4, 1), (2, 5, 2), (0, 1, 3), (3, 6, 4)],
            )
            conn.executemany(
                "UPDATE jobs SET location=? WHERE id=?",
                [("Junior City, India", 1), ("Hidden City, India", 2),
                 ("Entry City, India", 3), ("Mid City, India", 4)],
            )

        expected = {
            "entry": {3},
            "junior": {1},
            "mid": {4},
            "senior": set(),
        }
        for band, job_ids in expected.items():
            with self.subTest(band=band):
                result = radar.jobs(user=self.admin, all_time=True, experience_band=band)
                self.assertEqual({job["id"] for job in result["jobs"]}, job_ids)

        entry_ids = {
            job["id"]
            for job in radar.jobs(user=self.admin, all_time=True, experience_band="entry")["jobs"]
        }
        self.assertNotIn(1, entry_ids)
    def test_multiple_role_categories_filter_jobs(self):
        with radar.connect_sqlite(radar.DB_PATH) as conn:
            conn.execute("UPDATE jobs SET title='Backend Engineer', location='Austin, TX' WHERE id=1")
            conn.execute("UPDATE jobs SET title='Frontend Engineer', location='London, UK' WHERE id=3")
            conn.execute("UPDATE jobs SET title='Product Manager', location='Bengaluru' WHERE id=4")
        filters = dict(user=self.member, all_time=True, role_category="backend|| FRONTEND ||Backend")
        first = radar.jobs(**filters, per_page=1, page=1)
        second = radar.jobs(**filters, per_page=1, page=2)
        self.assertEqual(first["pagination"]["total"], 2)
        self.assertEqual({first["jobs"][0]["id"], second["jobs"][0]["id"]}, {1, 3})
        with self.assertRaises(radar.HTTPException) as error:
            radar.jobs(user=self.member, all_time=True, role_category="Backend||invalid")
        self.assertEqual(error.exception.status_code, 422)

    def test_role_filter_includes_secondary_categories_shown_on_job_cards(self):
        with radar.connect_sqlite(radar.DB_PATH) as conn:
            conn.execute(
                "UPDATE jobs SET title='Survey Programmer', description=?, source_owner_user_id=? WHERE id=2",
                (
                    "Build backend services with Python, APIs, databases, and cloud systems.",
                    self.member["id"],
                ),
            )

        backend_jobs = radar.jobs(user=self.member, all_time=True, role_category="Backend")
        software_jobs = radar.jobs(user=self.member, all_time=True, role_category="Software Development")

        backend_job = next(job for job in backend_jobs["jobs"] if job["id"] == 2)
        survey_job = next(job for job in software_jobs["jobs"] if job["id"] == 2)
        self.assertEqual(survey_job["role_category"], "Software Development")
        self.assertEqual(
            set(backend_job["role_categories"]),
            set(survey_job["role_categories"]),
        )
        self.assertIn("Backend", backend_job["role_categories"])

    def test_admin_added_category_is_available_and_filters_matching_job_titles(self):
        profile_taxonomy.init_schema(
            radar.DB_PATH, radar._JOB_ROLE_CATEGORIES, radar.resume_parser.SKILLS,
        )
        category = profile_taxonomy.add_item(radar.DB_PATH, "role", "Climate Tech")
        with radar.connect_sqlite(radar.DB_PATH) as conn:
            conn.execute("UPDATE jobs SET title='Climate Tech Engineer' WHERE id=1")

        result = radar.jobs(
            user=self.member, all_time=True, role_category=category["label"],
        )

        self.assertEqual([job["id"] for job in result["jobs"]], [1])
        self.assertEqual(result["jobs"][0]["role_category"], "Climate Tech")
