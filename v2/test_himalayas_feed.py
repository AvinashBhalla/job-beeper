import json
import time
import unittest
from unittest.mock import Mock

import requests

from v2 import himalayas_feed as feed


GUID = "https://himalayas.app/companies/example/jobs/engineer"
NOW = int(time.time())
JOB = {
    "guid": GUID,
    "applicationLink": f"{GUID}?utm_source=api",
    "title": "Platform Engineer",
    "companyName": "Example",
    "description": "<p><strong>Requirements:</strong></p><ul><li>3 years of Python.</li></ul>",
    "locationRestrictions": ["India", "Philippines"],
    "timezoneRestrictions": [5.5, 8],
    "expiryDate": NOW + 86400,
    "pubDate": NOW - 120,
}


def mock_session(payload=None, status=200):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(payload).encode()
    response._content_consumed = True
    return Mock(spec=requests.Session, **{"get.return_value": response})


class HimalayasFeedTests(unittest.TestCase):
    def test_explicit_india_preserves_links_description_and_update_time(self):
        job = feed.parse_job(JOB, now=NOW)
        self.assertEqual(job.guid, GUID)
        self.assertEqual(job.application_url, JOB["applicationLink"])
        self.assertEqual(job.description, "**Requirements:**\n\n- 3 years of Python.")
        self.assertEqual(job.expires_at, JOB["expiryDate"])
        self.assertEqual(job.updated_at, JOB["pubDate"])
        self.assertIsNotNone(feed.parse_job({**JOB, "timezoneRestrictions": []}, now=NOW))
        self.assertIsNotNone(feed.parse_job(
            {**JOB, "description": "<p>Collaborate with our U.S.-based team.</p>"}, now=NOW,
        ))

    def test_rejects_ambiguous_conflicting_expired_or_invalid_candidates(self):
        for overrides in (
            {"locationRestrictions": []},
            {"locationRestrictions": ["United States"]},
            {"timezoneRestrictions": [-5, 5]},
            {"timezoneRestrictions": None},
            {"expiryDate": NOW},
            {"expiryDate": None},
            {"title": "Web Developer (U.S. Based, Remote Contractor)"},
            {"description": "<p>Applicants must reside in the United States.</p>"},
            {"description": "<p>Remote across APAC, excluding India.</p>"},
            {"guid": "https://himalayas.app.evil/companies/example/jobs/engineer"},
            {"applicationLink": "https://example.com/apply"},
            {"applicationLink": "https://himalayas.app/companies/example/jobs/another-role"},
        ):
            with self.subTest(overrides=overrides):
                self.assertIsNone(feed.parse_job({**JOB, **overrides}, now=NOW))

    def test_search_requests_one_explicit_india_page(self):
        session = mock_session({"jobs": [JOB, {**JOB, "locationRestrictions": []}]})
        self.assertEqual([job.guid for job in feed.search_india_page(session, 2)], [GUID])
        session.get.assert_called_once_with(
            f"{feed.API}/search",
            params={"country": "IN", "exclude_worldwide": "true", "sort": "recent", "page": 2},
            timeout=(4, 10), stream=True, allow_redirects=False,
        )

    def test_detail_returns_current_data_and_suppresses_410_and_expired_results(self):
        current = {**JOB, "title": "Updated title"}
        session = mock_session({"job": current})
        self.assertEqual(feed.check_job(session, GUID).title, "Updated title")
        self.assertEqual(session.get.call_args.args[0], f"{feed.API}/companies/example/jobs/engineer")
        self.assertIsNone(feed.check_job(mock_session(status=410), GUID))
        self.assertIsNone(feed.check_job(mock_session({"job": {**JOB, "expiryDate": NOW}}), GUID))

    def test_missing_rate_limited_and_unavailable_details_remain_errors(self):
        for status in (404, 429, 503):
            with self.subTest(status=status), self.assertRaises(requests.HTTPError) as failure:
                feed.check_job(mock_session(status=status), GUID)
            self.assertEqual(failure.exception.response.status_code, status)

    def test_rejects_redirects_bad_shapes_and_untrusted_detail_paths(self):
        for session in (mock_session(status=302), mock_session({"jobs": {}})):
            with self.assertRaises(ValueError):
                feed.search_india_page(session)
        with self.assertRaises(ValueError):
            feed.check_job(mock_session({"job": {**JOB, "guid": f"{GUID}-other"}}), GUID)
        session = mock_session()
        with self.assertRaises(ValueError):
            feed.check_job(session, f"{GUID}/../../other")
        session.get.assert_not_called()

    def test_caps_response_size(self):
        session = mock_session({"jobs": ["x" * feed.MAX_RESPONSE_BYTES]})
        with self.assertRaisesRegex(ValueError, "size limit"):
            feed.search_india_page(session)
