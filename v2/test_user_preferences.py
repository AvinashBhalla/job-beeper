"""Tests for tenant-owned candidate preferences and evaluation storage."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from v2 import auth, user_preferences


class UserPreferencesTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "preferences.db"
        auth.init_auth_schema(self.db_path)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY)")
        finally:
            conn.close()
        user_preferences.init_preferences_schema(self.db_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _user(self, email: str, role: str = "user") -> dict:
        user = auth.create_user(self.db_path, email, "a-strong-test-password", role=role)
        user_preferences.ensure_user_preferences(self.db_path, user["id"])
        return user

    def test_new_user_gets_empty_incomplete_preferences(self):
        user = self._user("new@example.com")
        preferences = user_preferences.get_user_preferences(self.db_path, user["id"])
        self.assertEqual(preferences["target_roles"], [])
        self.assertEqual(preferences["locations"], [])
        self.assertEqual(preferences["max_experience_years"], 30.0)
        self.assertFalse(preferences["remote_worldwide"])
        self.assertFalse(preferences["onboarding_complete"])

    def test_get_preferences_is_read_only_and_missing_row_is_not_created(self):
        user = auth.create_user(
            self.db_path, "read-only@example.com", "a-strong-test-password", role="user"
        )
        defaults = user_preferences.get_user_preferences(self.db_path, user["id"])
        self.assertEqual(defaults["target_roles"], [])
        self.assertEqual(defaults["version"], 0)
        self.assertFalse(defaults["onboarding_complete"])
        conn = sqlite3.connect(self.db_path)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM user_preferences WHERE user_id=?", (user["id"],)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)
        user_preferences.ensure_user_preferences(self.db_path, user["id"])
        self.assertEqual(
            user_preferences.get_user_preferences(self.db_path, user["id"])["target_roles"], []
        )

    def test_role_and_work_mode_are_required_but_location_is_optional(self):
        user = self._user("setup@example.com")
        with self.assertRaisesRegex(ValueError, "target role"):
            user_preferences.save_user_preferences(
                self.db_path, user["id"], {"locations": ["Bengaluru"], "work_modes": ["Hybrid"]}
            )
        with self.assertRaisesRegex(ValueError, "work modes"):
            user_preferences.save_user_preferences(
                self.db_path, user["id"], {"target_roles": ["Python Developer"]}
            )
        saved = user_preferences.save_user_preferences(
            self.db_path,
            user["id"],
            {"target_roles": ["Python Developer"], "locations": [], "work_modes": ["On-site"]},
        )
        self.assertTrue(saved["onboarding_complete"])
        self.assertEqual(saved["locations"], [])

    def test_no_location_profiles_are_complete_for_each_selected_work_mode(self):
        for mode in ("Remote", "Hybrid", "On-site"):
            with self.subTest(mode=mode):
                user = self._user(f"no-location-{mode.casefold().replace('-', '')}@example.com")
                saved = user_preferences.save_user_preferences(
                    self.db_path,
                    user["id"],
                    {
                        "target_roles": ["Python Developer"],
                        "locations": [],
                        "work_modes": [mode],
                        "remote_only": mode == "Remote",
                    },
                )
                self.assertTrue(saved["onboarding_complete"])
                self.assertEqual(saved["locations"], [])
                self.assertEqual(saved["work_modes"], [mode])
                self.assertEqual(saved["remote_only"], mode == "Remote")

    def test_skill_must_match_is_saved_as_a_boolean_preference(self):
        user = self._user("skill-toggle@example.com")
        saved = user_preferences.save_user_preferences(
            self.db_path,
            user["id"],
            {"target_roles": ["Frontend"], "locations": ["India"],
             "work_modes": ["Remote"], "remote_only": True,
             "skills": ["PHP"], "skills_must_match": True},
        )
        self.assertTrue(saved["skills_must_match"])
        with self.assertRaisesRegex(ValueError, "at least one skill"):
            user_preferences.save_user_preferences(
                self.db_path,
                user["id"],
                {"target_roles": ["Frontend"], "locations": ["India"],
                 "work_modes": ["Remote"], "remote_only": True,
                 "skills": [], "skills_must_match": True},
            )
        with self.assertRaisesRegex(ValueError, "skills_must_match"):
            user_preferences.save_user_preferences(
                self.db_path,
                user["id"],
                {"target_roles": ["Frontend"], "locations": ["India"],
                 "work_modes": ["Remote"], "remote_only": True,
                 "skills": ["PHP"], "skills_must_match": "yes"},
            )

    def test_remote_worldwide_is_saved_independently_of_hybrid_and_onsite_locations(self):
        user = self._user("remote-worldwide@example.com")
        saved = user_preferences.save_user_preferences(
            self.db_path,
            user["id"],
            {
                "target_roles": ["Software Engineer"],
                "locations": ["India"],
                "work_modes": ["Remote", "On-site"],
                "remote_worldwide": True,
            },
        )
        self.assertTrue(saved["remote_worldwide"])
        self.assertEqual(saved["locations"], ["India"])
        with self.assertRaisesRegex(ValueError, "requires Remote"):
            user_preferences.save_user_preferences(
                self.db_path,
                user["id"],
                {"work_modes": ["On-site"], "remote_worldwide": True},
            )

    def test_per_work_mode_location_scopes_are_saved_independently(self):
        user = self._user("per-mode-locations@example.com")
        saved = user_preferences.save_user_preferences(self.db_path, user["id"], {
            "target_roles": ["Software Engineer"],
            "work_modes": ["Remote", "Hybrid", "On-site"],
            "locations": ["India", "Austin, TX"],
            "work_mode_locations": {
                "Remote": ["Anywhere in the World"],
                "Hybrid": ["India"],
                "On-site": ["Austin, TX"],
            },
            "remote_worldwide": True,
        })
        self.assertEqual(saved["work_mode_locations"]["Remote"], ["Anywhere in the World"])
        self.assertEqual(saved["work_mode_locations"]["Hybrid"], ["India"])
        self.assertEqual(saved["work_mode_locations"]["On-site"], ["Austin, TX"])
        self.assertEqual(saved["locations"], ["India", "Austin, TX"])
        with self.assertRaisesRegex(ValueError, "either Anywhere in the World"):
            user_preferences.save_user_preferences(self.db_path, user["id"], {
                "target_roles": ["Software Engineer"], "work_modes": ["Hybrid"],
                "work_mode_locations": {"Hybrid": ["Anywhere in the World", "India"]},
            })

    def test_hybrid_can_include_onsite_locations_while_excluding_selected_places(self):
        user = self._user("hybrid-inherits-onsite@example.com")
        saved = user_preferences.save_user_preferences(self.db_path, user["id"], {
            "target_roles": ["Software Engineer"],
            "work_modes": ["On-site", "Hybrid"],
            "remote_only": False,
            "locations": ["Austin, TX", "Boston, MA", "Denver, CO"],
            "work_mode_locations": {
                "On-site": ["Austin, TX", "Boston, MA"],
                "Hybrid": ["Boston, MA", "Denver, CO"],
            },
            "hybrid_includes_onsite_locations": True,
            "hybrid_excluded_onsite_locations": ["Austin, TX"],
        })
        self.assertTrue(saved["hybrid_includes_onsite_locations"])
        self.assertEqual(saved["hybrid_excluded_onsite_locations"], ["Austin, TX"])
        with self.assertRaisesRegex(ValueError, "at least one On-site location"):
            user_preferences.save_user_preferences(self.db_path, user["id"], {
                "target_roles": ["Software Engineer"],
                "work_modes": ["On-site", "Hybrid"],
                "locations": ["Austin, TX", "Denver, CO"],
                "work_mode_locations": {
                    "On-site": ["Austin, TX"],
                    "Hybrid": ["Denver, CO"],
                },
                "hybrid_includes_onsite_locations": True,
            })

    def test_remote_only_is_independent_of_location_scope(self):
        user = self._user("remote-worldwide@example.com")
        saved = user_preferences.save_user_preferences(
            self.db_path,
            user["id"],
            {"target_roles": ["Python Developer"], "locations": [],
             "work_modes": ["Remote"], "remote_only": True},
        )
        self.assertTrue(saved["onboarding_complete"])
        self.assertEqual(saved["locations"], [])
        self.assertTrue(saved["remote_only"])

    def test_remote_only_without_target_role_does_not_complete_onboarding(self):
        user = self._user("remote-no-role@example.com")
        with self.assertRaisesRegex(ValueError, "target role"):
            user_preferences.save_user_preferences(
                self.db_path,
                user["id"],
                {"target_roles": [], "locations": [], "work_modes": ["Remote"], "remote_only": True},
            )

    def test_candidate_experience_supports_long_careers_without_raising_job_range_caps(self):
        user = self._user("long-career@example.com")
        saved = user_preferences.save_user_preferences(
            self.db_path,
            user["id"],
            {
                "target_roles": ["Principal Engineer"],
                "locations": ["Bengaluru"],
                "work_modes": ["Hybrid"],
                "candidate_experience_years": 42,
            },
        )
        self.assertEqual(saved["candidate_experience_years"], 42)
        with self.assertRaisesRegex(ValueError, "min_experience_years must be between 0 and 30"):
            user_preferences.save_user_preferences(
                self.db_path,
                user["id"],
                {
                    "target_roles": ["Principal Engineer"],
                    "locations": ["Bengaluru"],
                    "work_modes": ["Hybrid"],
                    "min_experience_years": 42,
                },
            )

    def test_preferences_are_isolated_between_users(self):
        first = self._user("first@example.com")
        second = self._user("second@example.com")
        user_preferences.save_user_preferences(
            self.db_path, first["id"],
            {"target_roles": ["Python Developer"], "locations": ["Bengaluru"], "work_modes": ["Hybrid"]},
        )
        user_preferences.save_user_preferences(
            self.db_path, second["id"],
            {"target_roles": ["QA Engineer"], "locations": ["Pune"], "work_modes": ["On-site"]},
        )
        self.assertEqual(
            user_preferences.get_user_preferences(self.db_path, first["id"])["target_roles"],
            ["Python Developer"],
        )
        self.assertEqual(
            user_preferences.get_user_preferences(self.db_path, second["id"])["target_roles"],
            ["QA Engineer"],
        )

    def test_first_admin_migration_copies_only_candidate_fields_once(self):
        admin = auth.create_first_admin(self.db_path, "admin@example.com", "a-strong-test-password")
        global_config = {
            "target_roles": ["Software Engineer"],
            "locations": ["Gurugram"],
            "skills": ["Python"],
            "source_enabled": {"naukri": True},
            "notifications_enabled": True,
            "match_threshold": 67,
        }
        self.assertTrue(
            user_preferences.migrate_first_admin_preferences(self.db_path, global_config)
        )
        self.assertFalse(
            user_preferences.migrate_first_admin_preferences(
                self.db_path,
                {**global_config, "target_roles": ["Changed role"]},
            )
        )
        preferences = user_preferences.get_user_preferences(self.db_path, admin["id"])
        self.assertEqual(preferences["target_roles"], ["Software Engineer"])
        self.assertEqual(preferences["match_threshold"], 67)
        self.assertNotIn("source_enabled", preferences)
        self.assertNotIn("notifications_enabled", preferences)

    def test_new_user_never_inherits_admin_profile(self):
        admin = auth.create_first_admin(self.db_path, "admin@example.com", "a-strong-test-password")
        user_preferences.migrate_first_admin_preferences(
            self.db_path,
            {"target_roles": ["Software Engineer"], "locations": ["Gurugram"]},
        )
        user = self._user("new-user@example.com")
        preferences = user_preferences.get_user_preferences(self.db_path, user["id"])
        self.assertEqual(preferences["target_roles"], [])
        self.assertEqual(preferences["locations"], [])

    def test_evaluation_table_is_unique_per_user_and_job(self):
        user = self._user("eval@example.com")
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("INSERT INTO jobs (id) VALUES (1)")
            conn.execute("""INSERT INTO user_job_evaluations
                (user_id, job_id, preference_fingerprint, evaluated_at, match, score)
                VALUES (?, 1, 'fingerprint', '2026-11-06T00:00:00+00:00', 1, 80)""", (user["id"],))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("""INSERT INTO user_job_evaluations
                    (user_id, job_id, preference_fingerprint, evaluated_at, match, score)
                    VALUES (?, 1, 'other', '2026-11-06T00:00:00+00:00', 0, 0)""", (user["id"],))
        finally:
            conn.close()

    def test_invalid_or_system_owned_fields_are_rejected(self):
        user = self._user("invalid@example.com")
        with self.assertRaisesRegex(ValueError, "Unsupported preference fields"):
            user_preferences.save_user_preferences(
                self.db_path, user["id"],
                {"target_roles": ["Engineer"], "locations": ["Pune"], "work_modes": ["Hybrid"], "source_enabled": {"naukri": True}},
            )
        with self.assertRaisesRegex(ValueError, "remote_only must be a boolean"):
            user_preferences.save_user_preferences(
                self.db_path, user["id"],
                {"target_roles": ["Engineer"], "locations": ["Pune"], "work_modes": ["Hybrid"], "remote_only": "false"},
            )

    def test_save_increments_preference_version(self):
        user = self._user("version@example.com")
        first = user_preferences.save_user_preferences(
            self.db_path, user["id"],
            {"target_roles": ["Python Developer"], "locations": ["Bengaluru"], "work_modes": ["Hybrid"]},
        )
        second = user_preferences.save_user_preferences(
            self.db_path, user["id"],
            {"target_roles": ["Backend Engineer"], "locations": ["Pune"], "work_modes": ["On-site"]},
        )
        self.assertEqual(first["version"], 1)
        self.assertEqual(second["version"], 2)

    def test_fingerprint_is_stable_and_changes_with_preferences(self):
        first = {"target_roles": ["Python Developer"], "locations": ["Bengaluru"]}
        second = {"locations": ["Bengaluru"], "target_roles": ["Python Developer"]}
        third = {"target_roles": ["QA Engineer"], "locations": ["Bengaluru"]}
        self.assertEqual(
            user_preferences.preferences_fingerprint(first, 3),
            user_preferences.preferences_fingerprint(second, 3),
        )
        self.assertNotEqual(
            user_preferences.preferences_fingerprint(first, 3),
            user_preferences.preferences_fingerprint(third, 3),
        )


if __name__ == "__main__":
    unittest.main()
