"""User-facing source labels for provider-backed job observations."""
from __future__ import annotations


_LINKEDIN_PROVIDER_SOURCES = {
    "linkedin",
    "brightdata_linkedin",
    "hirebase_linkedin",
    "theirstack_linkedin",
    "theirstack_api_linkedin",
    "hirebase",
}


def display_source_name(source: object) -> str:
    value = str(source or "unknown").strip()
    if value.casefold() in _LINKEDIN_PROVIDER_SOURCES:
        return "LinkedIn"
    return {
        "remoteok": "Remote OK",
        "himalayas": "Himalayas",
        "weworkremotely": "We Work Remotely",
        "jobicy": "Jobicy",
    }.get(value.casefold(), value)
