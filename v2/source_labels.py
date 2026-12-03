"""User-facing source labels for provider-backed job observations."""
from __future__ import annotations

import json


_LINKEDIN_PROVIDER_SOURCES = {
    "linkedin",
    "brightdata_linkedin",
    "hirebase_linkedin",
    "theirstack_linkedin",
    "theirstack_api_linkedin",
    "hirebase",
}

_JOB_BOARD_LABELS = {
    "hackernews": "Hacker News",
    "linkedin": "LinkedIn",
    "naukri": "Naukri",
    "indeed": "Indeed",
    "instahyre": "Instahyre",
    "hiringcafe": "HiringCafe",
    "interndoor": "InternDoor",
    "wellfound": "Wellfound",
    "arc": "Arc",
    "flexjobs": "FlexJobs",
    "weworkremotely": "We Work Remotely",
    "remoteok": "Remote OK",
    "jobicy": "Jobicy",
    "himalayas": "Himalayas",
    "cutshort": "Cutshort",
    "hirist": "Hirist",
    "foundit": "Foundit",
    "peerlist": "Peerlist",
    "welcometothejungle": "Welcome to the Jungle",
    "jobspresso": "Jobspresso",
    "remote.co": "Remote.co",
    "justremote": "JustRemote",
    "virtualvocations": "Virtual Vocations",
    "skipthedrive": "SkipTheDrive",
    "pangian": "Pangian",
    "workingnomads": "Working Nomads",
    "remotive": "Remotive",
    "powertofly": "PowerToFly",
    "dribbble": "Dribbble",
    "landingjobs": "Landing.jobs",
    "careervault": "CareerVault",
    "authenticjobs": "Authentic Jobs",
    "upwork": "Upwork",
}


def display_source_name(source: object, source_details: object = None) -> str:
    value = str(source or "unknown").strip()
    if isinstance(source_details, str):
        try:
            source_details = json.loads(source_details)
        except json.JSONDecodeError:
            source_details = None
    details = source_details if isinstance(source_details, dict) else {}
    board = str(details.get("job_board") or "").strip().casefold()
    if board in _JOB_BOARD_LABELS:
        return _JOB_BOARD_LABELS[board]
    if value.casefold() == "theirstack_api":
        return "LinkedIn"  # Legacy API rows predate per-job source attribution.
    if value.casefold() in _LINKEDIN_PROVIDER_SOURCES:
        return "LinkedIn"
    return {
        "remoteok": "Remote OK",
        "himalayas": "Himalayas",
        "weworkremotely": "We Work Remotely",
        "jobicy": "Jobicy",
    }.get(value.casefold(), value)
