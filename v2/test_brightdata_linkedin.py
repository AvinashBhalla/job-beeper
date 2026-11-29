from __future__ import annotations

import unittest

from v2 import brightdata_linkedin
from v2.skills_extractor import merge_description_skills


class BrightDataLinkedInNormalizerTests(unittest.TestCase):
    def test_formatted_description_is_normalized_to_complete_readable_text(self):
        description = (
            "<p>Build services with Java and Spring Boot.</p>"
            "<h2>Qualifications</h2><ul>"
            "<li>Experience with PostgreSQL</li>"
            "<li>Deploy using Docker and Kubernetes</li>"
            "</ul><p>Final paragraph: maintain production systems.</p>"
        )
        result = brightdata_linkedin.normalize_provider_job({
            "job_posting_id": "4495821724",
            "job_title": "Backend Engineer",
            "company_name": "Example Co",
            "job_location": "Bengaluru, India",
            "url": "https://www.linkedin.com/jobs/view/4495821724/",
            "job_description_formatted": description,
        })

        self.assertIsNotNone(result)
        self.assertIn("Build services with Java and Spring Boot.", result["description"])
        self.assertIn("• Experience with PostgreSQL", result["description"])
        self.assertIn("• Deploy using Docker and Kubernetes", result["description"])
        self.assertTrue(result["description"].endswith("Final paragraph: maintain production systems."))
        self.assertNotIn("<p>", result["description"])
        self.assertNotIn("&amp;", result["description"])
        details = merge_description_skills(result["source_details"], result["description"])
        self.assertEqual(
            details["key_skills"],
            ["Java", "Spring Boot", "PostgreSQL", "Docker", "Kubernetes"],
        )
        self.assertEqual(details["key_skills_source"], "job_description")


if __name__ == "__main__":
    unittest.main()
