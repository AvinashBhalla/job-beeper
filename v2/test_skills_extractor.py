import unittest

from v2.skills_extractor import (
    MAX_JOB_DESCRIPTION_CHARS,
    description_to_text,
    extract_job_skills,
    merge_description_skills,
)


class SkillsExtractorTests(unittest.TestCase):
    def test_extracts_skills_from_explicit_free_form_section(self):
        description = (
            "About the job\n\nSkills\n"
            "net fullstack,c#,.net,asp.net core, AI Tool"
        )
        self.assertEqual(
            extract_job_skills(description),
            [".NET Full Stack", "C#", ".NET", "ASP.NET Core", "AI Tool"],
        )

    def test_extracts_skills_from_description_prose(self):
        description = (
            "Build backend services with Java and Spring Boot. "
            "Deploy with Kafka, Redis, AWS, and Docker."
        )
        skills = extract_job_skills(description)
        self.assertEqual(skills, ["Java", "Spring Boot", "Kafka", "Redis", "AWS", "Docker"])

    def test_html_is_readable_and_keeps_bullets_and_final_text(self):
        description = (
            "<p>Role overview</p><ul><li>React</li><li>TypeScript</li></ul>"
            "<p>Final qualification</p>"
        )
        cleaned = description_to_text(description)
        self.assertIn("• React\n• TypeScript", cleaned)
        self.assertTrue(cleaned.endswith("Final qualification"))
        self.assertNotIn("<li>", cleaned)

    def test_keeps_tail_of_long_description_under_safety_limit(self):
        ending = "COMPLETE DESCRIPTION END MARKER"
        description = "Role overview\n" + ("Experience with Python. " * 2_500) + ending
        cleaned = description_to_text(description)
        self.assertLessEqual(len(cleaned), MAX_JOB_DESCRIPTION_CHARS)
        self.assertTrue(cleaned.endswith(ending))

    def test_merges_provider_skills_with_inferred_description_skills(self):
        merged = merge_description_skills(
            {"key_skills": ["PostgreSQL"]},
            "We use Python, FastAPI, and Docker.",
        )
        self.assertEqual(merged["key_skills"], ["PostgreSQL", "Python", "FastAPI", "Docker"])
        self.assertEqual(merged["key_skills_source"], "source_and_job_description")


if __name__ == "__main__":
    unittest.main()
