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

    def test_theirstack_jobs_use_the_original_job_board_label(self):
        self.assertEqual(
            display_source_name("theirstack_api", {"job_board": "wellfound"}),
            "Wellfound",
        )
        self.assertEqual(
            display_source_name("theirstack_api", {"job_board": "linkedin"}),
            "LinkedIn",
        )
        self.assertEqual(
            display_source_name("theirstack_api", '{"job_board":"hirist"}'),
            "Hirist",
        )


if __name__ == "__main__":
    unittest.main()
