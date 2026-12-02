"""Country-aware phone metadata and validation tests using synthetic numbers."""
from __future__ import annotations

import unittest

from v2.phone_numbers import phone_country_options, validate_phone_number


class PhoneNumberTests(unittest.TestCase):
    def test_country_options_include_calling_codes_and_mobile_lengths(self):
        countries = phone_country_options()["countries"]
        india = next(item for item in countries if item["region"] == "IN")
        usa = next(item for item in countries if item["region"] == "US")
        self.assertEqual(india["name"], "India")
        self.assertEqual(india["calling_code"], "+91")
        self.assertEqual(india["possible_lengths"], [10])
        self.assertEqual(usa["calling_code"], "+1")
        self.assertIn(10, usa["possible_lengths"])
        self.assertEqual(set(india), {"region", "name", "calling_code", "possible_lengths"})

    def test_valid_number_is_normalized_to_e164_without_echoing_input(self):
        result = validate_phone_number("US", "202-555-0100")
        self.assertEqual(result, {"valid": True, "e164": "+12025550100", "message": ""})

    def test_invalid_length_region_and_selected_country_are_reported_safely(self):
        short = validate_phone_number("IN", "123")
        self.assertFalse(short["valid"])
        self.assertIsNone(short["e164"])
        self.assertNotIn("123", short["message"])
        self.assertFalse(validate_phone_number("not-a-region", "1234567890")["valid"])
        mismatch = validate_phone_number("IN", "+12025550100")
        self.assertFalse(mismatch["valid"])

    def test_blank_phone_is_valid_because_phone_is_optional(self):
        self.assertEqual(validate_phone_number("", ""), {"valid": True, "e164": None, "message": ""})


if __name__ == "__main__":
    unittest.main()
