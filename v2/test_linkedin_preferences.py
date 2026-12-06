"""Member LinkedIn import security and preference preservation."""
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from v2 import auth, profile_taxonomy, radar, user_preferences


def export_zip():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("Profile.csv", "First Name,Last Name,Headline\nPrivate,Person,Backend Engineer\n")
        archive.writestr("Skills.csv", "Name\nPython\nSQL\n")
    return output.getvalue()


class LinkedInPreferencesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Path(self.temp.name) / "test.sqlite3"
        self.db_patch = patch.object(radar, "DB_PATH", self.db)
        self.db_patch.start()
        radar.init_db()
        profile_taxonomy.init_schema(self.db, radar._JOB_ROLE_CATEGORIES, radar.resume_parser.SKILLS)
        self.member = auth.create_user(self.db, "one@example.com", "password-for-member-one")
        self.other = auth.create_user(self.db, "two@example.com", "password-for-member-two")
        self.admin = auth.create_user(self.db, "admin@example.com", "password-for-admin-user", role="admin")
        self.initial = {
            "target_roles": ["Engineering"], "skills": ["Java"], "locations": ["India"],
            "work_modes": ["Hybrid", "On-site"], "candidate_experience_years": 8,
            "skills_must_match": True, "match_threshold": 73, "excluded_role_terms": ["intern"],
        }
        user_preferences.save_user_preferences(self.db, self.member["id"], self.initial)
        user_preferences.save_user_preferences(self.db, self.other["id"], self.initial)
        self.client = TestClient(radar.app, base_url="https://testserver")

    def tearDown(self):
        self.client.close()
        self.db_patch.stop()
        self.temp.cleanup()

    def login(self, email, password):
        with radar.connect_sqlite(self.db) as conn:
            row = conn.execute(
                "SELECT role FROM users WHERE email_normalized=?",
                (email.strip().lower(),),
            ).fetchone()
        endpoint = "/api/admin/auth/login" if row and row[0] == "admin" else "/api/auth/login"
        response = self.client.post(endpoint, json={"email": email, "password": password})
        self.assertEqual(response.status_code, 200, response.text)

    def post_zip(self, data=None, filename="export.zip", csrf=True):
        headers = {"X-CSRF-Token": self.client.cookies.get("job_beeper_csrf", "")} if csrf else {}
        return self.client.post("/api/preferences/linkedin", files={
            "file": (filename, export_zip() if data is None else data, "application/zip")
        }, headers=headers)

    def test_auth_csrf_and_member_only(self):
        self.assertEqual(self.post_zip().status_code, 401)
        self.login("one@example.com", "password-for-member-one")
        self.assertEqual(self.post_zip(csrf=False).status_code, 403)
        self.login("admin@example.com", "password-for-admin-user")
        self.assertEqual(self.post_zip().status_code, 403)

    def test_parse_is_private_review_only_and_apply_preserves_other_preferences(self):
        self.login("one@example.com", "password-for-member-one")
        before = user_preferences.get_user_preferences(self.db, self.member["id"])
        other_before = user_preferences.get_user_preferences(self.db, self.other["id"])
        parsed = self.post_zip()
        self.assertEqual(parsed.status_code, 200, parsed.text)
        self.assertEqual(parsed.headers.get("cache-control"), "no-store")
        self.assertEqual(set(parsed.json()["suggestions"]), {"target_roles", "skills"})
        self.assertIn("Python", parsed.json()["suggestions"]["skills"])
        self.assertNotIn("Private", parsed.text)
        self.assertEqual(before, user_preferences.get_user_preferences(self.db, self.member["id"]))
        # Simulate selection in the form and its normal explicit Save operation.
        payload = {key: before[key] for key in user_preferences.PREFERENCE_DEFAULTS}
        payload["skills"] = before["skills"] + ["Python"]
        with patch.object(radar, "refresh_user_job_evaluations"):
            saved = self.client.put("/api/preferences", json=payload, headers={
                "X-CSRF-Token": self.client.cookies.get("job_beeper_csrf")
            })
        self.assertEqual(saved.status_code, 200, saved.text)
        after = saved.json()["preferences"]
        for key in user_preferences.PREFERENCE_DEFAULTS:
            self.assertEqual(after[key], payload[key], key)
        self.assertEqual(other_before, user_preferences.get_user_preferences(self.db, self.other["id"]))

    def test_preferences_linkedin_keeps_explicit_skill_missing_from_catalog(self):
        self.login("one@example.com", "password-for-member-one")
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("Skills.csv", "Name\nWorkday Financials\n")
        response = self.post_zip(output.getvalue())
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["suggestions"]["skills"], ["Workday Financials"])

    def test_resume_taxonomy_filters_nested_roles_and_keeps_user_skill_suggestions(self):
        parsed = {"suggestions": {
            "target_roles": ["Engineering", "Not a role"],
            "skills": ["Workday Financials"],
        }}
        with patch.object(radar.resume_parser, "parse_resume", return_value=parsed):
            result = radar._parse_resume_with_taxonomy("candidate.pdf", b"sample")
        self.assertEqual(result["suggestions"]["target_roles"], ["Engineering"])
        self.assertEqual(result["suggestions"]["skills"], ["Workday Financials"])

    def test_only_zip_and_invalid_zip_do_not_change_preferences(self):
        self.login("one@example.com", "password-for-member-one")
        before = user_preferences.get_user_preferences(self.db, self.member["id"])
        for filename, data in (("Skills.csv", b"Name\nPython\n"), ("export.zip", b"not a zip"),
                               ("export.zip", b"x" * (20 * 1024 * 1024 + 1))):
            with self.subTest(filename=filename, size=len(data)):
                self.assertEqual(self.post_zip(data, filename).status_code, 422)
        self.assertEqual(before, user_preferences.get_user_preferences(self.db, self.member["id"]))


if __name__ == "__main__":
    unittest.main()
