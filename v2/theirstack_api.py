"""Low-volume, quota-capped client for TheirStack's Job Search API.

The API key is read only from THEIRSTACK_API_KEY. This module performs no
network work at import time; the radar collector reserves local credit budget
before calling :func:`search`.
"""
from __future__ import annotations

import datetime as dt
import json
import os
from typing import Any
from urllib.parse import urlsplit

import requests

API_BASE = "https://api.theirstack.com"
API_TIMEOUT_SECONDS = 25
MAX_RESULT_LIMIT = 8

# TheirStack's documented url_domain_or filter narrows returned jobs by the
# original listing URL or source URL. Keep the requested job-board coverage in
# one place so we can query through the licensed API without adding portal
# specific scraping adapters.
PORTAL_SOURCE_DOMAINS = (
    "linkedin.com",
    "naukri.com",
    "indeed.com",
    "instahyre.com",
    "hiringcafe.com",
    "interndoor.com",
    "wellfound.com",
    "arc.dev",
    "flexjobs.com",
    "weworkremotely.com",
    "remoteok.com",
    "jobicy.com",
    "himalayas.app",
    "cutshort.io",
    "hirist.com",
    "foundit.in",
    "foundit.com",
    "peerlist.io",
    "welcometothejungle.com",
    "jobspresso.co",
    "remote.co",
    "justremote.co",
    "virtualvocations.com",
    "skipthedrive.com",
    "pangian.com",
    "workingnomads.com",
    "remotive.com",
    "remotive.io",
    "powertofly.com",
    "dribbble.com",
    "landing.jobs",
    "careervault.io",
    "authenticjobs.com",
    "upwork.com",
)

_JOB_BOARD_BY_DOMAIN = {
    "linkedin.com": "linkedin",
    "naukri.com": "naukri",
    "indeed.com": "indeed",
    "instahyre.com": "instahyre",
    "hiringcafe.com": "hiringcafe",
    "interndoor.com": "interndoor",
    "wellfound.com": "wellfound",
    "arc.dev": "arc",
    "flexjobs.com": "flexjobs",
    "weworkremotely.com": "weworkremotely",
    "remoteok.com": "remoteok",
    "jobicy.com": "jobicy",
    "himalayas.app": "himalayas",
    "cutshort.io": "cutshort",
    "hirist.com": "hirist",
    "foundit.in": "foundit",
    "foundit.com": "foundit",
    "peerlist.io": "peerlist",
    "welcometothejungle.com": "welcometothejungle",
    "jobspresso.co": "jobspresso",
    "remote.co": "remote.co",
    "justremote.co": "justremote",
    "virtualvocations.com": "virtualvocations",
    "skipthedrive.com": "skipthedrive",
    "pangian.com": "pangian",
    "workingnomads.com": "workingnomads",
    "remotive.com": "remotive",
    "remotive.io": "remotive",
    "powertofly.com": "powertofly",
    "dribbble.com": "dribbble",
    "landing.jobs": "landingjobs",
    "careervault.io": "careervault",
    "authenticjobs.com": "authenticjobs",
    "upwork.com": "upwork",
}


def _job_board(item: dict[str, Any]) -> str | None:
    """Derive original board attribution from documented job/source URLs."""
    for value in (item.get("source_url"), item.get("url")):
        candidate = _public_https_url(value)
        if not candidate:
            continue
        try:
            host = (urlsplit(candidate).hostname or "").lower().rstrip(".")
        except ValueError:
            continue
        for domain, board in _JOB_BOARD_BY_DOMAIN.items():
            if host == domain or host.endswith("." + domain):
                return board
    return None


class TheirStackApiError(RuntimeError):
    """Sanitized API failure that never includes credentials or request data."""

    def __init__(self, message: str, *, response: requests.Response | None = None):
        super().__init__(message)
        self.response = response


def api_key_configured() -> bool:
    return bool(os.getenv("THEIRSTACK_API_KEY", "").strip())


