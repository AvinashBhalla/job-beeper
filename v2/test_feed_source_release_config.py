import json
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent
REQUIRED_PRODUCTION_SOURCES = {"remoteok", "himalayas", "jobicy"}


class FeedSourceReleaseConfigTests(unittest.TestCase):
    def test_production_enables_only_reviewed_public_feed_sources(self):
        config = json.loads((ROOT / "config.prod.json").read_text(encoding="utf-8"))
        enabled = config["source_enabled"]
        self.assertTrue(REQUIRED_PRODUCTION_SOURCES.issubset({
            source for source, value in enabled.items() if value
        }))
        self.assertFalse(enabled["weworkremotely"])
        self.assertNotIn("hiringcafe", enabled)
        self.assertEqual(config["poll_seconds"]["himalayas"], 3600)
        self.assertEqual(config["config_version"], 27)

    def test_dev_and_default_have_feed_cadence_and_flags(self):
        for filename in ("config.json", "config.dev.json", "config.prod.json"):
            with self.subTest(config=filename):
                config = json.loads((ROOT / filename).read_text(encoding="utf-8"))
                enabled = config["source_enabled"]
                self.assertFalse(config["source_enabled"]["weworkremotely"])
                self.assertEqual(config["poll_seconds"]["himalayas"], 3600)
                self.assertEqual(config["poll_seconds"]["remoteok"], 900)
                self.assertEqual(config["poll_seconds"]["weworkremotely"], 600)
                self.assertEqual(config["poll_seconds"]["jobicy"], 3600)
                self.assertEqual(config["poll_seconds"]["theirstack_api"], 900)
                expected = filename != "config.json"
                for source in REQUIRED_PRODUCTION_SOURCES:
                    self.assertEqual(bool(enabled[source]), expected)
                if filename == "config.json":
                    self.assertFalse(enabled["brightdata_linkedin"])
