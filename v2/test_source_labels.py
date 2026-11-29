from __future__ import annotations

import unittest

from v2.source_labels import display_source_name


class DisplaySourceNameTests(unittest.TestCase):
    def test_linkedin_collection_providers_are_presented_as_linkedin(self):
        for source in (
            "linkedin",
            "brightdata_linkedin",
            "hirebase_linkedin",
            "theirstack_api_linkedin",
            "hirebase",
        ):
            with self.subTest(source=source):
                self.assertEqual(display_source_name(source), "LinkedIn")

    def test_other_source_labels_are_preserved(self):
        self.assertEqual(display_source_name("instahyre"), "instahyre")


if __name__ == "__main__":
    unittest.main()
