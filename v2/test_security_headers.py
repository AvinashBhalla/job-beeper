import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from v2.radar import app


class SecurityHeadersTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_dashboard_responses_include_security_headers(self):
        response = self.client.get("/dashboard/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(response.headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(response.headers.get("Referrer-Policy"), "strict-origin-when-cross-origin")
        self.assertIn("frame-ancestors 'none'", response.headers.get("Content-Security-Policy", ""))

    def test_api_schema_and_cross_origin_defaults_are_closed(self):
        self.assertEqual(self.client.get("/docs").status_code, 404)
        self.assertEqual(self.client.get("/openapi.json").status_code, 404)
        response = self.client.options(
            "/api/auth/me",
            headers={
                "Origin": "https://untrusted.example",
                "Access-Control-Request-Method": "POST",
            },
        )
        self.assertNotIn("access-control-allow-origin", response.headers)

    def test_authenticated_session_requests_are_rate_limited(self):
        with (
            patch("v2.radar._API_SESSION_RATE_LIMIT", 2),
            patch("v2.radar.auth.get_session_user", return_value=None),
        ):
            self.client.cookies.set("job_beeper_session", "rate-limit-test-session")
            self.client.get("/api/auth/me")
            self.client.get("/api/auth/me")
            response = self.client.get("/api/auth/me")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers.get("Retry-After"), "60")
        self.assertEqual(response.headers.get("X-Content-Type-Options"), "nosniff")


if __name__ == "__main__":
    unittest.main()
