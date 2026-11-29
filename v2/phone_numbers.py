"""Country-aware phone metadata and validation for candidate onboarding."""
from __future__ import annotations

import re
from typing import Any

import phonenumbers
from phonenumbers import PhoneNumberFormat, PhoneNumberType, geocoder


_SUPPORTED_REGIONS = frozenset(phonenumbers.SUPPORTED_REGIONS)
_ALLOWED_PHONE_CHARACTERS = re.compile(r"^[+0-9().\s/-]+$")


def phone_country_options() -> dict[str, list[dict[str, Any]]]:
    """Return UI-ready country calling codes and national number lengths."""
    countries: list[dict[str, Any]] = []
    for region in _SUPPORTED_REGIONS:
        calling_code = phonenumbers.country_code_for_region(region)
        if not calling_code:
            continue
        metadata = phonenumbers.PhoneMetadata.metadata_for_region(region)
        if metadata is None:
            continue
        mobile_lengths = metadata.mobile.possible_length if metadata.mobile else ()
        lengths = sorted({length for length in mobile_lengths if 1 <= length <= 15})
        if not lengths:
            lengths = sorted({length for length in metadata.general_desc.possible_length if 1 <= length <= 15})
        example = (
            phonenumbers.example_number_for_type(region, PhoneNumberType.MOBILE)
            or phonenumbers.example_number_for_type(region, PhoneNumberType.FIXED_LINE)
        )
        name = geocoder.country_name_for_number(example, "en") if example else ""
        countries.append({
            "region": region,
            "name": name or region,
            "calling_code": f"+{calling_code}",
            "possible_lengths": lengths,
        })
    countries.sort(key=lambda country: (country["name"].casefold(), country["region"]))
    return {"countries": countries}


def validate_phone_number(region: object, number: object) -> dict[str, Any]:
    """Validate a national or international phone number without echoing it."""
    if not isinstance(number, str):
        return {"valid": False, "e164": None, "message": "Enter a valid phone number."}
    raw = " ".join(number.split())
    if not raw:
        return {"valid": True, "e164": None, "message": ""}
    if len(raw) > 40 or not _ALLOWED_PHONE_CHARACTERS.fullmatch(raw):
        return {"valid": False, "e164": None, "message": "Enter a valid phone number."}

    normalized_region = str(region or "").strip().upper()
    if normalized_region and normalized_region not in _SUPPORTED_REGIONS:
        return {"valid": False, "e164": None, "message": "Choose a valid country code."}
    if not raw.startswith("+") and not normalized_region:
        return {"valid": False, "e164": None, "message": "Choose a country code for this number."}
    try:
        parsed = phonenumbers.parse(raw, normalized_region or None)
    except phonenumbers.NumberParseException:
        return {"valid": False, "e164": None, "message": "Enter a valid phone number for this country."}

    if not phonenumbers.is_possible_number(parsed):
        return {"valid": False, "e164": None, "message": "Enter the correct number of digits for this country."}
    if not phonenumbers.is_valid_number(parsed):
        return {"valid": False, "e164": None, "message": "Enter a valid phone number for this country."}
    if normalized_region and raw.startswith("+"):
        detected_region = phonenumbers.region_code_for_number(parsed)
        if detected_region and detected_region != normalized_region:
            return {"valid": False, "e164": None, "message": "The number does not match the selected country code."}

    return {
        "valid": True,
        "e164": phonenumbers.format_number(parsed, PhoneNumberFormat.E164),
        "message": "",
    }


def normalize_parsed_phone(value: object) -> str:
    """Normalize international phones; preserve national formats for user review."""
    if not isinstance(value, str):
        return ""
    raw = " ".join(value.split())
    if not raw or len(raw) > 40 or not raw.startswith("+"):
        return raw[:40]
    result = validate_phone_number("", raw)
    return result["e164"] if result["valid"] and result["e164"] else raw[:40]
