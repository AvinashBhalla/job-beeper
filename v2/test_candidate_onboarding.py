"""API tests for email signup and the required candidate onboarding flow."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from v2 import candidate_profile, radar, user_preferences


class CandidateOnboardingApiTests(unittest.TestCase):
    def setUp(self):
        # Some existing request helpers keep a SQLite handle alive until GC;
        # tolerate that short-lived Windows file lock during fixture cleanup.
        self.temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = Path(self.temp_dir.name) / "onboarding.sqlite3"
        self.db_patch = patch.object(radar, "DB_PATH", self.db_path)
        self.db_patch.start()
        radar.init_db()
        user_preferences.init_preferences_schema(self.db_path)
        candidate_profile.init_schema(self.db_path)
        self.client = TestClient(radar.app, base_url="https://testserver")

    def tearDown(self):
        self.client.close()
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def _signup(self, email="candidate@example.com"):
        return self.client.post(
            "/api/auth/signup",
            json={"name": "Candidate Name", "email": email, "password": "candidate-password-long"},
        )

    def _csrf_headers(self):
        return {"X-CSRF-Token": self.client.cookies.get("job_beeper_csrf", "")}

    def _complete_payload(self):
        return {
            "name": "Updated Candidate",
            "phone": "202-555-0100",
            "phone_region": "US",
            "target_roles": ["Python Developer"],
            "skills": ["Python", "FastAPI"],
            "locations": ["Bengaluru"],
            "candidate_experience_years": 4,
            "work_modes": ["Hybrid"],
            "remote_worldwide": False,
            "remote_only": False,
            "resume_reviewed": True,
            "certifications": ["Cloud Certificate"],
            "education": [{"degree": "BSc"}],
            "positions": [{"title": "Engineer"}],
            "projects": [{"name": "API"}],
        }

    def _mark_resume_processed(self, user_id, processed_at=None):
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(
                "UPDATE candidate_profiles SET resume_processed_at=? WHERE user_id=?",
                (time.time() if processed_at is None else processed_at, user_id),
            )

    def test_signup_validates_details_creates_member_and_issues_session(self):
        for body in (
            {"name": "   ", "email": "bad@example.com", "password": "candidate-password-long"},
            {"name": "Candidate", "email": "candidate@example.com", "password": "short"},
        ):
            with self.subTest(body=body):
                self.assertEqual(self.client.post("/api/auth/signup", json=body).status_code, 422)

        response = self._signup()
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["user"]["email"], "candidate@example.com")
        self.assertEqual(response.json()["user"]["role"], "user")
        self.assertTrue(response.json()["onboarding_required"])
        self.assertTrue(self.client.cookies.get("job_beeper_session"))
        self.assertTrue(self.client.cookies.get("job_beeper_csrf"))
        self.assertEqual(self.client.get("/api/auth/me").status_code, 200)
        state = self.client.get("/api/onboarding")
        self.assertEqual(state.status_code, 200)
        self.assertTrue(state.json()["required"])
        self.assertFalse(state.json()["complete"])
        self.assertEqual(state.json()["profile"]["name"], "Candidate Name")

    def test_duplicate_signup_fails_without_replacing_existing_account(self):
        self.assertEqual(self._signup().status_code, 201)
        self.client.post("/api/auth/logout", headers=self._csrf_headers())
        duplicate = self._signup()
        self.assertEqual(duplicate.status_code, 409)

    def test_onboarding_gate_allows_setup_routes_and_blocks_regular_workspace(self):
        self.assertEqual(self._signup().status_code, 201)
        blocked = self.client.get("/api/jobs")
        self.assertEqual(blocked.status_code, 428, blocked.text)
        self.assertEqual(self.client.get("/api/onboarding").status_code, 200)
        denied_without_csrf = self.client.post("/api/onboarding/complete", json=self._complete_payload())
        self.assertEqual(denied_without_csrf.status_code, 403)

    def test_legacy_skip_does_not_bypass_setup_on_next_signin(self):
        self.assertEqual(self._signup().status_code, 201)
        denied_without_csrf = self.client.post("/api/onboarding/skip")
        self.assertEqual(denied_without_csrf.status_code, 403)

        skipped = self.client.post("/api/onboarding/skip", headers=self._csrf_headers())
        self.assertEqual(skipped.status_code, 200, skipped.text)
        self.assertTrue(skipped.json()["required"])
        self.assertFalse(skipped.json()["complete"])
        self.assertTrue(skipped.json()["skipped"])
        self.assertEqual(self.client.get("/api/jobs").status_code, 428)

        self.client.post("/api/auth/logout", headers=self._csrf_headers())
        login = self.client.post(
            "/api/auth/login",
            json={"email": "candidate@example.com", "password": "candidate-password-long"},
        )
        self.assertEqual(login.status_code, 200, login.text)
        state = self.client.get("/api/onboarding")
        self.assertEqual(state.status_code, 200)
        self.assertTrue(state.json()["required"])
        self.assertTrue(state.json()["skipped"])

    def test_resume_is_required_and_must_be_recent_before_completion(self):
        self.assertEqual(self._signup().status_code, 201)
        payload = self._complete_payload()
        no_resume = self.client.post("/api/onboarding/complete", json=payload, headers=self._csrf_headers())
        self.assertEqual(no_resume.status_code, 422)
        self.assertIn("Upload and parse your resume", no_resume.json()["detail"])

        user_id = self.client.get("/api/auth/me").json()["user"]["id"]
        self._mark_resume_processed(user_id, time.time() - candidate_profile.ONBOARDING_TTL_SECONDS - 1)
        stale_resume = self.client.post("/api/onboarding/complete", json=payload, headers=self._csrf_headers())
        self.assertEqual(stale_resume.status_code, 422)
        self.assertIn("Upload and parse your resume", stale_resume.json()["detail"])

        with patch("v2.resume_parser.parse_resume", return_value={"suggestions": {"skills": ["Python"]}}) as parser:
            parsed = self.client.post(
                "/api/onboarding/resume",
                files={"file": ("resume.pdf", b"test resume bytes", "application/pdf")},
                headers=self._csrf_headers(),
            )
        self.assertEqual(parsed.status_code, 200, parsed.text)
        parser.assert_called_once()
        payload["resume_reviewed"] = False
        unreviewed = self.client.post("/api/onboarding/complete", json=payload, headers=self._csrf_headers())
        self.assertEqual(unreviewed.status_code, 422)
        self.assertIn("Review and confirm", unreviewed.json()["detail"])

    def test_phone_country_and_validation_endpoints_follow_onboarding_auth_and_csrf(self):
        self.assertEqual(self.client.get("/api/onboarding/phone-countries").status_code, 401)
        self.assertEqual(self._signup().status_code, 201)
        countries = self.client.get("/api/onboarding/phone-countries")
        self.assertEqual(countries.status_code, 200, countries.text)
        india = next(item for item in countries.json()["countries"] if item["region"] == "IN")
        self.assertEqual(india["calling_code"], "+91")
        self.assertEqual(india["possible_lengths"], [10])
        self.assertEqual(
            self.client.post("/api/onboarding/validate-phone", json={"region": "US", "number": "2025550100"}).status_code,
            403,
        )
        valid = self.client.post(
            "/api/onboarding/validate-phone",
            json={"region": "US", "number": "202-555-0100"},
            headers=self._csrf_headers(),
        )
        self.assertEqual(valid.status_code, 200, valid.text)
        self.assertEqual(valid.json(), {"valid": True, "e164": "+12025550100", "message": ""})
        invalid = self.client.post(
            "/api/onboarding/validate-phone",
            json={"region": "IN", "number": "123"},
            headers=self._csrf_headers(),
        )
        self.assertEqual(invalid.status_code, 200)
        self.assertFalse(invalid.json()["valid"])
        self.assertIsNone(invalid.json()["e164"])

    def test_completion_requires_explicit_experience_and_stores_phone_as_e164(self):
        self.assertEqual(self._signup().status_code, 201)
        with patch("v2.resume_parser.parse_resume", return_value={"suggestions": {}}):
            parsed = self.client.post(
                "/api/onboarding/resume",
                files={"file": ("resume.pdf", b"test resume bytes", "application/pdf")},
                headers=self._csrf_headers(),
            )
        self.assertEqual(parsed.status_code, 200, parsed.text)
        payload = self._complete_payload()
        payload["candidate_experience_years"] = ""
        payload["locations"] = ["Anywhere in the World"]
        payload["phone"] = "not a phone"
        invalid_phone = self.client.post(
            "/api/onboarding/complete", json=payload, headers=self._csrf_headers()
        )
        self.assertEqual(invalid_phone.status_code, 422)
        self.assertNotIn("not a phone", invalid_phone.text)

        payload["phone"] = "2025550100"
        payload["candidate_experience_years"] = None
        missing_experience = self.client.post(
            "/api/onboarding/complete", json=payload, headers=self._csrf_headers()
        )
        self.assertEqual(missing_experience.status_code, 422, missing_experience.text)
        payload["candidate_experience_years"] = 0
        with patch.object(radar, "refresh_user_job_evaluations"):
            completed = self.client.post(
                "/api/onboarding/complete", json=payload, headers=self._csrf_headers()
            )
        self.assertEqual(completed.status_code, 200, completed.text)
        self.assertEqual(completed.json()["preferences"]["candidate_experience_years"], 0)
        state = self.client.get("/api/onboarding").json()
        self.assertEqual(state["profile"]["phone"], "+12025550100")

    def test_onboarding_completion_allows_no_location_for_each_work_mode(self):
        for index, mode in enumerate(("Remote", "Hybrid", "On-site")):
            with self.subTest(mode=mode):
                self.assertEqual(self._signup(f"mode-{index}@example.com").status_code, 201)
                user_id = self.client.get("/api/auth/me").json()["user"]["id"]
                self._mark_resume_processed(user_id)
                payload = self._complete_payload()
                payload.update({
                    "locations": [] if mode == "Remote" else [],
                    "work_modes": [mode],
                    "remote_only": mode == "Remote",
                    "candidate_experience_years": 0,
                })
                if mode != "Remote":
                    with patch.object(radar, "refresh_user_job_evaluations"):
                        missing_location = self.client.post(
                            "/api/onboarding/complete", json=payload, headers=self._csrf_headers()
                        )
                    self.assertEqual(missing_location.status_code, 422, missing_location.text)
                    payload["locations"] = ["Anywhere in the World"]
                with patch.object(radar, "refresh_user_job_evaluations"):
                    response = self.client.post(
                        "/api/onboarding/complete", json=payload, headers=self._csrf_headers()
                    )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(response.json()["preferences"]["onboarding_complete"])
                expected_locations = [] if mode == "Remote" else ["Anywhere in the World"]
                self.assertEqual(response.json()["preferences"]["locations"], expected_locations)
                self.assertEqual(response.json()["preferences"]["work_modes"], [mode])
                self.assertEqual(response.json()["preferences"]["remote_only"], mode == "Remote")

    def test_completion_saves_preferences_and_profile_then_unlocks_workspace(self):
        self.assertEqual(self._signup().status_code, 201)
        user_id = self.client.get("/api/auth/me").json()["user"]["id"]
        with patch("v2.resume_parser.parse_resume", return_value={"suggestions": {}}):
            parsed = self.client.post(
                "/api/onboarding/resume",
                files={"file": ("resume.pdf", b"test resume bytes", "application/pdf")},
                headers=self._csrf_headers(),
            )
        self.assertEqual(parsed.status_code, 200, parsed.text)
        payload = self._complete_payload()
        payload.update({
            "work_modes": ["Remote", "On-site"],
            "remote_worldwide": True,
            "locations": ["India"],
        })
        with patch.object(radar, "refresh_user_job_evaluations"):
            response = self.client.post(
                "/api/onboarding/complete", json=payload, headers=self._csrf_headers()
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["complete"])
        self.assertTrue(response.json()["preferences"]["onboarding_complete"])
        self.assertTrue(response.json()["preferences"]["remote_worldwide"])
        self.assertEqual(response.json()["preferences"]["locations"], ["India"])
        preferences = user_preferences.get_user_preferences(self.db_path, user_id)
        self.assertEqual(preferences["target_roles"], ["Python Developer"])
        self.assertEqual(preferences["skills"], ["Python", "FastAPI"])
        state = self.client.get("/api/onboarding").json()
        self.assertFalse(state["required"])
        self.assertTrue(state["complete"])
        self.assertEqual(state["profile"]["name"], "Updated Candidate")
        self.assertEqual(state["profile"]["phone"], "+12025550100")
        self.assertEqual(state["profile"]["certifications"], ["Cloud Certificate"])
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            profile_json = conn.execute(
                "SELECT profile_json FROM candidate_profiles WHERE user_id=?", (user_id,)
            ).fetchone()[0]
        saved_profile = json.loads(profile_json)
        self.assertEqual(set(saved_profile), {"certifications", "linkedin_profile_imported"})
        self.assertEqual(saved_profile["certifications"], ["Cloud Certificate"])
        self.assertNotIn("positions", saved_profile)
        self.assertNotIn("education", saved_profile)
        self.assertNotIn("projects", saved_profile)
        self.assertEqual(self.client.get("/api/jobs").status_code, 200)

    def test_completion_persists_separate_locations_for_each_work_mode(self):
        self.assertEqual(self._signup().status_code, 201)
        user_id = self.client.get("/api/auth/me").json()["user"]["id"]
        self._mark_resume_processed(user_id)
        payload = self._complete_payload()
        payload.update({
            "work_modes": ["Remote", "Hybrid", "On-site"],
            "remote_only": False,
            "remote_worldwide": True,
            "locations": [],
            "work_mode_locations": {
                "Remote": ["Anywhere in the World"],
                "Hybrid": ["India"],
                "On-site": [],
            },
            "candidate_experience_years": 0,
        })
        invalid = self.client.post("/api/onboarding/complete", json=payload, headers=self._csrf_headers())
        self.assertEqual(invalid.status_code, 422, invalid.text)
        payload["work_mode_locations"]["On-site"] = ["Austin, TX, USA"]
        with patch.object(radar, "refresh_user_job_evaluations"):
            response = self.client.post("/api/onboarding/complete", json=payload, headers=self._csrf_headers())
        self.assertEqual(response.status_code, 200, response.text)
        preferences = response.json()["preferences"]
        self.assertEqual(preferences["work_mode_locations"]["Remote"], ["Anywhere in the World"])
        self.assertEqual(preferences["work_mode_locations"]["Hybrid"], ["India"])
        self.assertEqual(preferences["work_mode_locations"]["On-site"], ["Austin, TX, USA"])
        self.assertEqual(preferences["locations"], ["India", "Austin, TX, USA"])

    def test_selected_modes_can_each_be_set_to_anywhere_without_concrete_locations(self):
        self.assertEqual(self._signup().status_code, 201)
        user_id = self.client.get("/api/auth/me").json()["user"]["id"]
        self._mark_resume_processed(user_id)
        payload = self._complete_payload()
        payload.update({
            "work_modes": ["On-site", "Hybrid", "Remote"],
            "remote_only": False,
            "remote_worldwide": True,
            "locations": [],
            "work_mode_locations": {
                "On-site": ["Anywhere in the World"],
                "Hybrid": ["Anywhere in the World"],
                "Remote": ["Anywhere in the World"],
            },
            "candidate_experience_years": 0,
        })
        with patch.object(radar, "refresh_user_job_evaluations"):
            response = self.client.post("/api/onboarding/complete", json=payload, headers=self._csrf_headers())
        self.assertEqual(response.status_code, 200, response.text)
        preferences = response.json()["preferences"]
        self.assertEqual(preferences["locations"], [])
        for mode in ("On-site", "Hybrid", "Remote"):
            self.assertEqual(preferences["work_mode_locations"][mode], ["Anywhere in the World"])

    def test_onboarding_persists_editable_hybrid_inclusion_and_removed_onsite_locations(self):
        self.assertEqual(self._signup().status_code, 201)
        user_id = self.client.get("/api/auth/me").json()["user"]["id"]
        self._mark_resume_processed(user_id)
        payload = self._complete_payload()
        payload.update({
            "work_modes": ["On-site", "Hybrid"],
            "remote_only": False,
            "remote_worldwide": False,
            "locations": ["Austin, TX", "Boston, MA", "Denver, CO"],
            "work_mode_locations": {
                "On-site": ["Austin, TX", "Boston, MA"],
                "Hybrid": ["Boston, MA", "Denver, CO"],
                "Remote": [],
            },
            "hybrid_includes_onsite_locations": True,
            "hybrid_excluded_onsite_locations": ["Austin, TX"],
            "candidate_experience_years": 0,
        })
        with patch.object(radar, "refresh_user_job_evaluations"):
            response = self.client.post("/api/onboarding/complete", json=payload, headers=self._csrf_headers())
        self.assertEqual(response.status_code, 200, response.text)
        preferences = response.json()["preferences"]
        self.assertTrue(preferences["hybrid_includes_onsite_locations"])
        self.assertEqual(preferences["hybrid_excluded_onsite_locations"], ["Austin, TX"])
        self.assertEqual(preferences["work_mode_locations"]["Hybrid"], ["Boston, MA", "Denver, CO"])

    def test_signup_and_onboarding_endpoints_require_no_prior_auth_only_for_signup(self):
        self.assertEqual(self.client.get("/api/onboarding").status_code, 401)
        self.assertEqual(self.client.post("/api/onboarding/complete", json=self._complete_payload()).status_code, 401)
        self.assertEqual(
            self.client.post(
                "/api/onboarding/resume",
                files={"file": ("resume.pdf", b"bytes", "application/pdf")},
                headers=self._csrf_headers(),
            ).status_code,
            401,
        )
        self.assertEqual(self.client.get("/api/jobs").status_code, 401)
        self.assertEqual(self._signup().status_code, 201)


if __name__ == "__main__":
    unittest.main()
