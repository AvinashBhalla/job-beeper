"""Read explicit-India candidates for an attributed, web-only Himalayas feed."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Callable

import requests
from bs4 import BeautifulSoup

from v2.job_requirements import description_to_markdown


ORIGIN = "https://himalayas.app"
API = f"{ORIGIN}/jobs/api"
JOB_PATH = re.compile(r"/companies/[a-zA-Z0-9_-]+/jobs/[a-zA-Z0-9_-]+")
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
FOREIGN_LOCATION = r"(?:u\.?s\.?a?\.?|united states|u\.?k\.?|united kingdom|canada|europe)"
FOREIGN_TITLE = re.compile(rf"\b{FOREIGN_LOCATION}\s*[-–]?\s*(?:only|based)\b", re.IGNORECASE)
LOCATION_CONFLICT = re.compile(
    rf"\b{FOREIGN_LOCATION}\s*[-–]?\s*only\b"
    rf"|\b(?:must (?:be based|live|reside)|only hiring) (?:in|within) (?:the )?{FOREIGN_LOCATION}(?!\w)"
    r"|\b(?:except|excluding) india\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class IndiaJob:
    guid: str
    application_url: str
    title: str
    company: str
    description: str
    expires_at: int
    updated_at: int | None


def _job_path(guid: object) -> str | None:
    if isinstance(guid, str) and guid.startswith(ORIGIN):
        path = guid.removeprefix(ORIGIN)
        if JOB_PATH.fullmatch(path):
            return path
    return None


def parse_job(item: object, *, now: float) -> IndiaJob | None:
    """Require structured India eligibility and veto explicit conflicting prose."""
    if not isinstance(item, dict):
        return None
    countries, offsets = item.get("locationRestrictions"), item.get("timezoneRestrictions")
    if not isinstance(countries, list) or "India" not in countries:
        return None
    if not isinstance(offsets, list) or (offsets and 5.5 not in offsets):
        return None

    expires_at = item.get("expiryDate")
    if type(expires_at) is not int or expires_at <= now:
        return None
    guid, apply_url = item.get("guid"), item.get("applicationLink")
    if not _job_path(guid) or not isinstance(apply_url, str):
        return None
    # Preserve the supplied attribution query and verify it is this listing's link.
    if apply_url.partition("?")[0] != guid or any(c.isspace() for c in apply_url):
        return None

    title, company, html = item.get("title"), item.get("companyName"), item.get("description")
    if not all(isinstance(value, str) and value.strip() for value in (title, company, html)):
        return None
    soup = BeautifulSoup(html, "html.parser")
    plain_text = " ".join(soup.get_text(" ", strip=True).split())
    if FOREIGN_TITLE.search(title) or LOCATION_CONFLICT.search(plain_text):
        return None
    description = description_to_markdown(soup)
    if not description:
        return None
    updated_at = item.get("pubDate")
    return IndiaJob(
        guid, apply_url, title.strip(), company.strip(), description, expires_at,
        updated_at if type(updated_at) is int and updated_at > 0 else None,
    )


def _get_json(
    session: requests.Session,
    url: str,
    *,
    params: dict | None = None,
    get: Callable[..., requests.Response] | None = None,
) -> dict:
    request_get = get or session.get
    with request_get(url, params=params, timeout=(4, 10), stream=True, allow_redirects=False) as response:
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("Unexpected Himalayas API status.")
        body = bytearray()
        for chunk in response.iter_content(chunk_size=65536):
            if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                raise ValueError("Himalayas response exceeds the size limit.")
            body.extend(chunk)
    payload = json.loads(body)
    if not isinstance(payload, dict):
        raise ValueError("Expected a Himalayas JSON object.")
    return payload


def search_india_page(
    session: requests.Session,
    page: int = 1,
    *,
    get: Callable[..., requests.Response] | None = None,
) -> list[IndiaJob]:
    """Fetch one page. A filtered page is never evidence of closure."""
    if type(page) is not int or page < 1:
        raise ValueError("Himalayas page must be a positive integer.")
    payload = _get_json(session, f"{API}/search", params={
        "country": "IN", "exclude_worldwide": "true", "sort": "recent", "page": page,
    }, get=get)
    items = payload.get("jobs")
    if not isinstance(items, list):
        raise ValueError("Himalayas search response is missing its jobs list.")
    now = time.time()
    return [job for item in items if (job := parse_job(item, now=now)) is not None]


def check_job(
    session: requests.Session,
    guid: str,
    *,
    get: Callable[..., requests.Response] | None = None,
) -> IndiaJob | None:
    """Return a verified open candidate, or None for closed or ineligible jobs.

    A missing listing (404), a rate limit, and other API failures propagate.
    """
    path = _job_path(guid)
    if path is None:
        raise ValueError("Invalid Himalayas listing URL.")
    try:
        payload = _get_json(session, f"{API}{path}", get=get)
    except requests.HTTPError as error:
        if error.response is not None and error.response.status_code == 410:
            return None
        raise
    item = payload.get("job")
    if not isinstance(item, dict) or item.get("guid") != guid:
        raise ValueError("Himalayas detail did not return the requested listing.")
    return parse_job(item, now=time.time())
