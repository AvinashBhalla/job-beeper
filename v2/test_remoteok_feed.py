import json
import unittest
from unittest.mock import MagicMock, Mock, patch

import requests

from v2 import remoteok_feed as feed


def response_for(payload):
    response = MagicMock(spec=requests.Response)
    response.status_code = 200
    response.iter_content.return_value = [json.dumps(payload).encode()]
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    return response


class RemoteOkFeedTests(unittest.TestCase):
    def test_fetch_preserves_full_description_and_attribution(self):
        description = "<p>Remote worldwide</p><ul><li>3+ years of Python.</li></ul>"
        response = response_for([
            {"legal": "Link to Remote OK and mention it as a source."},
            {
                "id": "123", "position": "Software Engineer", "company": "Example",
                "url": "https://remoteok.com/remote-jobs/software-engineer-example-123",
                "location": "Worldwide", "description": description, "tags": ["python"],
                "epoch": 1796013638,
            },
        ])
        get = Mock(return_value=response)

        job, = feed.fetch_jobs(requests.Session(), get=get)

        self.assertEqual(job.description, description)
        self.assertEqual(job.source_details["listing_url"], job.url)
        self.assertTrue(job.source_details["attribution_required"])
        self.assertEqual(job.source_details["key_skills"], ["python"])
        self.assertEqual(job.posted_precision, "minute")
        self.assertEqual(get.call_args.args, (feed.API_URL,))
        self.assertTrue(get.call_args.kwargs["stream"])
        self.assertEqual(get.call_args.kwargs["timeout"], (5, 20))
        self.assertIn("application/json", get.call_args.kwargs["headers"]["Accept"])

    def test_rejects_noncanonical_urls_and_duplicate_ids(self):
        payload = [
            {"id": "same", "position": "Engineer", "company": "A", "url": "https://remoteok.com/remote-jobs/one", "description": "Remote worldwide", "location": "Worldwide"},
            {"id": "same", "position": "Engineer", "company": "A", "url": "https://remoteok.com/remote-jobs/one", "description": "Remote worldwide", "location": "Worldwide"},
            {"id": "bad", "position": "Engineer", "company": "B", "url": "https://remoteok.com.evil.example/remote-jobs/bad", "description": "Remote worldwide", "location": "Worldwide"},
            {"id": "relative", "position": "Engineer", "company": "C", "url": "/remote-jobs/relative", "description": "Remote worldwide", "location": "Worldwide"},
        ]
        job, = feed.fetch_jobs(requests.Session(), get=Mock(return_value=response_for(payload)))
        self.assertEqual(job.job_id, "same")

    def test_rejects_oversized_payload(self):
        response = response_for([])
        response.iter_content.return_value = [b"x" * 9]
        with patch.object(feed, "MAX_RESPONSE_BYTES", 8):
            with self.assertRaisesRegex(ValueError, "size limit"):
                feed.fetch_jobs(requests.Session(), get=Mock(return_value=response))