def _api_key() -> str:
    value = os.getenv("THEIRSTACK_API_KEY", "").strip()
    if not value:
        raise TheirStackApiError("TheirStack API key is not configured on this server.")
    if len(value) > 4096 or any(ch.isspace() for ch in value):
        raise TheirStackApiError("TheirStack API key format is invalid.")
    return value


def search(payload: dict[str, Any], *, requester=None) -> tuple[list[dict[str, Any]], dict[str, int] | None]:
    """Run one already-budgeted search; the caller reserves quota first."""
    limit = payload.get("limit")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_RESULT_LIMIT:
        raise ValueError(f"TheirStack request limit must be between 1 and {MAX_RESULT_LIMIT}.")
    try:
        request_fn = requester or requests.request
        response = request_fn(
            "POST",
            f"{API_BASE}/v1/jobs/search",
            headers={
                "Authorization": f"Bearer {_api_key()}",
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "Break-up-Opportunity-Radar/1.0",
            },
            json=payload,
            timeout=API_TIMEOUT_SECONDS,
            allow_redirects=False,
        )
    except requests.Timeout as exc:
        raise TheirStackApiError("TheirStack API request timed out; credit use may be uncertain.") from exc
    except requests.RequestException as exc:
        raise TheirStackApiError(f"TheirStack API request failed ({type(exc).__name__}).") from exc

    if response.is_redirect or 300 <= response.status_code < 400:
        raise TheirStackApiError("TheirStack API returned a redirect; redirects are not followed.", response=response)
    if response.status_code == 401:
        raise TheirStackApiError("TheirStack rejected the configured API key (401).", response=response)
    if response.status_code == 402:
        raise TheirStackApiError("TheirStack reports that the workspace has insufficient credits (402).", response=response)
    if response.status_code == 403:
        raise TheirStackApiError("TheirStack denied this API request (403).", response=response)
    if response.status_code == 429:
        raise TheirStackApiError("TheirStack API rate limit reached; retry after its cooldown.", response=response)
    if not response.ok:
        raise TheirStackApiError(f"TheirStack API returned HTTP {response.status_code}.", response=response)

    try:
        body = response.json()
    except (ValueError, json.JSONDecodeError) as exc:
        raise TheirStackApiError("TheirStack API returned invalid JSON.", response=response) from exc
    if not isinstance(body, dict):
        raise TheirStackApiError("TheirStack API returned an unexpected response shape.", response=response)
    jobs = body.get("data")
    if not isinstance(jobs, list) or any(not isinstance(job, dict) for job in jobs):
        raise TheirStackApiError("TheirStack API response did not contain a valid data list.", response=response)
    if len(jobs) > limit:
        raise TheirStackApiError("TheirStack API returned more jobs than requested.", response=response)

    charged = response.headers.get("X-Credits-Charged")
    remaining = response.headers.get("X-Credits-Remaining")
    metering: dict[str, int] | None = None
    try:
        if charged is not None and remaining is not None:
            charged_n, remaining_n = int(charged), int(remaining)
            if 0 <= charged_n <= limit and remaining_n >= 0:
                metering = {"charged": charged_n, "remaining": remaining_n}
    except (TypeError, ValueError):
        pass
    return jobs, metering


