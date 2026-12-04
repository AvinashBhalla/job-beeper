from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet

from v2 import career_evidence


class CareerEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "career.sqlite3"
        with career_evidence._connect(self.db) as conn:
            conn.execute("CREATE TABLE users(id INTEGER PRIMARY KEY)")
            conn.execute("INSERT INTO users(id) VALUES(1),(2)")
        career_evidence.init_schema(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_evidence_is_encrypted_and_scoped_to_the_user(self):
        key = Fernet.generate_key().decode("ascii")
        item = {"kind": "experience", "text": "Built a search service", "source_ref": "resume:1"}
        with patch.dict("os.environ", {career_evidence.ENCRYPTION_KEY_ENV: key}):
            self.assertEqual(career_evidence.replace_source(self.db, 1, "resume", [item]), 1)
            stored = career_evidence.list_for_user(self.db, 1)
            self.assertEqual(stored[0]["content"], item["text"])
            self.assertEqual(career_evidence.list_for_user(self.db, 2), [])
            with career_evidence._connect(self.db) as conn:
                ciphertext = bytes(conn.execute(
                    "SELECT payload_ciphertext FROM candidate_career_evidence WHERE user_id=1"
                ).fetchone()[0])
            self.assertNotIn(item["text"].encode(), ciphertext)
            self.assertEqual(career_evidence.clear_for_user(self.db, 1), 1)

    def test_missing_key_fails_closed_without_deleting_saved_items(self):
        key = Fernet.generate_key().decode("ascii")
        item = {"kind": "skill", "text": "Python", "source_ref": "skills.csv"}
        with patch.dict("os.environ", {career_evidence.ENCRYPTION_KEY_ENV: key}):
            career_evidence.replace_source(self.db, 1, "linkedin", [item])
        with patch.dict("os.environ", {career_evidence.ENCRYPTION_KEY_ENV: ""}):
            with self.assertRaises(career_evidence.CareerEvidenceKeyError):
                career_evidence.replace_source(self.db, 1, "linkedin", [
                    {"kind": "skill", "text": "SQL", "source_ref": "skills.csv"},
                ])
            with self.assertRaises(career_evidence.CareerEvidenceKeyError):
                career_evidence.list_for_user(self.db, 1)
        with career_evidence._connect(self.db) as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM candidate_career_evidence WHERE user_id=1"
            ).fetchone()[0], 1)
