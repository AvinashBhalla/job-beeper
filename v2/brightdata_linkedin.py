"""Budget-aware client and normalizer for Bright Data's LinkedIn Jobs scraper.

Credentials are read only from BRIGHTDATA_API_KEY. This module performs no
network requests at import time; the radar collector reserves its local record
budget before starting a snapshot.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup

API_BASE = "https://api.brightdata.com"
LINKEDIN_JOBS_DATASET_ID = "gd_lpfll7v5hcqtkxl6l"
API_TIMEOUT_SECONDS = 40
MAX_SNAPSHOT_ID_LENGTH = 120


class BrightDataApiError(RuntimeError):
    """Sanitized provider error that never includes credentials or payloads."""

    def __init__(self, message: str, *, response: requests.Response | None = None):
        super().__init__(message)
        self.response = response


def api_key_configured() -> bool:
    return bool(os.getenv("BRIGHTDATA_API_KEY", "").strip())


def _api_key() -> str:
    value = os.getenv("BRIGHTDATA_API_KEY", "").strip()
    if not value:
        raise BrightDataApiError("Bright Data API key is not configured on this server.")
    if len(value) > 4096 or any(ch.isspace() for ch in value):
        raise BrightDataApiError("Bright Data API key format is invalid.")
    return value


def _request(
    method: str,
    endpoint: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: Any = None,
    requester=None,
) -> requests.Response:
    request_fn = requester or requests.request
    try:
        response = request_fn(
            method,
            f"{API_BASE}{endpoint}",
            headers={
                "Authorization": f"Bearer {_api_key()}",
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "Break-up-Opportunity-Radar/1.0",
            },
            params=params,
            json=json_body,
            timeout=API_TIMEOUT_SECONDS,
            allow_redirects=False,
        )
    except requests.Timeout as exc:
        raise BrightDataApiError("Bright Data API request timed out; record usage may be uncertain.") from exc
    except requests.RequestException as exc:
        raise BrightDataApiError(f"Bright Data API request failed ({type(exc).__name__}).") from exc

    if response.is_redirect or 300 <= response.status_code < 400:
        raise BrightDataApiError("Bright Data API returned a redirect; redirects are not followed.", response=response)
    if response.status_code == 401:
        raise BrightDataApiError("Bright Data rejected the configured API key (401).", response=response)
    if response.status_code == 402:
        raise BrightDataApiError("Bright Data reports that the account has insufficient credits (402).", response=response)
    if response.status_code == 403:
        raise BrightDataApiError("Bright Data denied this API request (403).", response=response)
    if response.status_code == 429:
        raise BrightDataApiError("Bright Data API rate limit reached; retry after its cooldown.", response=response)
    if not response.ok:
        raise BrightDataApiError(f"Bright Data API returned HTTP {response.status_code}.", response=response)
    return response


def _response_json(response: requests.Response, *, description: str) -> Any:
    try:
        return response.json()
    except (ValueError, json.JSONDecodeError) as exc:
        raise BrightDataApiError(f"Bright Data returned invalid JSON for {description}.", response=response) from exc


def trigger_keyword_discovery(
    inputs: list[dict[str, str]],
    *,
    max_records: int,
    requester=None,
) -> str:
    if not inputs or not 1 <= len(inputs) <= 20:
        raise ValueError("Bright Data discovery requires between 1 and 20 query inputs.")
    if isinstance(max_records, bool) or not isinstance(max_records, int) or not 1 <= max_records <= 20:
        raise ValueError("Bright Data max_records must be between 1 and 20.")
    clean_inputs: list[dict[str, Any]] = []
    for item in inputs:
        location = str(item.get("location") or "").strip()[:160]
        keyword = re.sub(r"\s+", " ", str(item.get("keyword") or "")).strip()[:120]
        country = str(item.get("country") or "").strip().upper()
        if not location or not keyword:
            raise ValueError("Bright Data query inputs require both location and keyword.")
        clean: dict[str, Any] = {
            "location": location,
            "keyword": keyword,
            "time_range": "Past 24 hours",
            "job_type": "",
            "experience_level": "",
            "remote": "",
            "company": "",
            "selective_search": False,
            "jobs_to_not_include": [],
            "location_radius": "",
        }
        if re.fullmatch(r"[A-Z]{2}", country):
            clean["country"] = country
        clean_inputs.append(clean)

    response = _request(
        "POST",
        "/datasets/v3/trigger",
        params={
            "dataset_id": LINKEDIN_JOBS_DATASET_ID,
            "include_errors": "true",
            "type": "discover_new",
            "discover_by": "keyword",
            # The number of inputs is already capped by the local reservation;
            # one result per input keeps provider billing within that budget.
            "limit_per_input": "1",
        },
        # Bright Data's LinkedIn keyword-discovery scraper expects a bare list
        # of discovery inputs (unlike the generic wrapped dataset examples).
        json_body=clean_inputs,
        requester=requester,
    )
    body = _response_json(response, description="discovery trigger")
    snapshot_id = body.get("snapshot_id") if isinstance(body, dict) else None
    if not isinstance(snapshot_id, str) or not 1 <= len(snapshot_id) <= MAX_SNAPSHOT_ID_LENGTH:
        raise BrightDataApiError("Bright Data trigger response did not contain a valid snapshot ID.", response=response)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", snapshot_id):
        raise BrightDataApiError("Bright Data returned an invalid snapshot ID.", response=response)
    return snapshot_id


def snapshot_progress(snapshot_id: str, *, requester=None) -> dict[str, Any]:
    snapshot_id = _validate_snapshot_id(snapshot_id)
    response = _request(
        "GET", f"/datasets/v3/progress/{snapshot_id}", requester=requester,
    )
    body = _response_json(response, description="snapshot progress")
    if not isinstance(body, dict):
        raise BrightDataApiError("Bright Data progress response had an unexpected shape.", response=response)
    status = str(body.get("status") or "").lower()
    if status not in {"starting", "running", "ready", "failed", "canceled"}:
        raise BrightDataApiError("Bright Data progress response contained an unknown status.", response=response)
    return {"status": status, "error_message": _bounded_text(body.get("error_message"), 240)}


def download_snapshot(snapshot_id: str, *, max_records: int, requester=None) -> list[dict[str, Any]]:
    snapshot_id = _validate_snapshot_id(snapshot_id)
    response = _request(
        "GET",
        f"/datasets/v3/snapshot/{snapshot_id}",
        params={"format": "json"},
        requester=requester,
    )
    body = _response_json(response, description="snapshot download")
    if isinstance(body, dict):
        body = body.get("data", body.get("results", body.get("records")))
    if not isinstance(body, list) or any(not isinstance(item, dict) for item in body):
        raise BrightDataApiError("Bright Data snapshot did not contain a valid JSON record list.", response=response)
    if len(body) > max_records:
        raise BrightDataApiError("Bright Data snapshot exceeded the locally requested record limit.", response=response)
    return body


def _validate_snapshot_id(value: str) -> str:
    candidate = str(value or "").strip()
    if not 1 <= len(candidate) <= MAX_SNAPSHOT_ID_LENGTH or not re.fullmatch(r"[A-Za-z0-9_-]+", candidate):
        raise ValueError("Invalid Bright Data snapshot ID.")
    return candidate


def _bounded_text(value: Any, limit: int = 6000) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", value).strip()[:limit]


def _posted_at(value: Any) -> tuple[dt.datetime | None, str]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            timestamp = float(value)
            if timestamp > 10_000_000_000:
                timestamp /= 1000
            return dt.datetime.fromtimestamp(timestamp, tz=dt.timezone.utc), "minute"
        except (OverflowError, OSError, ValueError):
            return None, "unknown"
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
    return parsed, ("minute" if "T" in raw and len(raw) >= 16 else "date")


def _linkedin_job_url(value: Any, posting_id: str) -> str | None:
    candidate = str(value or "").strip()
    if candidate:
        try:
            parsed = urlsplit(candidate)
            host = (parsed.hostname or "").lower().rstrip(".")
            if (
                parsed.scheme.lower() == "https"
                and (host == "linkedin.com" or host.endswith(".linkedin.com"))
                and parsed.port in (None, 443)
                and parsed.username is None and parsed.password is None
                and re.search(r"/jobs/view/[^/]*\d{6,}", parsed.path)
            ):
                return urlunsplit(("https", host, parsed.path, parsed.query, ""))
        except ValueError:
            pass
    if re.fullmatch(r"\d{6,}", posting_id):
        return f"https://www.linkedin.com/jobs/view/{posting_id}/"
    return None


def normalize_provider_job(item: dict[str, Any]) -> dict[str, Any] | None:
    """Map Bright Data job-listing records into the app's source contract."""
    if item.get("error") or item.get("errors") or str(item.get("status") or "").lower() == "error":
        return None
    posting_id = str(
        item.get("job_posting_id") or item.get("job_id") or item.get("id") or ""
    ).strip()
    if not re.fullmatch(r"\d{6,}", posting_id):
        url_match = re.search(r"/jobs/view/[^/]*?(\d{6,})(?:[/?#]|$)", str(item.get("url") or ""))
        posting_id = url_match.group(1) if url_match else ""
    url = _linkedin_job_url(item.get("url") or item.get("job_url"), posting_id)
    title = _bounded_text(item.get("job_title") or item.get("title"), 300)
    company = _bounded_text(item.get("company_name") or item.get("company"), 200)
    location = _bounded_text(item.get("job_location") or item.get("location"), 240)
    if not posting_id or not url or not title or not company:
        return None
    description_raw = (
        item.get("job_description_formatted")
        or item.get("job_description")
        or item.get("description")
        or item.get("job_summary")
        or item.get("summary")
    )
    description = ""
    if isinstance(description_raw, str):
        # The LinkedIn Jobs dataset returns its richest JD in
        # job_description_formatted, which may contain HTML markup. Store
        # readable plain text so expanded views never expose raw tags.
        parsed_description = BeautifulSoup(html.unescape(description_raw), "html.parser")
        lines = [
            re.sub(r"\s+", " ", line).strip()
            for line in parsed_description.get_text("\n", strip=True).splitlines()
        ]
        description = "\n".join(line for line in lines if line)[:6000]
    posted_at, precision = None, "unknown"
    for posted_value in (
        item.get("job_posted_date"), item.get("date_posted_parsed"),
        item.get("date_posted"), item.get("timestamp"),
    ):
        posted_at, precision = _posted_at(posted_value)
        if posted_at is not None:
            break
    return {
        "source_job_id": posting_id,
        "company": company,
        "title": title,
        "location": location,
        "url": url,
        "posted_at": posted_at,
        "posted_precision": precision,
        "description": description,
        "source_details": {
            "brightdata_job_seniority_level": _bounded_text(
                item.get("job_seniority_level") or item.get("seniority_level"), 120,
            ),
            "brightdata_company_id": _bounded_text(item.get("company_id"), 80),
            "brightdata_job_posting_id": posting_id,
            "brightdata_apply_link": _bounded_text(item.get("apply_link"), 1000),
        },
    }
