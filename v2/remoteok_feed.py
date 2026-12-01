"""Bounded reader for Remote OK's public JSON jobs API."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import urlsplit

import requests


API_URL = "https://remoteok.com/api"
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_JOBS = 500


@dataclass(frozen=True)
class Job:
    job_id: str
    title: str
    company: str
    location: str
    url: str
    description: str
    posted_at: datetime | None
    posted_precision: str
    source_details: dict[str, Any]


def _read_json(
    session: requests.Session,
    *,
    get: Callable[..., requests.Response] | None = None,
) -> list[Any]:
    request_get = get or session.get
    with request_get(
        API_URL,
        headers={
            "Accept": "application/json",
            "User-Agent": "JobBeeper public jobs feed/1.0",
        },
        timeout=(5, 20),
        stream=True,
    ) as response:
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("Unexpected Remote OK API response status.")
        body = bytearray()
        for chunk in response.iter_content(chunk_size=65536):
            if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                raise ValueError("Remote OK API response exceeds the size limit.")
            body.extend(chunk)
    payload = json.loads(body)
    if not isinstance(payload, list):
        raise ValueError("Remote OK API response is missing its jobs list.")
    return payload


def _posted(item: dict[str, Any]) -> tuple[datetime | None, str]:
    epoch = item.get("epoch")
    if type(epoch) in {int, float} and 0 < epoch < 10_000_000_000:
        try:
            return datetime.fromtimestamp(epoch, tz=timezone.utc), "minute"
        except (ValueError, OverflowError, OSError):
            pass
    value = item.get("date")
    if not isinstance(value, str) or not value.strip():
        return None, "unknown"
    raw = value.strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, OverflowError):
        return None, "unknown"
    if parsed.tzinfo is None:
        return None, "unknown"
    return parsed.astimezone(timezone.utc), "minute"


def _job_url(value: object) -> str:
    if not isinstance(value, str) or len(value) > 2000:
        return ""
    candidate = value.strip()
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme != "https" or host not in {"remoteok.com", "www.remoteok.com"}:
        return ""
    if not re.fullmatch(r"/remote-jobs/[A-Za-z0-9-]{1,300}", parsed.path):
        return ""
    return candidate


def fetch_jobs(
    session: requests.Session,
    *,
    get: Callable[..., requests.Response] | None = None,
) -> list[Job]:
    """Return validated postings while retaining Remote OK attribution URLs."""
    rows = _read_json(session, get=get)
    jobs: list[Job] = []
    seen: set[str] = set()
    for item in rows:
        if not isinstance(item, dict):
            continue
        job_id = str(item.get("id") or "").strip()
        title = str(item.get("position") or "").strip()[:300]
        company = str(item.get("company") or "").strip()[:200]
        url = _job_url(item.get("url"))
        description = item.get("description")
        description = description if isinstance(description, str) else ""
        if not job_id or job_id in seen or not title or not company or not url:
            continue
        seen.add(job_id)
        tags = item.get("tags")
        key_skills = []
        if isinstance(tags, list):
            for tag in tags[:50]:
                if isinstance(tag, str) and tag.strip() and tag.strip() not in key_skills:
                    key_skills.append(tag.strip()[:100])
        posted_at, precision = _posted(item)
        details: dict[str, Any] = {
            "provider": "remoteok",
            "listing_url": url,
            "workplace_type": "remote",
            "key_skills": key_skills,
            "source_region": str(item.get("location") or "")[:300],
            "attribution_required": True,
        }
        apply_url = item.get("apply_url")
        if isinstance(apply_url, str) and apply_url.startswith("https://"):
            details["apply_url"] = apply_url[:2000]
        for field in ("salary_min", "salary_max"):
            value = item.get(field)
            if type(value) in {int, float} and value >= 0:
                details[field] = value
        jobs.append(Job(
            job_id=job_id,
            title=title,
            company=company,
            location=str(item.get("location") or "Remote; eligibility not specified").strip()[:300],
            url=url,
            description=description[:100_000],
            posted_at=posted_at,
            posted_precision=precision,
            source_details=details,
        ))
        if len(jobs) >= MAX_JOBS:
            break
    return jobs
