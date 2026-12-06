"""Focused safety and field-mapping tests for LinkedIn export parsing."""
from __future__ import annotations

import csv
import io
import unittest
import zipfile
from unittest.mock import patch

from v2 import resume_parser
from v2.linkedin_profile_parser import (
    MAX_COMPRESSION_RATIO,
    LinkedInProfileParseError,
    parse_linkedin_export,
)


def make_csv(headers: list[str], rows: list[list[str]]) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(headers)
    writer.writerows(rows)
    return stream.getvalue().encode("utf-8")


def make_zip(entries: list[tuple[str, bytes]], compression=zipfile.ZIP_DEFLATED) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=compression) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return stream.getvalue()


class LinkedInProfileParserTests(unittest.TestCase):
    def test_maps_common_official_export_fields_from_zip(self):
        content = make_zip([
            ("Profile.csv", make_csv(
                ["First Name", "Last Name", "Headline", "Summary", "Geo Location", "Unknown Column"],
                [["ADA", "LOVELACE", "Software Engineer", "Builds useful systems", "Bengaluru", "ignore"]],
            )),
            ("Positions.csv", make_csv(
                ["Company Name", "Title", "Description", "Location", "Started On", "Finished On"],
                [["Analytical Engines", "Engineer", "Built a compiler with Python", "London", "Jan 2020", "Present"]],
            )),
            ("PhoneNumbers.csv", make_csv(["Number", "Type", "Extension"], [["+1 202-555-0100", "Mobile", "9"]])),
            ("Skills.csv", make_csv(["Name", "Unrecognized"], [["Python", "ignore"], ["SQL", "ignore"]])),
            ("Education.csv", make_csv(
                ["School Name", "Degree Name", "Field Of Study"], [["University", "MSc", "Mathematics"]]
            )),
            ("Certifications.csv", make_csv(
                ["Name", "Authority", "License Number"], [["Cloud Certificate", "Issuer", "ABC-1"]]
            )),
            ("Projects.csv", make_csv(
                ["Title", "Description", "URL"], [["Engine", "Built an engine", "https://example.test"]]
            )),
            ("Connections.csv", b"irrelevant,unknown\nprivate,data\n"),
        ])
        result = parse_linkedin_export("linkedin-data.zip", content)
        suggestions = result["suggestions"]
        self.assertEqual(set(suggestions), {
            "target_roles", "skills", "locations", "candidate_experience_years",
            "remote_only", "work_modes", "certifications", "profile_details", "name", "phone",
        })
        self.assertIn("Engineering", suggestions["target_roles"])
        self.assertNotIn("Engineer", suggestions["target_roles"])
        self.assertEqual(suggestions["skills"], ["Python", "SQL"])
        self.assertTrue(all(isinstance(skill, str) for skill in suggestions["skills"]))
        self.assertEqual(suggestions["locations"], [])
        self.assertIsNone(suggestions["candidate_experience_years"])
        self.assertEqual(suggestions["name"], "Ada Lovelace")
        self.assertEqual(suggestions["phone"], "+12025550100")
        self.assertIn("name", result["found_fields"])
        self.assertIn("phone", result["found_fields"])
        self.assertEqual(suggestions["certifications"], ["Cloud Certificate"])
        self.assertEqual(suggestions["profile_details"].keys(), {"certifications"})
        self.assertEqual(suggestions["profile_details"]["certifications"][0]["fields"]["authority"], "Issuer")
        self.assertEqual(suggestions["name"], "Ada Lovelace")
        self.assertEqual(suggestions["phone"], "+12025550100")
        for private_history in ("Analytical Engines", "Jan 2020", "London", "University", "'title': 'Engine'"):
            self.assertNotIn(private_history, str(suggestions))
        career_text = "\n".join(item["text"] for item in result["career_evidence"])
        for confirmed_detail in ("Company: Analytical Engines", "Started: Jan 2020", "Title: Engine"):
            self.assertIn(confirmed_detail, career_text)
        self.assertNotIn("skills", suggestions["profile_details"])
        self.assertTrue(result["requires_confirmation"])
        self.assertTrue(all("source" in row and "evidence" in row
                            for section in ("certifications",)
                            for row in suggestions["profile_details"][section]))
        self.assertNotIn("ignore", str(result))
        self.assertNotIn("private", str(result))
        self.assertNotIn("Builds useful systems", str(suggestions))

    def test_accepts_single_supported_csv_and_unknown_columns(self):
        content = make_csv(["skill name", "extra field"], [["Kubernetes", "ignored"]])
        result = parse_linkedin_export("Skills.csv", content)
        self.assertEqual(result["suggestions"]["skills"], ["Kubernetes"])
        self.assertNotIn("extra", str(result))

    def test_keeps_explicit_unknown_skill_and_scans_profile_positions_and_projects(self):
        content = make_zip([
            ("Profile.csv", make_csv(
                ["First Name", "Last Name", "Summary"],
                [["Ada", "Lovelace", "Experienced with risk management and financial planning."]],
            )),
            ("Positions.csv", make_csv(
                ["Title", "Description"],
                [["Finance Analyst", "Used Microsoft Excel for financial reporting and forecasting."]],
            )),
            ("Projects.csv", make_csv(
                ["Title", "Description"],
                [["Insights Dashboard", "Built Data Storytelling dashboards with Tableau."]],
            )),
            ("Skills.csv", make_csv(["Name"], [["Workday Financials"]])),
        ])
        extra_skills = (*resume_parser.SKILLS, "Risk Management", "Data Storytelling")
        skills = parse_linkedin_export(
            "export.zip", content, extra_skills=extra_skills,
        )["suggestions"]["skills"]
        for skill in (
            "Workday Financials", "Risk Management", "Financial Planning",
            "Microsoft Excel", "Financial Reporting", "Forecasting",
            "Data Storytelling", "Tableau",
        ):
            self.assertIn(skill, skills)

    def test_unknown_columns_and_empty_content_produce_no_fabricated_suggestions(self):
        result = parse_linkedin_export("Profile.csv", make_csv(["mystery"], [["value"]]))
        self.assertEqual(result["suggestions"]["profile_details"], {})
        self.assertEqual(result["suggestions"]["skills"], [])
        self.assertIsNone(result["suggestions"]["candidate_experience_years"])
        self.assertEqual(result["found_fields"], [])
        with self.assertRaises(LinkedInProfileParseError):
            parse_linkedin_export("Profile.csv", b"")
        empty_zip = make_zip([("Profile.csv", b"")])
        empty_result = parse_linkedin_export("export.zip", empty_zip)
        self.assertEqual(empty_result["found_fields"], [])

    def test_maps_position_titles_to_shared_categories_and_never_calculates_experience(self):
        content = make_zip([("Positions.csv", make_csv(
            ["Title", "Company Name", "Started On", "Finished On"],
            [
                ["Backend Engineer", "One", "Jan 2020", "Jan 2022"],
                ["Senior Engineer", "Two", "Jan 2021", "Jan 2023"],
            ],
        ))])
        suggestions = parse_linkedin_export("export.zip", content)["suggestions"]
        self.assertEqual(suggestions["target_roles"], ["Backend", "Engineering"])
        self.assertIsNone(suggestions["candidate_experience_years"])
        self.assertNotIn("Backend Engineer", suggestions["target_roles"])

    def test_skills_are_inferred_from_allowed_profile_csv_text(self):
        content = make_zip([("Positions.csv", make_csv(
            ["Title", "Description"], [["Machine Learning Engineer", "Built models with PyTorch and TensorFlow."]]
        ))])
        suggestions = parse_linkedin_export("export.zip", content)["suggestions"]
        self.assertIn("Data & AI", suggestions["target_roles"])
        self.assertIn("PyTorch", suggestions["skills"])
        self.assertIn("TensorFlow", suggestions["skills"])
        self.assertIsNone(suggestions["candidate_experience_years"])

    def test_role_categories_use_position_titles_not_description_or_education_keywords(self):
        content = make_zip([
            ("Positions.csv", make_csv(
                ["Title", "Description"],
                [["Backend Engineer", "Supported marketing, design, research, and security projects."]],
            )),
            ("Education.csv", make_csv(
                ["Degree Name", "Field Of Study"], [["Data Science", "Machine Learning"]]
            )),
        ])
        suggestions = parse_linkedin_export("export.zip", content)["suggestions"]
        self.assertEqual(suggestions["target_roles"], ["Backend", "Engineering"])

    def test_does_not_suggest_locations_or_work_modes_from_export(self):
        content = make_zip([("Positions.csv", make_csv(
            ["Title", "Location", "Started On", "Finished On"],
            [["Engineer", "Remote - India", "unknown", "Present"]],
        ))])
        suggestions = parse_linkedin_export("export.zip", content)["suggestions"]
        self.assertEqual(suggestions["locations"], [])
        self.assertEqual(suggestions["work_modes"], [])
        self.assertFalse(suggestions["remote_only"])

    def test_rejects_malformed_zip_and_unsupported_csv(self):
        with self.assertRaises(LinkedInProfileParseError):
            parse_linkedin_export("export.zip", b"PK not a zip")
        with self.assertRaises(LinkedInProfileParseError):
            parse_linkedin_export("Messages.csv", make_csv(["From"], [["someone"]]))

    def test_rejects_zip_path_traversal(self):
        with self.assertRaisesRegex(LinkedInProfileParseError, "unsafe path"):
            parse_linkedin_export("export.zip", make_zip([("../Profile.csv", b"First Name\nAda\n")]))

    def test_rejects_oversized_uncompressed_zip(self):
        content = make_zip([("Profile.csv", b"x" * 101)], zipfile.ZIP_STORED)
        with patch("v2.linkedin_profile_parser.MAX_TOTAL_UNCOMPRESSED_BYTES", 100):
            with self.assertRaisesRegex(LinkedInProfileParseError, "size limit"):
                parse_linkedin_export("export.zip", content)

    def test_rejects_extreme_compression_ratio(self):
        # Use a payload comfortably above the ratio threshold while keeping the
        # test fixture small; low-level ZIP metadata is validated before read.
        content = make_zip([("Profile.csv", b"a" * (MAX_COMPRESSION_RATIO * 4096))])
        with self.assertRaisesRegex(LinkedInProfileParseError, "compression ratio"):
            parse_linkedin_export("export.zip", content)

    def test_rejects_malformed_utf8_csv_without_leaking_parser_details(self):
        with self.assertRaisesRegex(LinkedInProfileParseError, "malformed"):
            parse_linkedin_export("Profile.csv", b"First Name\n\xff")


if __name__ == "__main__":
    unittest.main()