def _public_https_url(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 2048:
        return None
    candidate = value.strip()
    try:
        parsed = urlsplit(candidate)
        host = (parsed.hostname or "").lower().rstrip(".")
        if (
            parsed.scheme.lower() != "https" or not host
            or parsed.port not in (None, 443)
            or parsed.username is not None or parsed.password is not None
            or host == "localhost" or host.endswith((".localhost", ".local"))
        ):
            return None
        return candidate
    except ValueError:
        return None


def _posted_at(value: Any) -> tuple[dt.datetime | None, str]:
    if not isinstance(value, str) or not value.strip():
        return None, "unknown"
    raw = value.strip()
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed_date = dt.date.fromisoformat(raw[:10])
        except ValueError:
            return None, "unknown"
        return dt.datetime.combine(parsed_date, dt.time.min, tzinfo=dt.timezone.utc), "date"
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    precision = "minute" if "T" in raw and len(raw) >= 16 else "date"
    return parsed, precision


def _text(value: Any, limit: int) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _location(item: dict[str, Any]) -> str:
    values: list[str] = []
    locations = item.get("locations")
    if isinstance(locations, list):
        for location in locations[:20]:
            if isinstance(location, str):
                label = location.strip()
            elif isinstance(location, dict):
                label = _text(location.get("display_name"), 300)
                if not label:
                    parts = [
                        _text(location.get(key), 100)
                        for key in ("name", "state", "admin1_name", "country_name")
                    ]
                    label = ", ".join(dict.fromkeys(part for part in parts if part))
            else:
                continue
            if label and label not in values:
                values.append(label)
    if values:
        return "; ".join(values)[:1500]
    return _text(item.get("long_location"), 1500) or _text(item.get("location"), 1500) or (
        "Remote" if item.get("remote") is True else ""
    )


def normalize_provider_job(item: dict[str, Any]) -> dict[str, Any] | None:
    """Map one documented API result into normalized-job source fields."""
    raw_id = item.get("id")
    if isinstance(raw_id, bool) or raw_id in (None, ""):
        return None
    try:
        provider_id = int(raw_id)
    except (TypeError, ValueError):
        return None
    if provider_id <= 0:
        return None
    source_job_id = str(provider_id)

    company_object = item.get("company_object")
    company_object = company_object if isinstance(company_object, dict) else {}
    title = _text(item.get("job_title") or item.get("normalized_title"), 300)
    company = _text(item.get("company"), 240) or _text(company_object.get("name"), 240)
    if not title or not company:
        return None
    posting_url = next((url for url in (
        _public_https_url(item.get("final_url")),
        _public_https_url(item.get("url")),
        _public_https_url(item.get("source_url")),
    ) if url), None)
    if not posting_url:
        return None

    description = _text(item.get("description"), 600_000)
    posted_at, posted_precision = _posted_at(item.get("date_posted"))
    technology_slugs = item.get("technology_slugs")
    keyword_slugs = item.get("keyword_slugs")
    employment_statuses = item.get("employment_statuses")
    return {
        "source_job_id": source_job_id,
        "company": company,
        "title": title,
        "location": _location(item),
        "url": posting_url,
        "posted_at": posted_at,
        "posted_precision": posted_precision,
        "description": description,
        "source_details": {
            "provider": "theirstack_api",
            "job_board": _job_board(item),
            "provider_job_id": source_job_id,
            "provider_discovered_at": _text(item.get("discovered_at"), 80) or None,
            "provider_source_url": _public_https_url(item.get("source_url")),
            "provider_final_url": _public_https_url(item.get("final_url")),
            "company_domain": _text(item.get("company_domain") or company_object.get("domain"), 253) or None,
            "seniority": _text(item.get("seniority"), 80) or None,
            "remote": item.get("remote") if isinstance(item.get("remote"), bool) else None,
            "hybrid": item.get("hybrid") if isinstance(item.get("hybrid"), bool) else None,
            "workplace_type": "remote" if item.get("remote") is True else "hybrid" if item.get("hybrid") is True else None,
            "telecommuting": item.get("remote") is True,
            "easy_apply": item.get("easy_apply") if isinstance(item.get("easy_apply"), bool) else None,
            "employment_statuses": [
                _text(value, 40) for value in employment_statuses[:10]
                if isinstance(value, str) and value.strip()
            ] if isinstance(employment_statuses, list) else [],
            "technology_slugs": [
                _text(value, 80) for value in technology_slugs[:100]
                if isinstance(value, str) and value.strip()
            ] if isinstance(technology_slugs, list) else [],
            "keyword_slugs": [
                _text(value, 80) for value in keyword_slugs[:100]
                if isinstance(value, str) and value.strip()
            ] if isinstance(keyword_slugs, list) else [],
        },
    }
