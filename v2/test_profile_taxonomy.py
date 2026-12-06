from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from starlette.requests import Request

from v2 import auth, profile_taxonomy, radar
from v2.sqlite_store import connect


class ProfileTaxonomyRequestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls.temp_dir.name) / "taxonomy.db"
        auth.init_auth_schema(cls.db_path)
        cls.member = auth.create_user(cls.db_path, "member@example.com", "a-strong-test-password")
        cls.other_member = auth.create_user(cls.db_path, "other@example.com", "a-strong-test-password")
        cls.admin = auth.create_first_admin(cls.db_path, "admin@example.com", "a-strong-test-password")
        profile_taxonomy.init_schema(cls.db_path, ["Backend"], ["Python"])

    @classmethod
    def tearDownClass(cls):
        cls.temp_dir.cleanup()

    def _empty_location_catalog(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        db_path = Path(temp_dir.name) / "locations.db"
        builtin_labels = profile_taxonomy._BUILTIN_LABELS
        try:
            with patch.object(profile_taxonomy, "_import_gazetteer"):
                profile_taxonomy.init_schema(db_path, [], [])
        finally:
            profile_taxonomy._BUILTIN_LABELS = builtin_labels
        return db_path

    def test_builtin_role_signals_cover_every_canonical_category(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "role-signals.db"
            with patch.object(profile_taxonomy, "_import_gazetteer"):
                profile_taxonomy.init_schema(db_path, radar._JOB_ROLE_CATEGORIES, [])

            builtin_signals = profile_taxonomy.list_role_category_signals(db_path)["builtin_signals"]
            self.assertEqual(
                {item["category"] for item in builtin_signals},
                set(profile_taxonomy._DEFAULT_ROLE_CATEGORY_SIGNALS),
            )
            for category, kinds in profile_taxonomy._DEFAULT_ROLE_CATEGORY_SIGNALS.items():
                with self.subTest(category=category):
                    category_signals = [item for item in builtin_signals if item["category"] == category]
                    self.assertTrue(all(item["active"] for item in category_signals))
                    self.assertEqual(
                        {item["kind"] for item in category_signals},
                        {kind for kind, values in kinds.items() if values},
                    )

    def test_generic_engineering_fallback_stops_after_category_customization(self):
        categories = ["Engineering (Unspecified)", "Other"]

        self.assertEqual(
            radar._feed_role_categories("Staff Engineer", categories=categories),
            ["Engineering (Unspecified)"],
        )
        self.assertEqual(
            radar._feed_role_categories(
                "Staff Engineer", categories=categories,
                overridden_categories=["Engineering (Unspecified)"],
            ),
            ["Other"],
        )

    def test_location_search_ranks_exact_country_and_descendants_before_substring_matches(self):
        db_path = self._empty_location_catalog()
        india = profile_taxonomy.add_item(db_path, "location", "India")
        state = profile_taxonomy.add_item(db_path, "location", "Karnataka", india["id"])
        city = profile_taxonomy.add_item(db_path, "location", "Bengaluru", state["id"])
        indiana = profile_taxonomy.add_item(db_path, "location", "Indiana")
        territory = profile_taxonomy.add_item(db_path, "location", "British Indian Ocean Territory")

        results = profile_taxonomy.list_options(db_path, "location", "India", limit=100)
        result_ids = [item["id"] for item in results]

        self.assertEqual(result_ids[:3], [india["id"], state["id"], city["id"]])
        self.assertGreater(result_ids.index(indiana["id"]), result_ids.index(city["id"]))
        self.assertGreater(result_ids.index(territory["id"]), result_ids.index(indiana["id"]))

    def test_location_search_matches_parent_path_while_preserving_hierarchical_browsing(self):
        db_path = self._empty_location_catalog()
        india = profile_taxonomy.add_item(db_path, "location", "India")
        state = profile_taxonomy.add_item(db_path, "location", "Karnataka", india["id"])
        city = profile_taxonomy.add_item(db_path, "location", "Bengaluru", state["id"])

        matching_states = profile_taxonomy.list_options(
            db_path, "location", "India", parent_id=india["id"],
        )
        matching_cities = profile_taxonomy.list_options(
            db_path, "location", "India", parent_id=state["id"],
        )
        root_options = profile_taxonomy.list_options(db_path, "location")

        self.assertEqual([item["id"] for item in matching_states], [state["id"]])
        self.assertEqual([item["id"] for item in matching_cities], [city["id"]])
        self.assertEqual([item["id"] for item in root_options], [india["id"]])

    def test_member_suggestion_stays_private_until_admin_approval(self):
        suggestion = profile_taxonomy.submit_request(self.db_path, self.member["id"], "skill", "Elixir")
        duplicate = profile_taxonomy.submit_request(self.db_path, self.member["id"], "skill", "elixir")
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["id"], suggestion["id"])
        self.assertNotIn("Elixir", profile_taxonomy.list_enabled_labels(self.db_path, "skill"))
        self.assertEqual(profile_taxonomy.list_requests(self.db_path)[0]["id"], suggestion["id"])

        reviewed = profile_taxonomy.review_request(
            self.db_path, suggestion["id"], self.admin["id"], approve=True,
        )
        self.assertEqual(reviewed["status"], "approved")
        self.assertIn("Elixir", profile_taxonomy.list_enabled_labels(self.db_path, "skill"))

    def test_location_search_fills_partial_fts_results_and_admin_sets_parent(self):
        country = profile_taxonomy.add_item(self.db_path, "location", "Example Country")
        state = profile_taxonomy.add_item(self.db_path, "location", "Example State", country["id"])
        other_country = profile_taxonomy.add_item(self.db_path, "location", "Another Country")
        other_state = profile_taxonomy.add_item(self.db_path, "location", "Unrelated State", other_country["id"])
        if profile_taxonomy._FTS_AVAILABLE:
            with connect(self.db_path) as conn:
                conn.execute("DELETE FROM profile_taxonomy_fts WHERE id=?", (state["id"],))
                conn.execute("DELETE FROM profile_taxonomy_fts WHERE id=?", (other_state["id"],))
        locations = profile_taxonomy.list_options(self.db_path, "location", "Example Country")
        self.assertTrue(any(item["label"] == "Example Country" for item in locations))
        self.assertTrue(any(item["id"] == state["id"] for item in locations))
        child_results = profile_taxonomy.list_options(self.db_path, "location", "Example", parent_id=country["id"])
        self.assertEqual([item["id"] for item in child_results], [state["id"]])

        suggestion = profile_taxonomy.submit_request(self.db_path, self.member["id"], "location", "Sample City")
        reviewed = profile_taxonomy.review_request(
            self.db_path, suggestion["id"], self.admin["id"], approve=True, parent_id=state["id"],
        )
        self.assertEqual(reviewed["item"]["level"], "city")
        self.assertEqual(reviewed["item"]["path"], "Sample City, Example State, Example Country")

    def test_approving_disabled_item_reenables_existing_catalog_entry(self):
        item = profile_taxonomy.add_item(self.db_path, "skill", "OCaml")
        profile_taxonomy.update_item(self.db_path, item["id"], enabled=False)
        request = profile_taxonomy.submit_request(self.db_path, self.member["id"], "skill", "OCaml")

        reviewed = profile_taxonomy.review_request(self.db_path, request["id"], self.admin["id"], approve=True)

        self.assertEqual(reviewed["item"]["id"], item["id"])
        self.assertTrue(reviewed["item"]["enabled"])
        self.assertIn("OCaml", profile_taxonomy.list_enabled_labels(self.db_path, "skill"))

    def test_role_suggestions_require_skill_boundaries_for_partial_matches(self):
        finance = profile_taxonomy.add_item(self.db_path, "role", "Finance & Accounting")
        profile_taxonomy.add_role_category_signal(
            self.db_path, finance["id"], "skill", "financial reporting",
        )

        self.assertEqual(profile_taxonomy.suggest_role_categories_from_skills(self.db_path, ["R"]), [])
        suggestions = profile_taxonomy.suggest_role_categories_from_skills(
            self.db_path, ["Financial Reporting and Analysis"],
        )
        self.assertEqual(suggestions[0]["category"], "Finance & Accounting")

        go_role = profile_taxonomy.add_item(self.db_path, "role", "Go Language Engineering")
        profile_taxonomy.add_role_category_signal(
            self.db_path, go_role["id"], "skill", "Go",
        )
        short_skill_suggestions = profile_taxonomy.suggest_role_categories_from_skills(
            self.db_path, ["Go programming"],
        )
        self.assertIn("Go Language Engineering", [item["category"] for item in short_skill_suggestions])

    def test_incomplete_member_can_read_taxonomy_and_submit_suggestions(self):
        for method, path in (
            ("GET", "/api/profile-taxonomy/options"),
            ("POST", "/api/profile-taxonomy/requests"),
        ):
            with self.subTest(method=method):
                scope = {
                    "type": "http", "http_version": "1.1", "method": method,
                    "scheme": "http", "path": path, "raw_path": path.encode(),
                    "query_string": b"", "headers": [], "client": ("127.0.0.1", 1),
                    "server": ("127.0.0.1", 8001), "root_path": "",
                }
                request = Request(scope)
                request.state.auth_method = "clerk"
                with patch.object(radar.candidate_profile, "onboarding_state", return_value={"required": True}):
                    dependency = radar.require_authenticated(request, self.member)
                    try:
                        self.assertEqual(next(dependency), self.member)
                    finally:
                        dependency.close()

        request = Request({
            "type": "http", "http_version": "1.1", "method": "GET", "scheme": "http",
            "path": "/api/jobs", "raw_path": b"/api/jobs", "query_string": b"", "headers": [],
            "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8001), "root_path": "",
        })
        request.state.auth_method = "clerk"
        with patch.object(radar.candidate_profile, "onboarding_state", return_value={"required": True}):
            dependency = radar.require_authenticated(request, self.member)
            try:
                with self.assertRaises(HTTPException) as raised:
                    next(dependency)
            finally:
                dependency.close()
        self.assertEqual(raised.exception.status_code, 428)


if __name__ == "__main__":
    unittest.main()
