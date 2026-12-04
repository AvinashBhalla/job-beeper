import unittest

from bs4 import BeautifulSoup

from v2.job_requirements import (
    canonical_location_display,
    classify_location,
    description_to_markdown,
    extract_title_work_location,
    location_matches_filter,
    location_option_label,
    normalize_location,
    resolve_work_location,
    valid_location_option,
)


class WorkLocationTests(unittest.TestCase):
    def test_offline_hierarchy_resolves_indian_city_only_locations(self):
        ahmedabad = classify_location("Ahmedabad")
        bengaluru = classify_location("Bangalore")
        self.assertEqual((ahmedabad["city"], ahmedabad["state"], ahmedabad["country"]),
                         ("Ahmedabad", "Gujarat", "India"))
        self.assertEqual((bengaluru["city"], bengaluru["state"], bengaluru["country"]),
                         ("Bengaluru", "Karnataka", "India"))
        self.assertEqual(canonical_location_display("Ahmedabad / Bengaluru"),
                         "Ahmedabad, Gujarat, India / Bengaluru, Karnataka, India")
        self.assertTrue(location_matches_filter("Ahmedabad", "India"))
        self.assertTrue(location_matches_filter("Bengaluru", "India"))
        self.assertFalse(location_matches_filter("Austin, TX", "India"))

    def test_hierarchy_filter_respects_city_and_state_context(self):
        self.assertEqual(classify_location("Austin, TX")["label"],
                         "Austin, Texas, United States")
        self.assertTrue(location_matches_filter("Austin, TX", "Texas, United States"))
        self.assertFalse(location_matches_filter("Boston, MA", "Austin, Texas, United States"))
        self.assertFalse(location_matches_filter("London, UK", "United States"))
        # Ambiguous city names do not acquire a fabricated state or country.
        london = classify_location("London")
        self.assertEqual(london["state"], "")
        self.assertEqual(london["country"], "")

    def test_short_subdivision_codes_are_resolved_with_full_country_context(self):
        # MH and BY collide with ISO country codes, but in an address they are
        # Maharashtra and Bavaria when followed by their respective countries.
        maharashtra = classify_location("Mumbai, MH, India")
        bavaria = classify_location("Waltenhofen, BY, Germany")
        self.assertEqual((maharashtra["state"], maharashtra["country"]),
                         ("Maharashtra", "India"))
        self.assertEqual((bavaria["state"], bavaria["country"]),
                         ("Bavaria", "Germany"))

    def test_normalize_location_splits_malformed_or_separator(self):
        self.assertEqual(
            normalize_location("Austin, TX orSan Francisco, CA"),
            "Austin, TX / San Francisco, CA",
        )

    def test_location_option_labels_are_consistent_and_reject_source_noise(self):
        self.assertEqual(location_option_label("austin, tx"), "Austin, TX")
        self.assertTrue(valid_location_option("Austin, TX"))
        self.assertFalse(valid_location_option("*** VIRGINIA ***, VA, US, *** do not"))
        self.assertFalse(valid_location_option("Hybrid"))
        self.assertFalse(valid_location_option("This Role Is Based IN San Francisco, CA"))
        self.assertFalse(valid_location_option("Unavailable, US"))
        self.assertFalse(valid_location_option("(india)"))
        self.assertFalse(valid_location_option("This Role Is Based IN San Francisco, CA"))
        self.assertFalse(valid_location_option("Client Site IN Abilene, TX"))
        self.assertFalse(valid_location_option("111 West Washington, 4"))
        self.assertFalse(valid_location_option("121 N Lasalle"))
        self.assertFalse(valid_location_option("This Is A Remote Role In Apac Region"))

    def test_location_labels_dedupe_accents_and_strip_jd_fragments(self):
        self.assertEqual(location_option_label("Tokyo, Japanlanguage Requirements:fluent Japanese Required"), "Tokyo, Japan")
        self.assertEqual(location_option_label("Zürich, Switzerland"), "Zurich, Switzerland")
        self.assertEqual(location_option_label("Tokyo Japan"), "Tokyo, Japan")
        self.assertEqual(location_option_label("Mumbai (work From Office)"), "Mumbai")
        self.assertEqual(location_option_label("Bengaluru (hybrid Mode)exp: 3-15yrs"), "Bengaluru")
        self.assertTrue(valid_location_option(location_option_label("Mumbai (work From Office)")))
        self.assertEqual(location_option_label("–, India"), "India")
        self.assertEqual(normalize_location("Bangalore And Mumbai"), "Bengaluru / Mumbai")

    def test_live_dropdown_fragments_reduce_to_geography(self):
        cases = {
            "Bangalore Company: Bridgestone": "Bengaluru",
            "Aamd - Bommasandra, Bengaluru, Karnataka, India": "Bommasandra, Bengaluru, Karnataka, India",
            "Austin - TX (austin Only)": "Austin, TX",
            "Bengaluru (bangalore)": "Bengaluru",
            "Braga, , Portugal": "Braga, Portugal",
            "Brecksville, OH, US, 44141-3247 +1 More": "Brecksville, OH, US",
            "IN": "India",
            "IN Bengaluru": "Bengaluru, India",
            "London /": "London",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertFalse(valid_location_option(raw))
                self.assertEqual(location_option_label(raw), expected)
                self.assertEqual(normalize_location(raw), expected)
                self.assertTrue(valid_location_option(expected))
        self.assertFalse(valid_location_option("Graviton Research Capital (singapore) Pte. Ltd"))
        self.assertEqual(normalize_location("Graviton Research Capital (singapore) Pte. Ltd"), "")

    def test_geographic_variants_dedupe_without_losing_distinct_places(self):
        self.assertEqual(
            normalize_location("Bangalore / Bengaluru (bangalore) / Bengaluru, Karnataka, India"),
            "Bengaluru / Bengaluru, Karnataka, India",
        )
        self.assertEqual(normalize_location("Austin - TX / Austin, tx / London /"), "Austin, TX / London")
        self.assertEqual(location_option_label("Bangalore Urban, Karnataka, India"),
                         "Bangalore Urban, Karnataka, India")
        self.assertEqual(location_option_label("Braga, Portugal"), "Braga, Portugal")

    def test_jd_location_cleanup_overrides_noisy_card(self):
        self.assertEqual(
            resolve_work_location("Location: Bengaluru (bangalore)", "IN"),
            ("Bengaluru", None),
        )
        self.assertEqual(
            resolve_work_location("Work Location: Braga, , Portugal", "Remote - India"),
            ("Braga, Portugal", "remote"),
        )

    def test_explicit_title_location_fills_missing_card_location(self):
        title = "Senior Customer Engineer, Strategic Pursuits, ANZ (Based in Melbourne)"
        self.assertEqual(extract_title_work_location(title), "Melbourne, Victoria, Australia")
        self.assertEqual(
            resolve_work_location("", "", title),
            ("Melbourne, Victoria, Australia", None),
        )
        self.assertEqual(
            resolve_work_location("", "Remote", "Engineer (Based in Melbourne)"),
            ("Melbourne", "remote"),
        )
        self.assertEqual(
            resolve_work_location("Location: Toronto, Canada", "", title),
            ("Toronto, Canada", None),
        )
        self.assertIsNone(extract_title_work_location("Senior Engineer - Melbourne"))

    def test_normalize_location_drops_bad_parts_without_losing_cities_or_countries(self):
        self.assertEqual(
            normalize_location(
                "Austin, TX / Client Site in Abilene, TX / austin, tx / "
                "Tokyo Japan / Tokyo, Japan / India"
            ),
            "Austin, TX / Tokyo, Japan / India",
        )
        self.assertFalse(valid_location_option("Available Locations: Austin, TX"))
        self.assertFalse(valid_location_option("Location: Pune"))
        self.assertTrue(valid_location_option("Tokyo, Japan"))
        self.assertTrue(valid_location_option("India"))

    def test_jd_location_list_discards_noise_and_deduplicates(self):
        description = (
            "Available Locations:\n"
            "- Austin, TX\n"
            "- Client Site in Abilene, TX\n"
            "- austin, tx\n"
            "- Tokyo Japan\n"
            "- Tokyo, Japan\n"
            "- India\n"
            "Responsibilities: Build services"
        )
        self.assertEqual(
            resolve_work_location(description, "Remote - Canada"),
            ("Austin, TX / Tokyo, Japan / India", "remote"),
        )
        self.assertEqual(
            resolve_work_location("Location: Client Site in Abilene, TX", "Paris, France"),
            ("Paris, France", None),
        )

    def test_card_location_extracts_mode_and_real_geography(self):
        cases = (
            ("USA Remote", ("USA", "remote")),
            ("US - Remote", ("US", "remote")),
            ("Hybrid - New York, NY", ("New York, NY", "hybrid")),
            ("Bangalore,Work From Home", ("Bengaluru", "remote")),
            ("This Position Will Be On-site IN Lawrence", ("Lawrence", "on_site")),
            ("This Role Is Based IN San Francisco, CA", ("San Francisco, CA", None)),
            ("Mumbai (work From Office)", ("Mumbai", "on_site")),
            ("100% Remote", ("", "remote")),
        )
        for card, expected in cases:
            with self.subTest(card=card):
                self.assertEqual(resolve_work_location("", card), expected)

    def test_greenhouse_hybrid_card_with_description_locations(self):
        description = description_to_markdown(BeautifulSoup(
            "<p><strong>Available Locations:</strong></p>"
            "<ul><li>Austin</li><li>London</li></ul>"
            "<p>Responsibilities</p><ul><li>Build Python services</li></ul>",
            "html.parser",
        ))
        self.assertEqual(resolve_work_location(description, "Hybrid"), ("Austin / London", "hybrid"))

    def test_inline_location_overrides_other_card_geography(self):
        for description in (
            "Work Location: Pune INTERVIEW VENUE: Bengaluru",
            "**Job Location:** Pune\n**Responsibilities:** Build services",
            "Location: Pune. Build Python services.",
        ):
            with self.subTest(description=description):
                self.assertEqual(resolve_work_location(description, "Mumbai, India"), ("Pune", None))

    def test_inline_location_cleanup_keeps_work_mode_out_of_geography(self):
        self.assertEqual(
            resolve_work_location("Location: Austin (hybrid)\nResponsibilities: Build APIs", "Austin"),
            ("Austin", "hybrid"),
        )
        self.assertEqual(
            resolve_work_location("Location: Based IN Bengaluru", "Bengaluru"),
            ("Bengaluru", None),
        )

    def test_fallback_ignores_interview_locations_and_mode_only_jd_fields(self):
        description = "Work Location: Hybrid\nInterview Venue: London"
        for card, expected in (
            ("Mumbai, India", ("Mumbai, India", None)),
            (" Hybrid ", ("", "hybrid")),
            ("On-site", ("", "on_site")),
            ("Remote", ("", "remote")),
            ("Remote, India", ("India", "remote")),
            ("", ("", None)),
        ):
            with self.subTest(card=card):
                self.assertEqual(resolve_work_location(description, card), expected)

    def test_remote_country_card_keeps_country_and_work_mode(self):
        self.assertEqual(resolve_work_location("", "Remote - India"), ("India", "remote"))
