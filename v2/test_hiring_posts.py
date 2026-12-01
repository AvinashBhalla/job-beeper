import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from v2 import hiring_posts, radar


class HiringPostsTests(unittest.TestCase):
    def test_scan_keeps_official_direct_replies_and_updates_changed_or_removed_posts(self):
        title = "Ask HN: Who is hiring? (November 2026)"
        search = {"hits": [
            {"title": title, "objectID": "1", "author": "someone-else"},
            {"title": "Ask HN: Who wants to be hired? (November 2026)", "objectID": "2", "author": "whoishiring"},
            {"title": title, "objectID": "3", "author": "whoishiring"},
        ]}
        public_job_url = "https://jobs.example.org/developer"
        direct = {"parent_id": 3, "id": 4, "type": "comment", "created_at_i": 1793650000,
                  "text": f'Example | Developer | Remote, India<p>We are hiring. <a href="{public_job_url}?utm_source=hn">Apply</a>'}
        seeker = {**direct, "id": 5, "text": "Candidate | Developer | India<p>I'm a developer willing to relocate for hire."}
        restricted = {**direct, "id": 6, "text": "Example | Developer | Remote (worldwide)<p>We are hiring in the US only."}
        reply = {**direct, "id": 7, "parent_id": 4}
        unlinked = {**direct, "id": 8, "text": "Example | Engineer | Remote worldwide<p>We are hiring. Apply via the original post."}
        thread = {"id": 3, "author": "whoishiring", "title": title,
                  "children": [direct, seeker, restricted, reply, unlinked]}
        with TemporaryDirectory(ignore_cleanup_errors=True) as directory, patch.object(radar, "DB_PATH", Path(directory) / "jobs.db"):
            radar.init_db()
            job = radar.normalize_job("greenhouse", "gh-example-123", "Example", "Developer", "India", public_job_url,
                                      None, "unknown", "Develop products and work with the platform team.")
            radar.upsert_jobs([job], {"notifications_enabled": False})
            with patch.object(hiring_posts, "_get_json", side_effect=[search, thread]) as request:
                self.assertEqual(hiring_posts.scan(radar.DB_PATH), 2)
            self.assertEqual(request.call_args_list[1].args, ("items/3",))
            posts = hiring_posts.recent(radar.DB_PATH)
            self.assertEqual([post["id"] for post in posts], [8, 4])
            self.assertIsNone(posts[0]["job_id"])
            self.assertEqual(posts[1]["job_id"], 1)
            self.assertEqual(posts[1]["post_url"], "https://news.ycombinator.com/item?id=4")
            self.assertNotIn("links", posts[1])

            with patch.object(hiring_posts, "_get_json", side_effect=[search, {**thread, "children": None}]):
                with self.assertRaises(ValueError):
                    hiring_posts.scan(radar.DB_PATH)
            self.assertEqual(len(hiring_posts.recent(radar.DB_PATH)), 2)
            updated = {**unlinked, "text": "Example | Junior Engineer | Remote, India<p>We are hiring. Apply in the post."}
            closed = {**direct, "text": direct["text"] + "<p>Edit: this position has been filled."}
            with patch.object(hiring_posts, "_get_json", side_effect=[search, {**thread, "children": [updated, closed]}]):
                self.assertEqual(hiring_posts.scan(radar.DB_PATH), 1)
            self.assertEqual([post["title"] for post in hiring_posts.recent(radar.DB_PATH)], ["Junior Engineer"])

    def test_endpoint_requires_sign_in(self):
        self.assertEqual(TestClient(radar.app).get("/api/hiring-posts").status_code, 401)
