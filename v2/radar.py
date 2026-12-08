from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from contextlib import contextmanager
import datetime as dt
from email.utils import parsedate_to_datetime
from functools import lru_cache
import hashlib
import hmac
import html as html_lib
import ipaddress
import json
import logging
import os
import re
import secrets
import sqlite3
from sys import getsizeof
import threading
import time
import uuid
import warnings
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit, urlunsplit
from concurrent.futures import ThreadPoolExecutor, as_completed
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup, MarkupResemblesLocatorWarning
from fastapi import BackgroundTasks, Depends, FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from posthog.integrations.asgi import PosthogASGIMiddleware
from pydantic import BaseModel, Field

from v2.job_requirements import (
    _place_index,
    canonical_location_display,
    classify_location,
    clean_skills,
    description_to_markdown,
    experience_mismatch,
    extract_explicit_work_location,
    extract_title_work_location,
    listed_skills,
    location_matches_filter,
    location_option_label,
    resolve_work_location,
    split_location_values,
    valid_location_option,
)
from v2.job_description_quality import assess_job_description
from v2 import (
    ats_directory, auth, board_discovery, board_scheduler, candidate_profile, career_evidence,
    clerk_auth, company_watch_manifest, global_ats_discovery, google_oauth,
    google_alerts_gmail, google_alerts_job_verifier, hirebase,
    theirstack_api, brightdata_linkedin, phone_numbers, profile_taxonomy,
    resume_parser, telegram_linking, user_preferences, user_notifications,
    user_applications,
)

from v2 import (
    hiring_posts, himalayas_feed, instahyre_details,
    public_job_boards, recruitee, remoteok_feed,
)
from v2.dedupe import auto_link_allowed, canonical_identity, canonical_match_score, canonicalize_url
from v2.gemini_extractor import cached_matcher_experience, shadow_extract_jobs, shadow_status
from v2.sqlite_store import DB_LOCK, connect as connect_sqlite, enable_wal
from v2.posthog_client import posthog_client, posthog_config, exception_capture_enabled
from v2.posthog_logs import configure_posthog_log_exporter, shutdown_posthog_log_exporter


def _capture_posthog_event(event: str, properties: dict[str, Any] | None = None) -> None:
    """Capture approved product events without affecting normal application work."""
    if posthog_client is None:
        return
    try:
        posthog_client.capture(event, properties=properties)
    except Exception:
        log.warning("PostHog event capture failed event=%s", event, exc_info=True)
from v2.skills_extractor import (
    MAX_JOB_DESCRIPTION_CHARS,
    description_to_text,
    merge_description_skills,
)

ROOT = Path(__file__).resolve().parent
DASHBOARD_PATH = ROOT.parent / "dashboard"
DB_PATH = Path(os.getenv("JOB_RADAR_DB", ROOT / "jobs.db"))
DEFAULT_CONFIG_PATH = ROOT / "config.json"
RUNTIME_CONFIG_PATH = DB_PATH.parent / "config.json"
CONFIG_TOKEN_PATH = DB_PATH.parent / "config_token"
warnings.filterwarnings("ignore", category=MarkupResemblesLocatorWarning)

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("job-radar")
_JOB_SEARCH_FTS_READY_DB_PATH: str | None = None
_JOB_EVALUATION_REASONS_FTS_READY_DB_PATH: str | None = None
_JOB_EVALUATION_SEARCH_ROWID_BASE = 1_000_000_000_000
# Short transactions let interactive authentication and feed requests share the
# single SQLite writer with background collectors on the small production VM.
DB_WRITE_BATCH_SIZE = 5


class _RedactAccessQueryFilter(logging.Filter):
    """Keep callback tokens and other query-string secrets out of access logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            request_target = args[2]
            if "?" in request_target:
                safe_args = list(args)
                safe_args[2] = f"{request_target.split('?', 1)[0]}?[redacted]"
                record.args = tuple(safe_args)
        return True


logging.getLogger("uvicorn.access").addFilter(_RedactAccessQueryFilter())

UTC = dt.timezone.utc
UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/154 Safari/537.36",
    "Accept-Language": "en-IN,en;q=0.9",
}

# Keep LinkedIn requests paced and honor HTTP 429 with an escalating global cooldown.
LINKEDIN_MIN_REQUEST_INTERVAL_SECONDS = 4.0
LINKEDIN_RATE_LIMIT_BASE_COOLDOWN_SECONDS = 300
LINKEDIN_RATE_LIMIT_MAX_COOLDOWN_SECONDS = 4 * 60 * 60
LINKEDIN_RATE_LIMIT_STREAK_RESET_SECONDS = 24 * 60 * 60
LINKEDIN_DETAIL_WORKERS = 1
LINKEDIN_DETAIL_JOBS_PER_SCAN = 1
LINKEDIN_DETAIL_REFRESH_HOURS = 24
LINKEDIN_FAST_TARGETS_PER_SCAN = 1
LINKEDIN_TARGET_SCAN_MIN_INTERVAL_SECONDS = 90
LINKEDIN_DEEP_SCAN_SECONDS = 1800
LINKEDIN_DEEP_PAGE_BATCH = 1
LINKEDIN_FAST_TPR = "r21600"
LINKEDIN_DEEP_TPR = "r21600"
LEVER_PAGE_SIZE = 100
LEVER_MAX_PAGES_PER_BOARD = 5
LEVER_MAX_BOARDS = 20
ASHBY_BOARD_NAME_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,79}")
WORKDAY_PAGE_SIZE = 20
WORKDAY_MAX_PAGES_PER_BOARD = 2  # Freshness page plus at most one inventory page.
WORKDAY_MAX_DETAILS_PER_BOARD = 20
WORKDAY_INVENTORY_PAGE_INTERVAL_SECONDS = 15 * 60
WORKDAY_FULL_INVENTORY_REFRESH_SECONDS = 7 * 24 * 60 * 60
WORKDAY_INVENTORY_MAX_OFFSET = 2000
WORKDAY_MAX_FACET_DEPTH = 4
WORKDAY_MAX_FACET_PARTITIONS = 500
WORKDAY_SUBDIVISION_FACETS = ("jobFamilyGroup", "timeType", "locations", "workerSubType")
WORKDAY_MAX_BOARDS = 20
WORKDAY_DETAIL_DELAY_SECONDS = 0.5
WORKDAY_DETAIL_REFRESH_HOURS = 24
WORKDAY_DEFAULT_429_COOLDOWN_SECONDS = 300
# Preserve long Workday Retry-After guidance for up to one day so a throttled
# public board is not retried hourly while its endpoint has asked us to wait.
WORKDAY_MAX_429_COOLDOWN_SECONDS = 86_400
SMARTRECRUITERS_PAGE_SIZE = 100
SMARTRECRUITERS_MAX_PAGES_PER_BOARD = 3
SMARTRECRUITERS_MAX_DETAILS_PER_BOARD = 20
SMARTRECRUITERS_DETAIL_REFRESH_HOURS = 168
SMARTRECRUITERS_MAX_BOARDS = 50
SMARTRECRUITERS_DETAIL_DELAY_SECONDS = 0.1
WORKABLE_MAX_JOBS_PER_BOARD = 500
WORKABLE_MAX_BOARDS = 50
KEKA_MAX_BOARDS = 50
KEKA_MAX_JOBS_PER_BOARD = 1000
DARWINBOX_MAX_BOARDS = 50
DARWINBOX_PAGE_SIZE = 50
DARWINBOX_MAX_PAGES_PER_BOARD = 5
DARWINBOX_PAGE_DELAY_SECONDS = 0.2
HIREBASE_PROVIDER_LIMIT = 4
HIREBASE_MAX_MONTHLY_JOBS = 500
HIREBASE_MAX_DAILY_JOBS = 20
HIREBASE_PROVIDER_DAILY_JOBS = 20
THEIRSTACK_API_MAX_MONTHLY_CREDITS = 200  # Keep 150 of the 350-credit workspace balance for other use.
THEIRSTACK_API_MAX_DAILY_CREDITS = 8
THEIRSTACK_API_MAX_REQUEST_CREDITS = 8
BRIGHTDATA_MAX_MONTHLY_RECORDS = 134000  # Hard ceiling sized for 31 days at the configured 2-minute cadence.
BRIGHTDATA_MAX_DAILY_RECORDS = 4320  # 720 two-minute cycles/day × six results per snapshot.
BRIGHTDATA_MAX_REQUEST_RECORDS = 6
BRIGHTDATA_MIN_TRIGGER_INTERVAL_SECONDS = 120
PUBLIC_ATS_RATE_LIMIT_SOURCES = frozenset({
    "workday", "smartrecruiters", "workable", "keka", "darwinbox",
    "hirebase", "theirstack_api", "brightdata_linkedin",
    "remoteok", "himalayas", "weworkremotely", "jobicy",
} | set(public_job_boards.LABELS))
INITIAL_SNAPSHOT_BASELINE_SOURCES = frozenset({
    "lever", "workday", "hirebase", "theirstack_api", "brightdata_linkedin",
    "teamtailor", "remoteok", "himalayas", "weworkremotely", "jobicy",
})


class SafePosthogExceptionMiddleware:
    def __init__(self, app, client):
        self.app = app
        self.client = client

    async def __call__(self, scope, receive, send):
        try:
            await self.app(scope, receive, send)
        except Exception as exc:
            if scope.get("type") in {"http", "websocket"} and exception_capture_enabled():
                try:
                    self.client.capture_exception(exc)
                except Exception:
                    log.warning("PostHog exception capture failed")
            raise


app = FastAPI(
    title="Job Radar V2",
    version="2.0.0",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
app.add_middleware(GZipMiddleware, minimum_size=500)


@app.exception_handler(sqlite3.OperationalError)
async def handle_sqlite_operational_error(request: Request, exc: sqlite3.OperationalError):
    message = str(exc).lower()
    if "locked" in message or "busy" in message:
        log.warning("SQLite write contention request_path=%s", request.url.path)
        return JSONResponse(
            {"detail": "Sign-in or save is temporarily busy. Please retry shortly."},
            status_code=503,
            headers={"Retry-After": "2"},
        )
    log.error("SQLite operational failure request_path=%s", request.url.path)
    return JSONResponse(
        {"detail": "A database operation failed."},
        status_code=500,
    )

if posthog_client is not None:
    app.add_middleware(SafePosthogExceptionMiddleware, client=posthog_client)
    app.add_middleware(
        PosthogASGIMiddleware, client=posthog_client,
        capture_exceptions=False, capture_tracing_headers=False,
    )


@app.get("/api/posthog/config")
def browser_posthog_config(response: Response):
    response.headers["Cache-Control"] = "no-store"
    config = (
        posthog_config()
        if os.getenv("POSTHOG_BROWSER_ENABLED", "").strip().lower() == "true"
        else None
    )
    if config is None:
        return {"enabled": False}
    return {"enabled": True, "token": config[0], "host": config[1]}

if posthog_client is not None:
    app.add_middleware(SafePosthogExceptionMiddleware, client=posthog_client)
    app.add_middleware(PosthogASGIMiddleware, client=posthog_client, capture_exceptions=False, capture_tracing_headers=False)


cors_origins = [
    origin.strip()
    for origin in os.getenv("JOB_RADAR_CORS_ORIGINS", "").split(",")
    if origin.strip() and origin.strip() != "*"
]

if cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "X-CSRF-Token", "X-Requested-With"],
    )

_API_SESSION_RATE_LIMIT = 300
_API_SESSION_RATE_WINDOW_SECONDS = 60
_API_SESSION_RATE_LOCK = threading.Lock()
_API_SESSION_RATE_WINDOWS: dict[str, deque[float]] = {}


@app.middleware("http")
async def prevent_api_response_caching(request: Request, call_next):
    rate_limited_response = None
    if request.url.path.startswith("/api/"):
        session_token = request.cookies.get(SESSION_COOKIE_NAME, "")
        if session_token:
            now_monotonic = time.monotonic()
            session_key = hashlib.sha256(session_token.encode("utf-8")).hexdigest()
            with _API_SESSION_RATE_LOCK:
                if len(_API_SESSION_RATE_WINDOWS) > 10_000:
                    oldest = sorted(
                        _API_SESSION_RATE_WINDOWS,
                        key=lambda key: _API_SESSION_RATE_WINDOWS[key][0]
                        if _API_SESSION_RATE_WINDOWS[key] else now_monotonic,
                    )[:2_000]
                    for key in oldest:
                        _API_SESSION_RATE_WINDOWS.pop(key, None)
                hits = _API_SESSION_RATE_WINDOWS.setdefault(session_key, deque())
                while hits and now_monotonic - hits[0] >= _API_SESSION_RATE_WINDOW_SECONDS:
                    hits.popleft()
                if len(hits) >= _API_SESSION_RATE_LIMIT:
                    rate_limited_response = JSONResponse(
                        {"detail": "API rate limit exceeded. Retry shortly."},
                        status_code=429,
                        headers={"Retry-After": "60"},
                    )
                else:
                    hits.append(now_monotonic)
    response = rate_limited_response or await call_next(request)
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
    elif request.url.path == "/" and response.status_code == 200:
        # The root page is only the static dashboard shell; personalized data
        # still comes from no-store APIs. Keep this shell briefly in the browser
        # cache and vary by cookie for session-dependent routing and UI state.
        response.headers["Cache-Control"] = "private, max-age=30"
        response.headers.setdefault("Vary", "Cookie")
    elif request.url.path in {"/dashboard", "/dashboard/", "/dashboard/index.html"}:
        response.headers["Cache-Control"] = "private, max-age=30"
    elif request.url.path.startswith("/dashboard/") and "v" in request.query_params:
        # Versioned dashboard assets get immutable caching; deployments change
        # the query version whenever the corresponding asset changes.
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("X-Permitted-Cross-Domain-Policies", "none")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    try:
        clerk_domain = clerk_auth.frontend_api() if clerk_auth.publishable_key() else ""
    except ValueError:
        clerk_domain = ""
    clerk_script_source = f" https://{clerk_domain}" if clerk_domain else ""
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; base-uri 'self'; object-src 'none'; frame-ancestors 'none'; "
        "form-action 'self'; script-src 'self' https://cdn.jsdelivr.net"
        f"{clerk_script_source}; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: https:; font-src 'self' data: https:; "
        "connect-src 'self' https: wss:; media-src 'self'",
    )
    if (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower() == "https"
    ):
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


db_lock = DB_LOCK
started = time.monotonic()
source_state: dict[str, dict[str, Any]] = {}
linkedin_last_deep_scan_at: str | None = None
linkedin_fast_target_cursor = 0
linkedin_http_lock = threading.Lock()
linkedin_last_http_request_monotonic = 0.0
linkedin_rate_limited_until_monotonic = 0.0
linkedin_last_rate_limit_monotonic = 0.0
linkedin_rate_limit_streak = 0
linkedin_rate_limit_generation = 0
theirstack_webhook_lock = threading.Lock()
stop_event = asyncio.Event()
config_lock = threading.RLock()
source_metrics_lock = threading.Lock()
active_source_metrics: dict[str, dict[str, Any]] = {}
SOURCE_METRIC_FIELDS = (
    "requests_attempted", "responses_received", "request_exceptions",
    "http_2xx", "http_3xx", "http_4xx", "http_5xx", "http_429",
    "retry_attempts", "request_duration_ms_total",
    "request_duration_ms_min", "request_duration_ms_max",
    "collector_duration_ms", "shadow_duration_ms", "upsert_duration_ms",
    "evaluation_duration_ms", "notification_duration_ms",
    "pages_attempted", "pages_succeeded", "pages_failed",
    "boards_attempted", "boards_succeeded", "boards_failed",
)
REQUEST_LATENCY_BUCKETS = (
    "lt_100ms", "100_500ms", "500_1000ms", "1_5s",
    "5_15s", "15_30s", "gte_30s",
)


def linkedin_target_scan_interval(configured_poll_seconds: int) -> int:
    """Spread the prior two-target budget across one-target scheduler runs."""
    configured_budget = max(180, int(configured_poll_seconds))
    return max(
        LINKEDIN_TARGET_SCAN_MIN_INTERVAL_SECONDS,
        (configured_budget + 1) // 2,
    )


def _default_config() -> dict[str, Any]:
    return json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))


def _merge_config(defaults: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    merged = json.loads(json.dumps(defaults))
    merged.update(current)
    current_version = int(current.get("config_version", 1) or 1)
    default_version = int(defaults.get("config_version", 1) or 1)
    merged["config_version"] = max(current_version, default_version)

    # Version 3 made Instahyre opt-in. Version 4 re-applied that safe
    # default for runtimes created before this policy was made explicit.
    if current_version < 4 <= default_version:
        merged.setdefault("source_enabled", {})["instahyre"] = False

    # Version 5 repairs persisted source-query configuration. Query families
    # are repository-owned, not exposed by the preferences UI, so stale
    # runtime query sets must not silently reduce fresh-job coverage.
    if current_version < 5 <= default_version:
        merged["linkedin_queries"] = json.loads(
            json.dumps(defaults.get("linkedin_queries", []))
        )
        merged["naukri_queries"] = json.loads(
            json.dumps(defaults.get("naukri_queries", []))
        )

    # Version 6 temporarily requires explicit captured experience for Telegram
    # alerts. LinkedIn public guest pages can omit poster-added requirements,
    # so unknown-experience jobs stay visible in the dashboard but do not alert.
    if current_version < 6 <= default_version:
        merged["require_explicit_experience_for_alerts"] = True

    # Version 7 adds Greenhouse as an opt-in structured ATS source. Existing
    # runtimes must not start querying/alerting from it without an explicit opt-in.
    if current_version < 7 <= default_version:
        merged.setdefault("source_enabled", {})["greenhouse"] = False

    if isinstance(defaults.get("poll_seconds"), dict):
        merged["poll_seconds"] = {
            **defaults.get("poll_seconds", {}),
            **current.get("poll_seconds", {}),
        }
    # Version 8 reduces LinkedIn request pressure. Older persisted configs may
    # retain the previous 60-second poll interval, so migrate it explicitly.
    if current_version < 8 <= default_version:
        merged.setdefault("poll_seconds", {})["linkedin"] = max(
            120, int(defaults.get("poll_seconds", {}).get("linkedin", 120) or 120)
        )

    # Version 9 makes the configured match threshold the only relevance
    # threshold for an otherwise-valid match. Unknown experience is neutral,
    # not a separate reason to withhold Telegram alerts.
    if current_version < 9 <= default_version:
        merged["require_explicit_experience_for_alerts"] = False

    # Version 10 applies the free-first LinkedIn low-pressure request budget:
    # 180-second poll cadence. Do not keep a prior 120-second setting.
    if current_version < 10 <= default_version:
        merged.setdefault("poll_seconds", {})["linkedin"] = max(
            180, int(defaults.get("poll_seconds", {}).get("linkedin", 180) or 180)
        )
    # Version 11 introduces Ashby; never enable a new source via migration.
    if current_version < 11 <= default_version:
        merged.setdefault("source_enabled", {})["ashby"] = False
    # Version 12 introduces Lever's public postings API as an opt-in source.
    # Existing runtimes must never start polling new employer boards implicitly.
    if current_version < 12 <= default_version:
        merged.setdefault("source_enabled", {})["lever"] = False
    # Version 13 adds Workday CXS as an opt-in public career-site source.
    if current_version < 13 <= default_version:
        merged.setdefault("source_enabled", {})["workday"] = False
    if current_version < 14 <= default_version:
        merged.setdefault("source_enabled", {})["smartrecruiters"] = False
        merged.setdefault("source_enabled", {})["workable"] = False
    if current_version < 15 <= default_version:
        merged.setdefault("source_enabled", {})["keka"] = False
        merged.setdefault("source_enabled", {})["darwinbox"] = False
    if current_version < 17 <= default_version:
        merged.setdefault("source_enabled", {})["hirebase"] = False
    # Version 18 adds TheirStack as an inbound webhook-only source. Never
    # enable inbound ingestion during a config migration.
    if current_version < 18 <= default_version:
        merged.setdefault("source_enabled", {})["theirstack"] = False
    # Version 20 adds Bright Data as an independently capped dev backup.
    # Honor the environment's repository default (enabled only in dev).
    if current_version < 20 <= default_version:
        merged.setdefault("source_enabled", {})["brightdata_linkedin"] = bool(
            defaults.get("source_enabled", {}).get("brightdata_linkedin", False)
        )
    # Version 19 adds budgeted TheirStack API polling. The environment's
    # explicit repository default decides whether it is enabled (dev only).
    if isinstance(defaults.get("source_enabled"), dict):
        merged["source_enabled"] = {
            **defaults.get("source_enabled", {}),
            **current.get("source_enabled", {}),
        }
        # Source-disable migrations must be applied after merging persisted
        # settings; otherwise the old runtime value can overwrite the safe
        # repository default during migration.
        if current_version < 4 <= default_version:
            merged["source_enabled"]["instahyre"] = False
        if current_version < 7 <= default_version:
            merged["source_enabled"]["greenhouse"] = False
        if current_version < 11 <= default_version:
            merged["source_enabled"]["ashby"] = False
        if current_version < 12 <= default_version:
            merged["source_enabled"]["lever"] = False
        if current_version < 13 <= default_version:
            merged["source_enabled"]["workday"] = False
        if current_version < 14 <= default_version:
            merged["source_enabled"]["smartrecruiters"] = False
            merged["source_enabled"]["workable"] = False
        if current_version < 15 <= default_version:
            merged["source_enabled"]["keka"] = False
            merged["source_enabled"]["darwinbox"] = False
        if current_version < 17 <= default_version:
            merged["source_enabled"]["hirebase"] = False
        if current_version < 18 <= default_version:
            merged["source_enabled"]["theirstack"] = False
        if current_version < 20 <= default_version:
            merged["source_enabled"]["brightdata_linkedin"] = bool(
                defaults.get("source_enabled", {}).get("brightdata_linkedin", False)
            )
    # Version 22 changes Hirebase from a once-daily sampler to a cheap,
    # five-minute fallback check. Actual metered searches remain gated by
    # upstream availability, a LinkedIn-only query, and the monthly hard cap.
    if current_version < 22 <= default_version:
        merged.setdefault("poll_seconds", {})["hirebase"] = max(
            300, int(defaults.get("poll_seconds", {}).get("hirebase", 300) or 300)
        )
    # Version 23 checks Bright Data's LinkedIn fallback every two minutes.
    # Snapshot cadence and the provider record budget are enforced separately.
    if current_version < 23 <= default_version:
        merged.setdefault("poll_seconds", {})["brightdata_linkedin"] = max(
            120, int(defaults.get("poll_seconds", {}).get("brightdata_linkedin", 120) or 120)
        )
    # Version 24 enables the already-configured, budgeted LinkedIn backup in
    # production. Its API key and monthly/daily record caps remain mandatory.
    if current_version < 24 <= default_version:
        merged.setdefault("source_enabled", {})["brightdata_linkedin"] = bool(
            defaults.get("source_enabled", {}).get("brightdata_linkedin", False)
        )
    # Version 25 adds public job feeds. Preserve each environment's opt-in policy.
    if current_version < 25 <= default_version:
        for source in ("remoteok", "himalayas", "weworkremotely", "jobicy"):
            merged.setdefault("source_enabled", {})[source] = bool(
                defaults.get("source_enabled", {}).get(source, False)
            )
        # Jobicy was introduced with a default public feed endpoint. Older
        # persisted configs can contain an explicit empty list from before the
        # feed existed; when this environment opts into Jobicy, seed that
        # repository-owned endpoint so startup validation and migration agree.
        if merged["source_enabled"].get("jobicy") and not merged.get("jobicy_boards"):
            default_jobicy_boards = defaults.get("jobicy_boards", [])
            if default_jobicy_boards:
                merged["jobicy_boards"] = json.loads(
                    json.dumps(default_jobicy_boards)
                )
    # Version 26 pauses We Work Remotely ingestion until the operator has
    # written confirmation that a job-search product may use its feed/data.
    if current_version < 26 <= default_version:
        merged.setdefault("source_enabled", {})["weworkremotely"] = False
    # Version 27 expands the capped TheirStack query to approved portal domains
    # and checks their index every 15 minutes. Preserve the existing hard credit
    # limits; old persisted hourly settings must not silently keep the feed slow.
    if current_version < 27 <= default_version:
        merged.setdefault("poll_seconds", {})["theirstack_api"] = int(
            defaults.get("poll_seconds", {}).get("theirstack_api", 900) or 900
        )
    # Version 28 balanced the existing searches. Version 29 broadens the
    # repository-owned title families while preserving provider cadence/caps.
    if current_version < 28 <= default_version:
        for key in ("linkedin_queries", "naukri_queries", "discovery_job_titles"):
            merged[key] = json.loads(json.dumps(defaults.get(key, [])))
    if current_version < 29 <= default_version:
        for key in ("linkedin_queries", "naukri_queries", "discovery_job_titles"):
            merged[key] = json.loads(json.dumps(defaults.get(key, [])))
    return merged


def _parse_workday_board_url(value: Any) -> dict[str, str] | None:
    """Resolve a public Workday career-board URL into its CXS identifiers."""
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 500:
        return None
    try:
        parsed = urlsplit(value.strip())
        host = (parsed.hostname or "").lower()
        match = re.fullmatch(
            r"(?P<tenant>[a-z0-9-]{1,80})\.wd(?P<cluster>[0-9]{1,3})\.myworkdayjobs\.com",
            host,
        )
        if (
            parsed.scheme.lower() != "https"
            or not match
            or parsed.port not in (None, 443)
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            return None
        segments = [segment for segment in parsed.path.split("/") if segment]
        if segments and re.fullmatch(r"[a-z]{2}-[A-Z]{2}", segments[0]):
            segments = segments[1:]
        if len(segments) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", segments[0]):
            return None
        tenant = match.group("tenant")
        site = segments[0]
        return {
            "url": f"https://{host}/{site}",
            "host": host,
            "tenant": tenant,
            "cluster": match.group("cluster"),
            "site": site,
        }
    except ValueError:
        return None


def _optional_registry_id(board: dict[str, Any], provider: str) -> int | None:
    value = board.get("registry_id")
    if value is None:
        return None
    try:
        identifier = int(value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"{provider} registry_id must be an integer.") from exc
    if identifier < 1:
        raise HTTPException(status_code=422, detail=f"{provider} registry_id must be positive.")
    return identifier


def validate_config(config: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise HTTPException(status_code=422, detail="Configuration must be a JSON object.")

    for key in ("target_roles", "skills", "locations", "title_exclude", "excluded_role_terms"):
        value = config.get(key)
        if value is None:
            config[key] = []
            continue
        if not isinstance(value, list) or any(not isinstance(x, str) or not x.strip() for x in value):
            raise HTTPException(status_code=422, detail=f"{key} must be a list of non-empty strings.")
        config[key] = [x.strip() for x in value]

    if not config["target_roles"]:
        raise HTTPException(status_code=422, detail="At least one target role is required.")
    if not config["locations"]:
        raise HTTPException(status_code=422, detail="At least one target location is required.")

    for key in ("candidate_experience_years", "min_experience_years"):
        value = config.get(key)
        if value is not None:
            try:
                number = float(value)
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail=f"{key} must be a number or null.")
            if number < 0 or number > 30:
                raise HTTPException(status_code=422, detail=f"{key} must be between 0 and 30.")
            config[key] = number

    try:
        max_experience = float(config.get("max_experience_years", 3))
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="max_experience_years must be a number.")
    if max_experience < 0 or max_experience > 30:
        raise HTTPException(status_code=422, detail="max_experience_years must be between 0 and 30.")
    config["max_experience_years"] = max_experience

    if config.get("min_experience_years") is not None and config["min_experience_years"] > max_experience:
        raise HTTPException(status_code=422, detail="Minimum job experience cannot exceed maximum experience.")

    threshold = int(config.get("match_threshold", 55))
    if not 0 <= threshold <= 100:
        raise HTTPException(status_code=422, detail="match_threshold must be between 0 and 100.")
    config["match_threshold"] = threshold

    try:
        max_age_hours = int(config.get("max_age_hours", 72))
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="max_age_hours must be an integer.")
    if not 1 <= max_age_hours <= 720:
        raise HTTPException(status_code=422, detail="max_age_hours must be between 1 and 720 hours.")
    config["max_age_hours"] = max_age_hours

    for key in ("remote_only", "notifications_enabled", "require_explicit_experience_for_alerts"):
        config[key] = bool(config.get(key, False))

    greenhouse_boards = config.get("greenhouse_boards", [])
    if not isinstance(greenhouse_boards, list):
        raise HTTPException(status_code=422, detail="greenhouse_boards must be a list.")
    if len(greenhouse_boards) > 50:
        raise HTTPException(status_code=422, detail="greenhouse_boards cannot contain more than 50 boards.")
    normalized_boards: list[dict[str, str]] = []
    seen_board_tokens: set[str] = set()
    for board in greenhouse_boards:
        if not isinstance(board, dict):
            raise HTTPException(status_code=422, detail="Each greenhouse board must be an object.")
        token = board.get("token")
        company = board.get("company")
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", token.strip()):
            raise HTTPException(status_code=422, detail="Each greenhouse board requires a valid public board token.")
        if not isinstance(company, str) or not company.strip() or len(company.strip()) > 120:
            raise HTTPException(status_code=422, detail="Each greenhouse board requires a company label of at most 120 characters.")
        token = token.strip()
        if token.lower() in seen_board_tokens:
            raise HTTPException(status_code=422, detail=f"Duplicate Greenhouse board token: {token}.")
        seen_board_tokens.add(token.lower())
        normalized_entry = {"token": token, "company": company.strip()}
        registry_id = _optional_registry_id(board, "Greenhouse")
        if registry_id is not None:
            normalized_entry["registry_id"] = registry_id
        normalized_boards.append(normalized_entry)
    config["greenhouse_boards"] = normalized_boards

    ashby_boards = config.get("ashby_boards", [])
    if not isinstance(ashby_boards, list):
        raise HTTPException(status_code=422, detail="ashby_boards must be a list.")
    if len(ashby_boards) > 20:
        raise HTTPException(status_code=422, detail="ashby_boards cannot contain more than 20 boards.")
    normalized_ashby_boards: list[dict[str, str]] = []
    seen_ashby_board_names: set[str] = set()
    for board in ashby_boards:
        if not isinstance(board, dict):
            raise HTTPException(status_code=422, detail="Each Ashby board must be an object.")
        name = board.get("board")
        company = board.get("company")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9_-](?:[A-Za-z0-9._-]{0,78}[A-Za-z0-9_-])?", name.strip())
            or ".." in name.strip()
        ):
            raise HTTPException(status_code=422, detail="Each Ashby board requires a valid public board name.")
        if not isinstance(company, str) or not company.strip() or len(company.strip()) > 120:
            raise HTTPException(status_code=422, detail="Each Ashby board requires a company label of at most 120 characters.")
        name = name.strip()
        if name.lower() in seen_ashby_board_names:
            raise HTTPException(status_code=422, detail=f"Duplicate Ashby board name: {name}.")
        seen_ashby_board_names.add(name.lower())
        normalized_entry = {"board": name, "company": company.strip()}
        registry_id = _optional_registry_id(board, "Ashby")
        if registry_id is not None:
            normalized_entry["registry_id"] = registry_id
        normalized_ashby_boards.append(normalized_entry)
    config["ashby_boards"] = normalized_ashby_boards

    lever_boards = config.get("lever_boards", [])
    if not isinstance(lever_boards, list):
        raise HTTPException(status_code=422, detail="lever_boards must be a list.")
    if len(lever_boards) > LEVER_MAX_BOARDS:
        raise HTTPException(
            status_code=422,
            detail=f"lever_boards cannot contain more than {LEVER_MAX_BOARDS} boards.",
        )
    normalized_lever_boards: list[dict[str, str]] = []
    seen_lever_sites: set[tuple[str, str]] = set()
    for board in lever_boards:
        if not isinstance(board, dict):
            raise HTTPException(status_code=422, detail="Each Lever board must be an object.")
        site = board.get("site")
        company = board.get("company")
        instance = str(board.get("instance") or "global").strip().lower()
        if not isinstance(site, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", site.strip()):
            raise HTTPException(status_code=422, detail="Each Lever board requires a valid public site name.")
        if not isinstance(company, str) or not company.strip() or len(company.strip()) > 120:
            raise HTTPException(status_code=422, detail="Each Lever board requires a company label of at most 120 characters.")
        if instance not in {"global", "eu"}:
            raise HTTPException(status_code=422, detail="Lever board instance must be 'global' or 'eu'.")
        site = site.strip()
        identity = (instance, site.lower())
        if identity in seen_lever_sites:
            raise HTTPException(status_code=422, detail=f"Duplicate Lever board site: {site} ({instance}).")
        seen_lever_sites.add(identity)
        normalized_entry = {"site": site, "company": company.strip(), "instance": instance}
        registry_id = _optional_registry_id(board, "Lever")
        if registry_id is not None:
            normalized_entry["registry_id"] = registry_id
        normalized_lever_boards.append(normalized_entry)
    config["lever_boards"] = normalized_lever_boards

    workday_boards = config.get("workday_boards", [])
    if not isinstance(workday_boards, list):
        raise HTTPException(status_code=422, detail="workday_boards must be a list.")
    if len(workday_boards) > WORKDAY_MAX_BOARDS:
        raise HTTPException(status_code=422, detail=f"workday_boards cannot contain more than {WORKDAY_MAX_BOARDS} boards.")
    normalized_workday_boards: list[dict[str, str]] = []
    seen_workday_boards: set[tuple[str, str]] = set()
    for board in workday_boards:
        if not isinstance(board, dict):
            raise HTTPException(status_code=422, detail="Each Workday board must be an object.")
        parsed_board = _parse_workday_board_url(board.get("url"))
        company = board.get("company")
        if not parsed_board:
            raise HTTPException(status_code=422, detail="Each Workday board requires an HTTPS public myworkdayjobs.com career URL.")
        if not isinstance(company, str) or not company.strip() or len(company.strip()) > 120:
            raise HTTPException(status_code=422, detail="Each Workday board requires a company label of at most 120 characters.")
        identity = (parsed_board["host"], parsed_board["site"].lower())
        if identity in seen_workday_boards:
            raise HTTPException(status_code=422, detail="Duplicate Workday career board URL.")
        seen_workday_boards.add(identity)
        normalized_entry = {"url": parsed_board["url"], "company": company.strip()}
        registry_id = _optional_registry_id(board, "Workday")
        if registry_id is not None:
            normalized_entry["registry_id"] = registry_id
        normalized_workday_boards.append(normalized_entry)
    config["workday_boards"] = normalized_workday_boards

    smartrecruiters_boards = config.get("smartrecruiters_boards", [])
    if not isinstance(smartrecruiters_boards, list) or len(smartrecruiters_boards) > SMARTRECRUITERS_MAX_BOARDS:
        raise HTTPException(status_code=422, detail=f"smartrecruiters_boards must be a list with at most {SMARTRECRUITERS_MAX_BOARDS} entries.")
    normalized_smartrecruiters: list[dict[str, str]] = []
    seen_smartrecruiters: set[str] = set()
    for board in smartrecruiters_boards:
        if not isinstance(board, dict):
            raise HTTPException(status_code=422, detail="Each SmartRecruiters board must be an object.")
        identifier = board.get("company_identifier") or board.get("identifier")
        company = board.get("company")
        if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", identifier.strip()):
            raise HTTPException(status_code=422, detail="Each SmartRecruiters board requires a valid company identifier.")
        if not isinstance(company, str) or not company.strip() or len(company.strip()) > 120:
            raise HTTPException(status_code=422, detail="Each SmartRecruiters board requires a company label of at most 120 characters.")
        identifier = identifier.strip()
        if identifier.lower() in seen_smartrecruiters:
            raise HTTPException(status_code=422, detail=f"Duplicate SmartRecruiters company identifier: {identifier}.")
        seen_smartrecruiters.add(identifier.lower())
        normalized_entry = {"company_identifier": identifier, "company": company.strip()}
        registry_id = _optional_registry_id(board, "SmartRecruiters")
        if registry_id is not None:
            normalized_entry["registry_id"] = registry_id
        normalized_smartrecruiters.append(normalized_entry)
    config["smartrecruiters_boards"] = normalized_smartrecruiters

    workable_boards = config.get("workable_boards", [])
    if not isinstance(workable_boards, list) or len(workable_boards) > WORKABLE_MAX_BOARDS:
        raise HTTPException(status_code=422, detail=f"workable_boards must be a list with at most {WORKABLE_MAX_BOARDS} entries.")
    normalized_workable: list[dict[str, str]] = []
    seen_workable: set[str] = set()
    for board in workable_boards:
        if not isinstance(board, dict):
            raise HTTPException(status_code=422, detail="Each Workable board must be an object.")
        account = board.get("account") or board.get("subdomain")
        company = board.get("company")
        if not isinstance(account, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,100}", account.strip()):
            raise HTTPException(status_code=422, detail="Each Workable board requires a valid public account slug.")
        if not isinstance(company, str) or not company.strip() or len(company.strip()) > 120:
            raise HTTPException(status_code=422, detail="Each Workable board requires a company label of at most 120 characters.")
        account = account.strip()
        if account.lower() in seen_workable:
            raise HTTPException(status_code=422, detail=f"Duplicate Workable account: {account}.")
        seen_workable.add(account.lower())
        normalized_entry = {"account": account, "company": company.strip()}
        registry_id = _optional_registry_id(board, "Workable")
        if registry_id is not None:
            normalized_entry["registry_id"] = registry_id
        normalized_workable.append(normalized_entry)
    config["workable_boards"] = normalized_workable

    keka_boards = config.get("keka_boards", [])
    if not isinstance(keka_boards, list) or len(keka_boards) > KEKA_MAX_BOARDS:
        raise HTTPException(status_code=422, detail=f"keka_boards must be a list with at most {KEKA_MAX_BOARDS} entries.")
    normalized_keka: list[dict[str, Any]] = []
    seen_keka: set[str] = set()
    for board in keka_boards:
        if not isinstance(board, dict):
            raise HTTPException(status_code=422, detail="Each Keka board must be an object.")
        careers_url = board.get("careers_url") or board.get("url")
        detected = board_discovery.detect_ats_board(careers_url) if isinstance(careers_url, str) else None
        company = board.get("company")
        if not detected or detected.get("provider") != "keka":
            raise HTTPException(status_code=422, detail="Each Keka board requires a public HTTPS https://<tenant>.keka.com/careers URL.")
        if not isinstance(company, str) or not company.strip() or len(company.strip()) > 120:
            raise HTTPException(status_code=422, detail="Each Keka board requires a company label of at most 120 characters.")
        board_key = str(detected["board_key"]).lower()
        if board_key in seen_keka:
            raise HTTPException(status_code=422, detail=f"Duplicate Keka public portal: {board_key}.")
        seen_keka.add(board_key)
        entry = {"careers_url": detected["board_url"], "company": company.strip()}
        registry_id = _optional_registry_id(board, "Keka")
        if registry_id is not None:
            entry["registry_id"] = registry_id
        normalized_keka.append(entry)
    config["keka_boards"] = normalized_keka

    darwinbox_boards = config.get("darwinbox_boards", [])
    if not isinstance(darwinbox_boards, list) or len(darwinbox_boards) > DARWINBOX_MAX_BOARDS:
        raise HTTPException(status_code=422, detail=f"darwinbox_boards must be a list with at most {DARWINBOX_MAX_BOARDS} entries.")
    normalized_darwinbox: list[dict[str, Any]] = []
    seen_darwinbox: set[tuple[str, str]] = set()
    for board in darwinbox_boards:
        if not isinstance(board, dict):
            raise HTTPException(status_code=422, detail="Each Darwinbox board must be an object.")
        careers_url = board.get("careers_url") or board.get("url")
        detected = board_discovery.detect_ats_board(careers_url) if isinstance(careers_url, str) else None
        company = board.get("company")
        if not detected or detected.get("provider") != "darwinbox":
            raise HTTPException(status_code=422, detail="Each Darwinbox board requires a public HTTPS /ms/candidatev2/<companyId>/careers URL.")
        if not isinstance(company, str) or not company.strip() or len(company.strip()) > 120:
            raise HTTPException(status_code=422, detail="Each Darwinbox board requires a company label of at most 120 characters.")
        identity = (str(detected["host"]).lower(), str(detected["board_key"]).lower())
        if identity in seen_darwinbox:
            raise HTTPException(status_code=422, detail="Duplicate Darwinbox careers board.")
        seen_darwinbox.add(identity)
        entry = {"careers_url": detected["board_url"], "company": company.strip()}
        registry_id = _optional_registry_id(board, "Darwinbox")
        if registry_id is not None:
            entry["registry_id"] = registry_id
        normalized_darwinbox.append(entry)
    config["darwinbox_boards"] = normalized_darwinbox

    recruitee_boards = config.get("recruitee_boards", [])
    if not isinstance(recruitee_boards, list) or len(recruitee_boards) > recruitee.MAX_BOARDS:
        raise HTTPException(status_code=422, detail=f"recruitee_boards must be a list with at most {recruitee.MAX_BOARDS} entries.")
    normalized_recruitee: dict[str, dict[str, Any]] = {}
    for board in recruitee_boards:
        if not isinstance(board, dict):
            raise HTTPException(status_code=422, detail="Each Recruitee board must be an object.")
        name = str(board.get("board") or "").strip().lower()
        company = board.get("company")
        if not recruitee.BOARD_NAME.fullmatch(name) or not isinstance(company, str) or not 1 <= len(company.strip()) <= 120:
            raise HTTPException(status_code=422, detail="Each Recruitee board requires a careers subdomain and a company name.")
        if name in normalized_recruitee:
            raise HTTPException(status_code=422, detail=f"Duplicate Recruitee board: {name}.")
        entry = {"board": name, "company": company.strip()}
        registry_id = _optional_registry_id(board, "Recruitee")
        if registry_id is not None:
            entry["registry_id"] = registry_id
        normalized_recruitee[name] = entry
    config["recruitee_boards"] = list(normalized_recruitee.values())

    source_enabled = config.get("source_enabled", {})
    if not isinstance(source_enabled, dict):
        raise HTTPException(status_code=422, detail="source_enabled must be an object.")
    for source, label in public_job_boards.LABELS.items():
        key = f"{source}_boards"
        entries = config.get(key, [])
        if not isinstance(entries, list) or len(entries) > public_job_boards.MAX_BOARDS:
            raise HTTPException(status_code=422, detail=f"{key} must list at most {public_job_boards.MAX_BOARDS} boards.")
        normalized = {}
        for entry in entries:
            if not isinstance(entry, dict):
                raise HTTPException(status_code=422, detail=f"Each {label} board must be an object.")
            board = public_job_boards.detect(entry.get("careers_url"))
            company = entry.get("company")
            if not board or board.source != source or not isinstance(company, str) or not 1 <= len(company.strip()) <= 120:
                raise HTTPException(status_code=422, detail=f"Each {label} board requires a public careers URL and company name.")
            if board.key in normalized:
                raise HTTPException(status_code=422, detail=f"Duplicate {label} board: {board.key}.")
            saved = {"careers_url": board.url, "company": company.strip()}
            registry_id = _optional_registry_id(entry, label)
            if registry_id is not None:
                saved["registry_id"] = registry_id
            normalized[board.key] = saved
        if source_enabled.get(source) and not normalized:
            raise HTTPException(status_code=422, detail=f"Add at least one public {label} careers board before enabling {label}.")
        config[key] = list(normalized.values())
    config["source_enabled"] = {
        "linkedin": bool(source_enabled.get("linkedin", True)),
        "naukri": bool(source_enabled.get("naukri", True)),
        "instahyre": bool(source_enabled.get("instahyre", True)),
        "greenhouse": bool(source_enabled.get("greenhouse", False)),
        "ashby": bool(source_enabled.get("ashby", False)),
        "lever": bool(source_enabled.get("lever", False)),
        "workday": bool(source_enabled.get("workday", False)),
        "smartrecruiters": bool(source_enabled.get("smartrecruiters", False)),
        "workable": bool(source_enabled.get("workable", False)),
        "keka": bool(source_enabled.get("keka", False)),
        "darwinbox": bool(source_enabled.get("darwinbox", False)),
        "recruitee": bool(source_enabled.get("recruitee", False)),
        "hirebase": bool(source_enabled.get("hirebase", False)),
        "theirstack": bool(source_enabled.get("theirstack", False)),
        "theirstack_api": bool(source_enabled.get("theirstack_api", False)),
        "brightdata_linkedin": bool(source_enabled.get("brightdata_linkedin", False)),
        "remoteok": bool(source_enabled.get("remoteok", False)),
        "himalayas": bool(source_enabled.get("himalayas", False)),
        "weworkremotely": bool(source_enabled.get("weworkremotely", False)),
        "jobicy": bool(source_enabled.get("jobicy", False)),
    }
    for source in public_job_boards.LABELS:
        config["source_enabled"][source] = bool(source_enabled.get(source, False))
    if config["source_enabled"]["hirebase"] and not hirebase.api_key_configured():
        raise HTTPException(status_code=422, detail="Configure HIREBASE_API_KEY in the isolated server environment before enabling Hirebase.")
    if config["source_enabled"]["theirstack"] and len(os.getenv("THEIRSTACK_WEBHOOK_SECRET", "")) < 16:
        raise HTTPException(
            status_code=422,
            detail="Configure a TheirStack webhook signing secret of at least 16 characters on the server before enabling TheirStack.",
        )
    if config["source_enabled"]["theirstack_api"] and not theirstack_api.api_key_configured():
        raise HTTPException(
            status_code=422,
            detail="Configure THEIRSTACK_API_KEY in the isolated server environment before enabling TheirStack API polling.",
        )
    if config["source_enabled"]["brightdata_linkedin"] and not brightdata_linkedin.api_key_configured():
        raise HTTPException(
            status_code=422,
            detail="Configure BRIGHTDATA_API_KEY in the isolated server environment before enabling Bright Data LinkedIn discovery.",
        )
    if config["source_enabled"]["workday"] and not normalized_workday_boards:
        raise HTTPException(
            status_code=422,
            detail="Add at least one verified Workday public career board before enabling Workday.",
        )
    for source, configured_boards in (
        ("smartrecruiters", normalized_smartrecruiters),
        ("workable", normalized_workable),
        ("keka", normalized_keka),
        ("darwinbox", normalized_darwinbox),
        ("recruitee", normalized_recruitee),
    ):
        if config["source_enabled"][source] and not configured_boards:
            raise HTTPException(status_code=422, detail=f"Add at least one verified {source.title()} public career board before enabling {source.title()}.")

    poll_seconds = config.get("poll_seconds", {})
    if not isinstance(poll_seconds, dict):
        raise HTTPException(status_code=422, detail="poll_seconds must be an object.")
    config["poll_seconds"] = {
        name: max(60, int(poll_seconds.get(name, default)))
        for name, default in {
            "linkedin": 60,
            "naukri": 300,
            "instahyre": 600,
            "greenhouse": 900,
            "ashby": 1800,
            "lever": 1800,
            "workday": 120,
            "smartrecruiters": 120,
            "workable": 120,
            "keka": 120,
            "darwinbox": 120,
            "hirebase": 300,
            "theirstack_api": 900,
            "brightdata_linkedin": 300,
            "remoteok": 900,
            "himalayas": 3600,
            "weworkremotely": 600,
            "jobicy": 3600,
        }.items()
    }
    # Qualified intervals use the same stable identity as the scheduler.
    for name, interval in poll_seconds.items():
        if not isinstance(name, str):
            continue
        provider, separator, board_key = name.partition("/")
        if separator and provider in board_scheduler.BOARD_CONFIG_KEYS:
            if not board_key or "/" in board_key or type(interval) is not int or interval < 60:
                raise HTTPException(status_code=422, detail="Board poll intervals require a board key and at least 60 seconds.")
            config["poll_seconds"][name] = interval

    return config


def suppress_preexisting_unknown_experience_pending_notifications(
    cutoff_minutes: int = 10,
) -> int:
    """Avoid replaying old pending matches when migrating away from the hidden experience gate.

    Only pending, never-attempted opportunities that were specifically blocked by
    the old explicit-experience policy and are older than the short live window
    are suppressed. New pending matches stay eligible under the updated policy.
    """
    if not DB_PATH.exists():
        return 0
    cutoff = iso(now() - dt.timedelta(minutes=max(1, cutoff_minutes)))
    timestamp = iso(now())
    reasons = json.dumps([
        "suppressed during alert-policy migration",
        "not replayed to avoid a historical Telegram alert burst",
        "future fresh source observations will use the updated threshold policy",
    ], ensure_ascii=False)
    with db_lock, connect_sqlite(DB_PATH) as conn:
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if not {"notification_ledger", "jobs", "job_evaluations"}.issubset(tables):
            return 0
        cursor = conn.execute("""
            UPDATE notification_ledger
            SET status='suppressed',
                candidate_job_id=NULL,
                updated_at=?,
                next_attempt_at=NULL,
                decision_reason_json=?
            WHERE status='pending'
              AND candidate_job_id IS NULL
              AND attempt_count=0
              AND sent_at IS NULL
              AND created_at < ?
              AND canonical_opportunity_id IN (
                  SELECT DISTINCT j.canonical_opportunity_id
                  FROM jobs j
                  JOIN job_evaluations e ON e.job_id=j.id
                  WHERE j.canonical_opportunity_id IS NOT NULL
                    AND e.match=1
                    AND e.alertable=0
                    AND e.alertability_reasons_json LIKE
                        '%explicit experience required for alerts%'
              )
        """, (timestamp, reasons, cutoff))
        conn.commit()
        return cursor.rowcount


def ensure_runtime_config() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    defaults = _default_config()
    if RUNTIME_CONFIG_PATH.exists():
        try:
            current = json.loads(RUNTIME_CONFIG_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            current = {}
    else:
        current = {}

    current_version = int(current.get("config_version", 1) or 1)
    default_version = int(defaults.get("config_version", 1) or 1)
    migrate_alert_policy = current_version < 9 <= default_version

    merged = validate_config(_merge_config(defaults, current))
    serialized = json.dumps(merged, indent=2, ensure_ascii=False) + "\n"
    if not RUNTIME_CONFIG_PATH.exists() or RUNTIME_CONFIG_PATH.read_text(encoding="utf-8") != serialized:
        tmp = RUNTIME_CONFIG_PATH.with_suffix(".tmp")
        tmp.write_text(serialized, encoding="utf-8")
        os.replace(tmp, RUNTIME_CONFIG_PATH)

    # init_db runs before startup config migration. Preserve recently discovered
    # pending matches, but suppress older entries that were held only by the
    # retired experience gate so the new policy does not replay historical alerts.
    if migrate_alert_policy:
        suppressed = suppress_preexisting_unknown_experience_pending_notifications()
        if suppressed:
            log.warning(
                "alert policy migration suppressed %s historical pending notifications",
                suppressed,
            )


def get_config() -> dict[str, Any]:
    with config_lock:
        ensure_runtime_config()
        return json.loads(RUNTIME_CONFIG_PATH.read_text(encoding="utf-8"))


def save_config(config: dict[str, Any]) -> dict[str, Any]:
    validated = validate_config(_merge_config(_default_config(), config))
    with config_lock:
        tmp = RUNTIME_CONFIG_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(validated, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, RUNTIME_CONFIG_PATH)
    return validated


def ensure_config_token() -> None:
    if os.getenv("JOB_RADAR_CONFIG_TOKEN"):
        return
    if CONFIG_TOKEN_PATH.exists():
        return
    CONFIG_TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    CONFIG_TOKEN_PATH.write_text(token + "\n", encoding="utf-8")
    CONFIG_TOKEN_PATH.chmod(0o600)


def get_config_token() -> str:
    return os.getenv("JOB_RADAR_CONFIG_TOKEN") or CONFIG_TOKEN_PATH.read_text(encoding="utf-8").strip()


def authorize_config_update(provided_token: str | None) -> None:
    if not provided_token or not secrets.compare_digest(provided_token, get_config_token()):
        raise HTTPException(status_code=401, detail="Invalid or missing X-Config-Token.")


IST = ZoneInfo("Asia/Kolkata")


def now() -> dt.datetime:
    return dt.datetime.now(UTC)


def current_day_start_utc() -> dt.datetime:
    local_now = now().astimezone(IST)
    local_midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    return local_midnight.astimezone(UTC)


def iso(value: dt.datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value else None


def parse_relative(value: str | float | int | None, base: dt.datetime | None = None) -> dt.datetime | None:
    if value is None or value == "":
        return None
    base = base or now()
    if isinstance(value, (int, float)):
        timestamp = float(value)
        if timestamp > 1e11:
            timestamp /= 1000
        try:
            return dt.datetime.fromtimestamp(timestamp, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    raw_text = str(value).strip()
    text = raw_text.lower()
    if text in {"just now", "now", "today"}:
        return base
    if text == "yesterday":
        return base - dt.timedelta(days=1)
    m = re.search(r"(\d+)\s*(minute|min|hour|hr|day|week)s?\s*(?:ago)?", text)
    if not m:
        try:
            iso_text = (
                raw_text[:-1] + "+00:00"
                if raw_text.endswith(("Z", "z"))
                else raw_text
            )
            parsed = dt.datetime.fromisoformat(iso_text)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        except ValueError:
            return None
    amount = int(m.group(1))
    seconds = {
        "minute": 60, "min": 60, "hour": 3600, "hr": 3600,
        "day": 86400, "week": 604800
    }[m.group(2)]
    return base - dt.timedelta(seconds=amount * seconds)


def normalize_job(
    source: str,
    source_id: str,
    company: str,
    title: str,
    location: str,
    url: str,
    posted_at: dt.datetime | None,
    posted_precision: str,
    description: str = "",
    description_format: str = "plain",
    source_details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    discovered = now()
    if posted_at is not None:
        comparable_posted_at = posted_at
        if comparable_posted_at.tzinfo is None:
            comparable_posted_at = comparable_posted_at.replace(tzinfo=UTC)
        if comparable_posted_at.astimezone(UTC) > discovered:
            # Some source "just now" labels can resolve later than first discovery.
            # Keep the discovery time authoritative rather than showing a future post.
            posted_at = None
            posted_precision = "unknown"
    raw_description = str(description or "")
    contains_html = bool(re.search(
        r"(?is)<(?:p|div|ul|ol|li|br|h[1-6]|section|article|strong|b)\b",
        html_lib.unescape(raw_description),
    ))
    if str(description_format).lower() == "html" or contains_html:
        description = description_to_markdown(
            BeautifulSoup(html_lib.unescape(raw_description), "html.parser")
        )
        description_format = "markdown" if description else "plain"
    details = dict(source_details) if isinstance(source_details, dict) else {}
    location, supplied_mode = resolve_work_location(description, location, title)
    if supplied_mode == "remote" and location:
        location = f"Remote - {location}"
    if supplied_mode and not details.get("workplace_type"):
        details["workplace_type"] = supplied_mode
    return {
        "source": source,
        "source_job_id": str(source_id),
        "company": (company or "").strip(),
        "title": (title or "").strip(),
        "location": location,
        "url": (url or "").strip(),
        "source_posted_at": iso(posted_at),
        "posted_precision": posted_precision,
        "discovered_at": iso(discovered),
        "discovery_latency_seconds": (
            max(0, int((discovered - posted_at).total_seconds()))
            if posted_at and posted_precision == "minute" else None
        ),
        "description": description or "",
        "description_format": (
            "markdown" if str(description_format).lower() == "markdown" else "plain"
        ),
        "source_details": details,
    }


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _job_for_canonical(conn: sqlite3.Connection, job_id: int) -> dict[str, Any] | None:
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not row:
        return None
    job = dict(row)
    if job.get("experience_extraction_version") == EXPERIENCE_EXTRACTION_VERSION and (
        job.get("experience_min_years") is not None or job.get("experience_max_years") is not None
    ):
        job["jd_experience_min_years"] = job.get("experience_min_years")
        job["jd_experience_max_years"] = job.get("experience_max_years")
    # Reuse only a fresh, exact-JD Gemini cache result that has validated
    # verbatim evidence for required total-professional experience. The regex
    # parser remains the fallback whenever Gemini is unavailable or ambiguous.
    trusted_experience = cached_matcher_experience(job, conn)
    if trusted_experience:
        job["jd_experience_min_years"] = trusted_experience["experience_min_years"]
        job["jd_experience_max_years"] = trusted_experience["experience_max_years"]
        job["jd_experience_source"] = "gemini_verified"
    return job


def _candidate_canonical_groups(conn: sqlite3.Connection, job: dict[str, Any]) -> list[dict[str, Any]]:
    conn.row_factory = sqlite3.Row
    identity = canonical_identity(job)
    # Public observations may link to public opportunities; a private
    # observation may additionally link to another observation owned by the
    # same account, but never to another account's private canonical record.
    owner_id = job.get("source_owner_user_id")
    if identity["url_norm"]:
        rows = conn.execute("""
            SELECT co.id, co.canonical_url, co.company_norm, co.title_norm, co.location_norm,
                   j.id AS representative_job_id, j.source AS representative_source,
                   j.company, j.title, j.location, j.url,
                   j.description, j.source_posted_at, j.discovered_at
            FROM canonical_opportunities co
            JOIN jobs j ON j.id = co.representative_job_id
            WHERE co.canonical_url=?
              AND (j.source_owner_user_id IS NULL OR j.source_owner_user_id=?)
            LIMIT 20
        """, (identity["url_norm"], owner_id)).fetchall()
        if rows:
            return [dict(row) for row in rows]
    # Private Gmail observations may reuse an exact known public URL, but
    # must not merge into a merely similar vacancy based on employer/title/
    # location; distinct postings can legitimately share all three.
    if owner_id is not None:
        return []

    rows = conn.execute("""
        SELECT co.id, co.canonical_url, co.company_norm, co.title_norm, co.location_norm,
               j.id AS representative_job_id, j.source AS representative_source,
               j.company, j.title, j.location, j.url,
               j.description, j.source_posted_at, j.discovered_at
        FROM canonical_opportunities co
        JOIN jobs j ON j.id = co.representative_job_id
        WHERE co.company_norm=? AND co.location_norm=?
          AND (j.source_owner_user_id IS NULL OR j.source_owner_user_id=?)
        ORDER BY co.last_seen_at DESC
        LIMIT 100
    """, (identity["company_norm"], identity["location_norm"], owner_id)).fetchall()
    return [dict(row) for row in rows]


def _create_canonical_group(
    conn: sqlite3.Connection,
    job_id: int,
    job: dict[str, Any],
    method: str,
    confidence: int,
    notification_state: str = "pending",
) -> int:
    identity = canonical_identity(job)
    canonical_url = identity["url_norm"] or None
    cur = conn.execute("""
        INSERT INTO canonical_opportunities (
            canonical_url, company_norm, title_norm, location_norm,
            representative_job_id, first_seen_at, last_seen_at, identity_version
        ) VALUES (?,?,?,?,?,?,?,2)
    """, (
        canonical_url,
        identity["company_norm"],
        identity["title_norm"],
        identity["location_norm"],
        job_id,
        job["discovered_at"],
        job.get("last_seen_at") or job["discovered_at"],
    ))
    canonical_id = int(cur.lastrowid)
    conn.execute("""
        UPDATE jobs
        SET canonical_opportunity_id=?,
            canonical_match_method=?,
            canonical_match_confidence=?
        WHERE id=?
    """, (canonical_id, method, confidence, job_id))
    # Gmail-only canonical groups must never enter the legacy/global
    # notification ledger. Their delivery is exclusively per-user.
    if job.get("source_owner_user_id") is None:
        _ensure_notification_state(conn, canonical_id, notification_state)
    return canonical_id


def _assign_canonical(
    conn: sqlite3.Connection,
    job_id: int,
    notification_state: str = "pending",
) -> tuple[int, str, int]:
    job = _job_for_canonical(conn, job_id)
    if not job:
        raise ValueError(f"Job {job_id} does not exist")

    existing_id = job.get("canonical_opportunity_id")
    if existing_id:
        conn.execute(
            "UPDATE canonical_opportunities SET last_seen_at=? WHERE id=?",
            (job["last_seen_at"], existing_id),
        )
        return int(existing_id), job.get("canonical_match_method") or "existing", int(job.get("canonical_match_confidence") or 0)

    best_id = None
    best_score = 0
    best_method = "none"
    identity = canonical_identity(job)
    for candidate in _candidate_canonical_groups(conn, job):
        candidate_source = candidate.get("representative_source")
        same_source = candidate_source and candidate_source == job.get("source")
        same_canonical_url = bool(identity["url_norm"]) and candidate.get("canonical_url") == identity["url_norm"]
        if same_source and not same_canonical_url:
            continue
        score, method = canonical_match_score(job, candidate)
        if score > best_score:
            best_id = int(candidate["id"])
            best_score = score
            best_method = method

    if best_id is not None and auto_link_allowed(best_score, best_method):
        conn.execute("""
            UPDATE jobs
            SET canonical_opportunity_id=?,
                canonical_match_method=?,
                canonical_match_confidence=?
            WHERE id=?
        """, (best_id, best_method, best_score, job_id))
        conn.execute(
            "UPDATE canonical_opportunities SET last_seen_at=? WHERE id=?",
            (job["last_seen_at"], best_id),
        )
        return best_id, best_method, best_score

    new_id = _create_canonical_group(
        conn, job_id, job, "new", 0, notification_state
    )
    return new_id, "new", 0


CANONICAL_IDENTITY_VERSION = 2


def canonical_schema_needs_rebuild(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT MIN(identity_version), MAX(identity_version) FROM canonical_opportunities"
    ).fetchone()
    if not row or row[0] is None:
        return False
    return int(row[0]) < CANONICAL_IDENTITY_VERSION or int(row[1]) < CANONICAL_IDENTITY_VERSION


def rebuild_canonical_opportunities(conn: sqlite3.Connection) -> None:
    conn.execute("UPDATE jobs SET canonical_opportunity_id=NULL, canonical_match_method=NULL, canonical_match_confidence=NULL")
    conn.execute("DELETE FROM notification_ledger")
    conn.execute("DELETE FROM canonical_opportunities")


def backfill_notification_ledger() -> None:
    with db_lock, connect_sqlite(DB_PATH) as conn:
        conn.execute("""
            INSERT INTO notification_ledger (
                canonical_opportunity_id, status, created_at, updated_at
            )
            SELECT co.id, 'suppressed', co.first_seen_at, co.last_seen_at
            FROM canonical_opportunities co
            JOIN jobs representative ON representative.id=co.representative_job_id
            LEFT JOIN notification_ledger nl
                ON nl.canonical_opportunity_id = co.id
            WHERE representative.source_owner_user_id IS NULL
              AND nl.canonical_opportunity_id IS NULL
        """)
        conn.commit()


def backfill_canonical_opportunities() -> None:
    with db_lock, connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        if canonical_schema_needs_rebuild(conn):
            rebuild_canonical_opportunities(conn)
        rows = conn.execute("""
            SELECT id FROM jobs
            WHERE canonical_opportunity_id IS NULL
            ORDER BY first_seen_at ASC, id ASC
        """).fetchall()
        for row in rows:
            _assign_canonical(conn, int(row["id"]), notification_state="suppressed")
        conn.commit()


def _ensure_job_search_fts_schema(conn: sqlite3.Connection) -> bool:
    """Create a trigram index and keep it current; return whether it was built."""
    global _JOB_SEARCH_FTS_READY_DB_PATH
    conn.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS jobs_search_fts USING fts5(
            search_text,content='',tokenize='trigram'
        )
    """)
    conn.executescript("""
        CREATE TRIGGER IF NOT EXISTS jobs_search_fts_insert AFTER INSERT ON jobs BEGIN
            INSERT INTO jobs_search_fts(rowid,search_text) VALUES(new.id,
                COALESCE(new.company,'') || ' ' || COALESCE(new.title,'') || ' ' ||
                COALESCE(new.location,'') || ' ' || COALESCE(new.source,'') || ' ' ||
                COALESCE(new.source_job_id,'') || ' ' || COALESCE(new.description,'') || ' ' ||
                COALESCE(new.source_details_json,'{}'));
        END;
        CREATE TRIGGER IF NOT EXISTS jobs_search_fts_delete AFTER DELETE ON jobs BEGIN
            INSERT INTO jobs_search_fts(jobs_search_fts,rowid,search_text) VALUES('delete',old.id,
                COALESCE(old.company,'') || ' ' || COALESCE(old.title,'') || ' ' ||
                COALESCE(old.location,'') || ' ' || COALESCE(old.source,'') || ' ' ||
                COALESCE(old.source_job_id,'') || ' ' || COALESCE(old.description,'') || ' ' ||
                COALESCE(old.source_details_json,'{}'));
        END;
        CREATE TRIGGER IF NOT EXISTS jobs_search_fts_update
        AFTER UPDATE OF company,title,location,source,source_job_id,description,source_details_json ON jobs BEGIN
            INSERT INTO jobs_search_fts(jobs_search_fts,rowid,search_text) VALUES('delete',old.id,
                COALESCE(old.company,'') || ' ' || COALESCE(old.title,'') || ' ' ||
                COALESCE(old.location,'') || ' ' || COALESCE(old.source,'') || ' ' ||
                COALESCE(old.source_job_id,'') || ' ' || COALESCE(old.description,'') || ' ' ||
                COALESCE(old.source_details_json,'{}'));
            INSERT INTO jobs_search_fts(rowid,search_text) VALUES(new.id,
                COALESCE(new.company,'') || ' ' || COALESCE(new.title,'') || ' ' ||
                COALESCE(new.location,'') || ' ' || COALESCE(new.source,'') || ' ' ||
                COALESCE(new.source_job_id,'') || ' ' || COALESCE(new.description,'') || ' ' ||
                COALESCE(new.source_details_json,'{}'));
        END;
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS jobs_search_fts_state (
            id INTEGER PRIMARY KEY CHECK(id=1), indexed_at TEXT NOT NULL
        )
    """)
    ready = conn.execute("SELECT 1 FROM jobs_search_fts_state WHERE id=1").fetchone()
    _JOB_SEARCH_FTS_READY_DB_PATH = str(DB_PATH.resolve()) if ready else None
    return bool(ready)


def build_job_search_fts_index() -> bool:
    """Build the trigram index once; triggers maintain it after this point."""
    global _JOB_SEARCH_FTS_READY_DB_PATH, _JOB_EVALUATION_REASONS_FTS_READY_DB_PATH
    path = str(DB_PATH.resolve())
    jobs_index_built = False
    with DB_LOCK, connect_sqlite(DB_PATH) as conn:
        if not _ensure_job_search_fts_schema(conn):
            conn.execute("INSERT INTO jobs_search_fts(jobs_search_fts) VALUES('delete-all')")
            conn.execute("""
                INSERT INTO jobs_search_fts(rowid,search_text)
                SELECT id,COALESCE(company,'') || ' ' || COALESCE(title,'') || ' ' ||
                       COALESCE(location,'') || ' ' || COALESCE(source,'') || ' ' ||
                       COALESCE(source_job_id,'') || ' ' || COALESCE(description,'') || ' ' ||
                       COALESCE(source_details_json,'{}')
                FROM jobs
            """)
            conn.execute(
                "INSERT INTO jobs_search_fts_state(id,indexed_at) VALUES(1,?)",
                (iso(now()),),
            )
            jobs_index_built = True
        _ensure_job_evaluation_reasons_fts_schema(conn)
        if not _job_evaluation_reasons_fts_is_ready(conn):
            _build_job_evaluation_reasons_fts_index(conn)
        conn.commit()
    _JOB_SEARCH_FTS_READY_DB_PATH = path
    _JOB_EVALUATION_REASONS_FTS_READY_DB_PATH = path
    return jobs_index_built


def _ensure_job_evaluation_reasons_fts_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS job_evaluation_reasons_fts
        USING fts5(search_text,content='',tokenize='trigram')
    """)
    conn.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS user_job_evaluation_reasons_fts
        USING fts5(search_text,content='',tokenize='trigram')
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS job_evaluation_reasons_fts_state (
            id INTEGER PRIMARY KEY CHECK(id=1), indexed_at TEXT NOT NULL
        )
    """)
    conn.executescript(f"""
        CREATE TRIGGER IF NOT EXISTS job_evaluation_reasons_fts_insert
        AFTER INSERT ON job_evaluations BEGIN
            INSERT INTO job_evaluation_reasons_fts(rowid,search_text)
            VALUES(new.job_id,COALESCE(new.reasons_json,''));
        END;
        CREATE TRIGGER IF NOT EXISTS job_evaluation_reasons_fts_delete
        AFTER DELETE ON job_evaluations BEGIN
            INSERT INTO job_evaluation_reasons_fts(job_evaluation_reasons_fts,rowid,search_text)
            VALUES('delete',old.job_id,COALESCE(old.reasons_json,''));
        END;
        CREATE TRIGGER IF NOT EXISTS job_evaluation_reasons_fts_update
        AFTER UPDATE OF reasons_json ON job_evaluations BEGIN
            INSERT INTO job_evaluation_reasons_fts(job_evaluation_reasons_fts,rowid,search_text)
            VALUES('delete',old.job_id,COALESCE(old.reasons_json,''));
            INSERT INTO job_evaluation_reasons_fts(rowid,search_text)
            VALUES(new.job_id,COALESCE(new.reasons_json,''));
        END;
        CREATE TRIGGER IF NOT EXISTS user_job_evaluation_reasons_fts_insert
        AFTER INSERT ON user_job_evaluations BEGIN
            INSERT INTO user_job_evaluation_reasons_fts(rowid,search_text)
            VALUES(-(new.user_id*{_JOB_EVALUATION_SEARCH_ROWID_BASE}+new.job_id),COALESCE(new.reasons_json,''));
        END;
        CREATE TRIGGER IF NOT EXISTS user_job_evaluation_reasons_fts_delete
        AFTER DELETE ON user_job_evaluations BEGIN
            INSERT INTO user_job_evaluation_reasons_fts(user_job_evaluation_reasons_fts,rowid,search_text)
            VALUES('delete',-(old.user_id*{_JOB_EVALUATION_SEARCH_ROWID_BASE}+old.job_id),COALESCE(old.reasons_json,''));
        END;
        CREATE TRIGGER IF NOT EXISTS user_job_evaluation_reasons_fts_update
        AFTER UPDATE OF user_id,job_id,reasons_json ON user_job_evaluations BEGIN
            INSERT INTO user_job_evaluation_reasons_fts(user_job_evaluation_reasons_fts,rowid,search_text)
            VALUES('delete',-(old.user_id*{_JOB_EVALUATION_SEARCH_ROWID_BASE}+old.job_id),COALESCE(old.reasons_json,''));
            INSERT INTO user_job_evaluation_reasons_fts(rowid,search_text)
            VALUES(-(new.user_id*{_JOB_EVALUATION_SEARCH_ROWID_BASE}+new.job_id),COALESCE(new.reasons_json,''));
        END;
    """)


def _job_evaluation_reasons_fts_is_ready(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM job_evaluation_reasons_fts_state WHERE id=1"
    ).fetchone()
    return bool(row)


def _build_job_evaluation_reasons_fts_index(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO job_evaluation_reasons_fts(job_evaluation_reasons_fts) VALUES('delete-all')"
    )
    conn.execute("""
        INSERT INTO job_evaluation_reasons_fts(rowid,search_text)
        SELECT job_id,COALESCE(reasons_json,'') FROM job_evaluations
    """)
    conn.execute(
        "INSERT INTO user_job_evaluation_reasons_fts(user_job_evaluation_reasons_fts) VALUES('delete-all')"
    )
    conn.execute(f"""
        INSERT INTO user_job_evaluation_reasons_fts(rowid,search_text)
        SELECT -(user_id*{_JOB_EVALUATION_SEARCH_ROWID_BASE}+job_id),COALESCE(reasons_json,'')
        FROM user_job_evaluations
    """)
    conn.execute(
        "INSERT INTO job_evaluation_reasons_fts_state(id,indexed_at) VALUES(1,?)",
        (iso(now()),),
    )


async def _build_job_search_fts_index_background() -> None:
    try:
        await asyncio.to_thread(build_job_search_fts_index)
    except Exception:
        log.warning("Job search index build failed; feed will use the compatible scan path", exc_info=True)


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connect_sqlite(DB_PATH) as conn:
        hiring_posts.init_db(conn)
        enable_wal(conn)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            source_job_id TEXT NOT NULL,
            company TEXT NOT NULL,
            title TEXT NOT NULL,
            location TEXT NOT NULL,
            url TEXT NOT NULL,
            source_posted_at TEXT,
            posted_precision TEXT NOT NULL DEFAULT 'unknown',
            discovered_at TEXT NOT NULL,
            discovery_latency_seconds INTEGER,
            description TEXT NOT NULL DEFAULT '',
            description_format TEXT NOT NULL DEFAULT 'plain',
            experience_min_years REAL,
            experience_max_years REAL,
            experience_provenance TEXT NOT NULL DEFAULT 'unknown',
            experience_confidence TEXT NOT NULL DEFAULT 'unknown',
            experience_extraction_version INTEGER NOT NULL DEFAULT 1,
            source_details_json TEXT NOT NULL DEFAULT '{}',
            source_initial_baseline INTEGER NOT NULL DEFAULT 0,
            source_owner_user_id INTEGER,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            canonical_opportunity_id INTEGER,
            canonical_match_method TEXT,
            canonical_match_confidence INTEGER,
            UNIQUE(source, source_job_id)
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS job_evaluations (
            job_id INTEGER PRIMARY KEY,
            evaluated_at TEXT NOT NULL,
            config_fingerprint TEXT NOT NULL,
            match INTEGER NOT NULL,
            score INTEGER NOT NULL,
            reasons_json TEXT NOT NULL,
            experience_min_years REAL,
            experience_max_years REAL,
            alertable INTEGER NOT NULL,
            alertability_reasons_json TEXT NOT NULL,
            FOREIGN KEY(job_id) REFERENCES jobs(id)
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS notification_ledger (
            canonical_opportunity_id INTEGER PRIMARY KEY,
            status TEXT NOT NULL,
            candidate_job_id INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            decision_reason_json TEXT NOT NULL DEFAULT '[]',
            baseline_suppressed INTEGER NOT NULL DEFAULT 0,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            next_attempt_at TEXT,
            claimed_at TEXT,
            sent_at TEXT,
            last_error TEXT,
            FOREIGN KEY(canonical_opportunity_id) REFERENCES canonical_opportunities(id)
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS source_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            started_at TEXT NOT NULL,
            finished_at TEXT NOT NULL,
            jobs_seen INTEGER NOT NULL,
            new_jobs INTEGER NOT NULL,
            error TEXT,
            run_id TEXT,
            outcome TEXT,
            duration_seconds REAL,
            error_type TEXT,
            http_status INTEGER,
            retry_after_seconds REAL,
            cooldown_seconds INTEGER,
            rate_limit_detected_at TEXT,
            requests_attempted INTEGER,
            responses_received INTEGER,
            request_exceptions INTEGER,
            http_2xx INTEGER,
            http_3xx INTEGER,
            http_4xx INTEGER,
            http_5xx INTEGER,
            http_429 INTEGER,
            retry_attempts INTEGER,
            request_duration_ms_total REAL,
            request_duration_ms_min REAL,
            request_duration_ms_max REAL,
            request_latency_buckets_json TEXT,
            collector_duration_ms REAL,
            shadow_duration_ms REAL,
            upsert_duration_ms REAL,
            evaluation_duration_ms REAL,
            notification_duration_ms REAL,
            http_status_counts_json TEXT,
            pages_attempted INTEGER,
            pages_succeeded INTEGER,
            pages_failed INTEGER,
            boards_attempted INTEGER,
            boards_succeeded INTEGER,
            boards_failed INTEGER
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS theirstack_webhook_events (
            event_id TEXT PRIMARY KEY,
            provider_job_id TEXT NOT NULL,
            received_at TEXT NOT NULL,
            processed_at TEXT NOT NULL
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS theirstack_api_usage_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            period_start TEXT NOT NULL,
            requested_credits INTEGER NOT NULL,
            charged_credits INTEGER,
            reserved_credits INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL,
            provider_remaining INTEGER,
            response_verified INTEGER NOT NULL DEFAULT 0
        )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_theirstack_api_usage_period ON theirstack_api_usage_ledger(period_start, created_at)")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS theirstack_api_job_queue (
            provider_job_id TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            discovered_at TEXT NOT NULL,
            received_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
        )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_theirstack_api_job_queue_status ON theirstack_api_job_queue(status, received_at)")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS brightdata_linkedin_usage_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            period_start TEXT NOT NULL,
            requested_records INTEGER NOT NULL,
            charged_records INTEGER,
            reserved_records INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL,
            snapshot_id TEXT,
            completed_at TEXT
        )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_brightdata_linkedin_usage_period ON brightdata_linkedin_usage_ledger(period_start, created_at)")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS brightdata_linkedin_job_queue (
            provider_job_id TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            received_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
        )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_brightdata_linkedin_job_queue_status ON brightdata_linkedin_job_queue(status, received_at)")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS brightdata_linkedin_runtime (
            state_key TEXT PRIMARY KEY,
            state_value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS source_feed_state (
            source TEXT PRIMARY KEY,
            feed_updated_at TEXT NOT NULL,
            last_observed_at TEXT NOT NULL,
            feed_age_seconds REAL NOT NULL,
            jobs_count INTEGER NOT NULL,
            payload_sha256 TEXT NOT NULL,
            snapshot_unchanged INTEGER NOT NULL DEFAULT 0
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS employer_companies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company_name TEXT NOT NULL,
            domain TEXT NOT NULL UNIQUE,
            website_url TEXT NOT NULL,
            careers_url TEXT NOT NULL,
            country TEXT,
            discovery_status TEXT NOT NULL DEFAULT 'not_scanned',
            pages_checked INTEGER NOT NULL DEFAULT 0,
            last_discovered_at TEXT,
            error_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS ats_board_registry (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company_id INTEGER NOT NULL,
            provider TEXT NOT NULL,
            board_key TEXT NOT NULL,
            board_url TEXT NOT NULL,
            discovered_from TEXT NOT NULL,
            confidence TEXT NOT NULL DEFAULT 'medium',
            collector_source TEXT,
            collector_available INTEGER NOT NULL DEFAULT 0,
            review_status TEXT NOT NULL DEFAULT 'discovered',
            last_verified_at TEXT,
            last_seen_at TEXT NOT NULL,
            last_error_type TEXT,
            baseline_pending INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(company_id) REFERENCES employer_companies(id),
            UNIQUE(company_id, provider, board_key)
        )
        """)
        _ensure_column(conn, "ats_board_registry", "baseline_pending", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "ats_board_registry", "directory_last_crawled", "TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ats_board_provider ON ats_board_registry(provider, review_status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ats_board_company ON ats_board_registry(company_id, provider)")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS ats_global_discovery_candidates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            provider TEXT NOT NULL,
            board_key TEXT NOT NULL,
            board_url TEXT NOT NULL,
            candidate_host TEXT NOT NULL,
            discovery_method TEXT NOT NULL,
            source_reference TEXT NOT NULL,
            source_captured_at TEXT,
            first_discovered_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            confidence TEXT NOT NULL DEFAULT 'low',
            review_status TEXT NOT NULL DEFAULT 'discovered',
            linked_company_id INTEGER,
            linked_board_registry_id INTEGER,
            last_error_type TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(linked_company_id) REFERENCES employer_companies(id),
            FOREIGN KEY(linked_board_registry_id) REFERENCES ats_board_registry(id),
            UNIQUE(provider, candidate_host, board_key)
        )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_global_candidate_status ON ats_global_discovery_candidates(review_status, last_seen_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_global_candidate_provider ON ats_global_discovery_candidates(provider, review_status)")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS company_watch_manifest_imports (
            manifest_sha256 TEXT PRIMARY KEY,
            source_ref TEXT NOT NULL,
            rows_total INTEGER NOT NULL,
            candidate_staged INTEGER NOT NULL,
            manual_review INTEGER NOT NULL,
            invalid INTEGER NOT NULL,
            candidate_inserted INTEGER NOT NULL,
            candidate_updated INTEGER NOT NULL,
            candidate_preserved_terminal INTEGER NOT NULL,
            imported_at TEXT NOT NULL
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS company_watch_manifest_rows (
            manifest_sha256 TEXT NOT NULL,
            row_number INTEGER NOT NULL,
            company_name TEXT NOT NULL,
            sector TEXT,
            country TEXT,
            careers_url TEXT NOT NULL,
            board_type TEXT,
            scan_mode TEXT,
            scan_enabled INTEGER NOT NULL,
            verification_status TEXT,
            verification_source TEXT,
            verification_note TEXT,
            classification TEXT NOT NULL,
            review_reason TEXT NOT NULL,
            candidate_provider TEXT,
            candidate_board_key TEXT,
            candidate_host TEXT,
            candidate_id INTEGER,
            imported_at TEXT NOT NULL,
            PRIMARY KEY(manifest_sha256, row_number),
            FOREIGN KEY(candidate_id) REFERENCES ats_global_discovery_candidates(id)
        )
        """)
        conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_company_watch_manifest_classification
        ON company_watch_manifest_rows(manifest_sha256, classification, row_number)
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS workday_board_poll_state (
            board_key TEXT PRIMARY KEY,
            next_inventory_offset INTEGER NOT NULL DEFAULT 20,
            last_inventory_attempt_at TEXT,
            last_full_inventory_at TEXT,
            reported_total INTEGER,
            facets_json TEXT NOT NULL DEFAULT '[]',
            inventory_complete INTEGER NOT NULL DEFAULT 0,
            truncated_reason TEXT,
            facet_queue_json TEXT NOT NULL DEFAULT '[]',
            active_facets_json TEXT NOT NULL DEFAULT '{}',
            active_facet_depth INTEGER NOT NULL DEFAULT 0,
            active_facet_query INTEGER NOT NULL DEFAULT 0,
            facet_partition_started INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )
        """)
        _ensure_column(conn, "workday_board_poll_state", "facet_queue_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "workday_board_poll_state", "active_facets_json", "TEXT NOT NULL DEFAULT '{}'")
        _ensure_column(conn, "workday_board_poll_state", "active_facet_depth", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "workday_board_poll_state", "active_facet_query", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "workday_board_poll_state", "facet_partition_started", "INTEGER NOT NULL DEFAULT 0")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS hirebase_usage_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            provider TEXT NOT NULL,
            created_at TEXT NOT NULL,
            period_start TEXT NOT NULL,
            period_end TEXT NOT NULL,
            estimated_jobs INTEGER NOT NULL,
            returned_jobs INTEGER,
            reserved_jobs INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL,
            included_used INTEGER,
            included_remaining INTEGER,
            response_verified INTEGER NOT NULL DEFAULT 0
        )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_hirebase_usage_period ON hirebase_usage_ledger(period_start, created_at, provider)")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS hirebase_provider_state (
            provider TEXT PRIMARY KEY,
            last_polled_at TEXT NOT NULL,
            window_start TEXT NOT NULL,
            next_page INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL
        )
        """)
        _ensure_column(conn, "hirebase_provider_state", "window_start", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "hirebase_provider_state", "next_page", "INTEGER NOT NULL DEFAULT 1")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS canonical_opportunities (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            canonical_url TEXT,
            company_norm TEXT NOT NULL,
            title_norm TEXT NOT NULL,
            location_norm TEXT NOT NULL,
            representative_job_id INTEGER NOT NULL,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            identity_version INTEGER NOT NULL DEFAULT 1
        )
        """)
        _ensure_column(conn, "jobs", "description_format", "TEXT NOT NULL DEFAULT 'plain'")
        _ensure_column(conn, "jobs", "experience_min_years", "REAL")
        _ensure_column(conn, "jobs", "experience_max_years", "REAL")
        _ensure_column(conn, "jobs", "experience_provenance", "TEXT NOT NULL DEFAULT 'unknown'")
        _ensure_column(conn, "jobs", "experience_confidence", "TEXT NOT NULL DEFAULT 'unknown'")
        _ensure_column(conn, "jobs", "experience_extraction_version", "INTEGER NOT NULL DEFAULT 1")
        _ensure_column(conn, "jobs", "source_details_json", "TEXT NOT NULL DEFAULT '{}'")
        _ensure_column(conn, "jobs", "source_initial_baseline", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "jobs", "source_owner_user_id", "INTEGER")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_source_owner_discovered "
            "ON jobs(source_owner_user_id, discovered_at DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_feed_posted "
            "ON jobs(COALESCE(source_posted_at, discovered_at) DESC, id DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_owner_by_id "
            "ON jobs(id, source_owner_user_id)"
        )
        _ensure_column(conn, "jobs", "canonical_opportunity_id", "INTEGER")
        _ensure_column(conn, "jobs", "canonical_match_method", "TEXT")
        _ensure_column(conn, "notification_ledger", "decision_reason_json", "TEXT DEFAULT '[]'")
        _ensure_column(conn, "notification_ledger", "baseline_suppressed", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "notification_ledger", "attempt_count", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "notification_ledger", "next_attempt_at", "TEXT")
        _ensure_column(conn, "notification_ledger", "claimed_at", "TEXT")
        _ensure_column(conn, "jobs", "canonical_match_confidence", "INTEGER")
        _ensure_column(conn, "source_runs", "run_id", "TEXT")
        _ensure_column(conn, "source_runs", "outcome", "TEXT")
        _ensure_column(conn, "source_runs", "duration_seconds", "REAL")
        _ensure_column(conn, "source_runs", "error_type", "TEXT")
        _ensure_column(conn, "source_runs", "http_status", "INTEGER")
        _ensure_column(conn, "source_runs", "retry_after_seconds", "REAL")
        _ensure_column(conn, "source_runs", "cooldown_seconds", "INTEGER")
        _ensure_column(conn, "source_runs", "rate_limit_detected_at", "TEXT")
        _ensure_column(conn, "source_runs", "requests_attempted", "INTEGER")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_source_runs_linkedin_429 "
            "ON source_runs(source, http_status, rate_limit_detected_at)"
        )
        _ensure_column(conn, "source_runs", "responses_received", "INTEGER")
        _ensure_column(conn, "source_runs", "request_exceptions", "INTEGER")
        _ensure_column(conn, "source_runs", "http_2xx", "INTEGER")
        _ensure_column(conn, "source_runs", "http_3xx", "INTEGER")
        _ensure_column(conn, "source_runs", "http_4xx", "INTEGER")
        _ensure_column(conn, "source_runs", "http_5xx", "INTEGER")
        _ensure_column(conn, "source_runs", "http_429", "INTEGER")
        _ensure_column(conn, "source_runs", "retry_attempts", "INTEGER")
        _ensure_column(conn, "source_runs", "request_duration_ms_total", "REAL")
        _ensure_column(conn, "source_runs", "request_duration_ms_min", "REAL")
        _ensure_column(conn, "source_runs", "request_duration_ms_max", "REAL")
        _ensure_column(conn, "source_runs", "request_latency_buckets_json", "TEXT")
        _ensure_column(conn, "source_runs", "collector_duration_ms", "REAL")
        _ensure_column(conn, "source_runs", "shadow_duration_ms", "REAL")
        _ensure_column(conn, "source_runs", "upsert_duration_ms", "REAL")
        _ensure_column(conn, "source_runs", "evaluation_duration_ms", "REAL")
        _ensure_column(conn, "source_runs", "notification_duration_ms", "REAL")
        _ensure_column(conn, "source_runs", "http_status_counts_json", "TEXT")
        _ensure_column(conn, "source_runs", "pages_attempted", "INTEGER")
        _ensure_column(conn, "source_runs", "pages_succeeded", "INTEGER")
        _ensure_column(conn, "source_runs", "pages_failed", "INTEGER")
        _ensure_column(conn, "source_runs", "boards_attempted", "INTEGER")
        _ensure_column(conn, "source_runs", "boards_succeeded", "INTEGER")
        _ensure_column(conn, "source_runs", "boards_failed", "INTEGER")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_canonical ON jobs(canonical_opportunity_id)")
        conn.execute("UPDATE jobs SET discovery_latency_seconds=NULL WHERE discovery_latency_seconds < 0")
        # Repair records written by older builds where source metadata placed
        # the posting after the first time this VM had already discovered it.
        conn.execute("""
            UPDATE jobs
            SET source_posted_at=NULL,
                posted_precision='unknown',
                discovery_latency_seconds=NULL
            WHERE source_posted_at IS NOT NULL
              AND julianday(source_posted_at) IS NOT NULL
              AND julianday(discovered_at) IS NOT NULL
              AND julianday(source_posted_at) > julianday(discovered_at)
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_canonical_lookup ON canonical_opportunities(company_norm, location_norm)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_canonical_url ON canonical_opportunities(canonical_url)")
        _ensure_job_search_fts_schema(conn)
        conn.commit()
    backfill_canonical_opportunities()
    user_applications.reconcile_canonical_ids(DB_PATH)
    backfill_notification_ledger()
    auth.init_auth_schema(DB_PATH)
    user_preferences.init_preferences_schema(DB_PATH)
    candidate_profile.init_schema(DB_PATH)
    telegram_linking.init_schema(DB_PATH)
    google_alerts_gmail.init_schema(DB_PATH)
    user_notifications.init_schema(DB_PATH)
    user_applications.init_schema(DB_PATH)
    profile_taxonomy.init_schema(DB_PATH, _JOB_ROLE_CATEGORIES, resume_parser.SKILLS)
    board_scheduler.init_schema(str(DB_PATH))
    global_ats_discovery.init_schema(str(DB_PATH))
    user_preferences.migrate_first_admin_preferences(DB_PATH, get_config())


# Bump when _experience_provenance_details() parsing rules change. Existing
# rows are migrated with version 1 because their persisted values were produced
# by the current parser before the unchanged-text reuse optimization.
EXPERIENCE_EXTRACTION_VERSION = 6


def upsert_jobs(
    jobs: list[dict[str, Any]],
    config: dict[str, Any] | None = None,
    source_run_started_at: dt.datetime | None = None,
) -> int:
    config = config or get_config()
    source_run_started_at = source_run_started_at or now()
    if len(jobs) > DB_WRITE_BATCH_SIZE:
        return sum(
            upsert_jobs(
                jobs[start:start + DB_WRITE_BATCH_SIZE], config, source_run_started_at
            )
            for start in range(0, len(jobs), DB_WRITE_BATCH_SIZE)
        )

    new_count = 0
    affected_job_ids: list[int] = []
    baseline_cutoff_text = iso(source_run_started_at)
    baseline_pending_by_source: dict[str, bool] = {}

    with db_lock, connect_sqlite(DB_PATH) as conn:
        def mark_initial_baseline(job_id: int, source: str) -> None:
            source_key = source.strip().lower()
            if source_key not in INITIAL_SNAPSHOT_BASELINE_SOURCES:
                return
            if source_key not in baseline_pending_by_source:
                prior_success = conn.execute(
                    "SELECT 1 FROM source_runs WHERE source=? AND outcome='success' LIMIT 1",
                    (source_key,),
                ).fetchone()
                baseline_pending_by_source[source_key] = prior_success is None
            if not baseline_pending_by_source[source_key]:
                return

            first_seen = conn.execute(
                "SELECT first_seen_at FROM jobs WHERE id=?",
                (int(job_id),),
            ).fetchone()
            first_seen_at = parse_relative(first_seen[0]) if first_seen else None
            cutoff_at = parse_relative(baseline_cutoff_text)
            if first_seen_at and cutoff_at and first_seen_at >= cutoff_at:
                conn.execute(
                    "UPDATE jobs SET source_initial_baseline=1 WHERE id=?",
                    (int(job_id),),
                )

        for incoming_index, incoming in enumerate(jobs, start=1):
            j = dict(incoming)
            incoming_description = str(j.get("description") or "")
            incoming_description_format = (
                "markdown"
                if str(j.get("description_format") or "plain").lower() == "markdown"
                else "plain"
            )
            source_details = j.get("source_details")
            source_details_json = json.dumps(
                source_details if isinstance(source_details, dict) else {},
                ensure_ascii=False,
                sort_keys=True,
            )
            observed_at = parse_relative(j.get("discovered_at"))
            last_seen_at = parse_relative(j.get("last_seen_at")) or observed_at
            if (
                last_seen_at
                and observed_at
                and last_seen_at < observed_at
            ):
                last_seen_at = observed_at
            last_seen_value = iso(last_seen_at) or j["discovered_at"]
            incoming_posted_at = parse_relative(j.get("source_posted_at"))
            if observed_at and incoming_posted_at and incoming_posted_at > observed_at:
                j["source_posted_at"] = None
                j["posted_precision"] = "unknown"
                j["discovery_latency_seconds"] = None

            existing = conn.execute(
                """SELECT
                       id, canonical_opportunity_id, discovered_at,
                       source_posted_at, posted_precision, description,
                       description_format, experience_min_years,
                       experience_max_years, experience_provenance,
                       experience_confidence, title, experience_extraction_version,
                       source_owner_user_id, location, source_details_json
                   FROM jobs
                   WHERE source=? AND source_job_id=?""",
                (j["source"], j["source_job_id"]),
            ).fetchone()
            if existing:
                public_board_job = j["source"] in public_job_boards.LABELS
                previous_details = _job_source_details({"source_details_json": existing[15]})
                incoming_details = _job_source_details(j)
                existing_description = str(existing[5] or "")
                existing_format = str(existing[6] or "plain")
                existing_quality = assess_job_description(
                    existing_description,
                    title=str(existing[11] or ""),
                    company=str(j.get("company") or ""),
                    source_details=previous_details,
                )
                incoming_quality = assess_job_description(
                    incoming_description,
                    title=str(j.get("title") or ""),
                    company=str(j.get("company") or ""),
                    source_details=incoming_details,
                )
                quality_rank = {"missing": 0, "preview": 1, "complete": 2}
                update_description = (
                    quality_rank[incoming_quality["status"]] > quality_rank[existing_quality["status"]]
                    or (
                        quality_rank[incoming_quality["status"]] == quality_rank[existing_quality["status"]]
                        and len(incoming_description) > len(existing_description)
                        and not (
                            existing_format == "markdown"
                            and incoming_description_format != "markdown"
                        )
                    )
                )
                # A provider's lightweight poll often contains only a card
                # teaser. Keep the previous body and metadata unless the new
                # observation has stronger description evidence.
                if not update_description:
                    incoming_description = existing_description
                    incoming_description_format = existing_format
                    j["description"] = existing_description
                    j["description_format"] = existing_format

                merged_details = {**previous_details, **incoming_details}
                excerpt_flag = (
                    incoming_details.get("description_is_excerpt")
                    if update_description and "description_is_excerpt" in incoming_details
                    else previous_details.get("description_is_excerpt")
                )
                if excerpt_flag is None:
                    merged_details.pop("description_is_excerpt", None)
                else:
                    merged_details["description_is_excerpt"] = excerpt_flag
                complete_flag = (
                    incoming_details.get("description_complete")
                    if update_description and "description_complete" in incoming_details
                    else previous_details.get("description_complete")
                )
                if complete_flag is None:
                    merged_details.pop("description_complete", None)
                else:
                    merged_details["description_complete"] = complete_flag

                # Instahyre detail pages are explicitly verified; a later
                # listing-only observation must not erase that verified body.
                if j["source"] == "instahyre" and previous_details.get("instahyre_detail_verified") and not incoming_details.get("instahyre_detail_verified"):
                    merged_details["instahyre_detail_verified"] = True
                    incoming_description = j["description"] = existing_description
                    incoming_description_format = j["description_format"] = existing_format
                    update_description = False

                selected_description = incoming_description if update_description else existing_description
                selected_details = merged_details
                selected_quality = assess_job_description(
                    selected_description,
                    title=str(j.get("title") or existing[11] or ""),
                    company=str(j.get("company") or ""),
                    source_details=selected_details,
                )
                selected_details["description_quality"] = selected_quality["status"]
                selected_details["description_quality_reason"] = selected_quality["reason"]
                selected_details["description_word_count"] = selected_quality["word_count"]
                j["source_details"] = selected_details
                source_details_json = json.dumps(selected_details, ensure_ascii=False, sort_keys=True)
                has_structured_details = bool(previous_details or incoming_details)
                incoming_owner_id = j.get("source_owner_user_id")
                existing_owner_id = existing[13]
                if existing_owner_id != incoming_owner_id:
                    raise ValueError("A job observation cannot change source ownership.")
                try:
                    previous_source_details = json.loads(existing[15] or "{}")
                except (TypeError, json.JSONDecodeError):
                    previous_source_details = {}
                if not isinstance(previous_source_details, dict):
                    previous_source_details = {}
                incoming_source_details = source_details if isinstance(source_details, dict) else {}
                merged_source_details = dict(previous_source_details)
                merged_source_details.update({
                    key: value for key, value in incoming_source_details.items()
                    if value is not None and value != "" and value != [] and value != {}
                })
                source_details = merge_description_skills(
                    merged_source_details, incoming_description,
                )
                j["source_details"] = source_details
                source_details_json = json.dumps(
                    source_details, ensure_ascii=False, sort_keys=True,
                )
                # Re-polls commonly return the same long job description. The
                # experience parser is regex-heavy, so re-running it for every
                # unchanged observation wastes CPU without changing the stored
                # result. Reuse the persisted extraction when both title and
                # description inputs are identical. A fresh verified Gemini
                # result is still evaluated even when the text is unchanged.
                extraction_version_changed = int(existing[12] or 0) != EXPERIENCE_EXTRACTION_VERSION
                experience_inputs_unchanged = (
                    incoming_description == str(existing[5] or "")
                    and incoming_description_format == str(existing[6] or "plain")
                    and str(j.get("title") or "") == str(existing[11] or "")
                    and int(existing[12] or 0) == EXPERIENCE_EXTRACTION_VERSION
                    and j.get("jd_experience_source") != "gemini_verified"
                    and (not has_structured_details or source_details_json == existing[15])
                )
                if (
                    experience_inputs_unchanged
                    and existing[1]
                    and j["source_posted_at"] == existing[3]
                    and j["posted_precision"] == existing[4]
                    and (not public_board_job or not j.get("location") or j["location"] == existing[14])
                    and (source_details_json == "{}" or source_details_json == existing[15])
                ):
                    conn.execute(
                        "UPDATE jobs SET last_seen_at=? WHERE id=? AND julianday(?) > julianday(last_seen_at)",
                        (last_seen_value, existing[0], last_seen_value),
                    )
                    mark_initial_baseline(int(existing[0]), str(j["source"]))
                    continue
                if experience_inputs_unchanged:
                    experience_details = {
                        "min_years": existing[7],
                        "max_years": existing[8],
                        "provenance": existing[9] or "unknown",
                        "confidence": existing[10] or "unknown",
                    }
                else:
                    experience_details = _experience_provenance_details(j)
                j["experience_min_years"] = experience_details["min_years"]
                j["experience_max_years"] = experience_details["max_years"]
                j["experience_provenance"] = experience_details["provenance"]
                j["experience_confidence"] = experience_details["confidence"]

                experience_rank = {
                    "unknown": 0,
                    "inferred": 1,
                    "description": 2,
                    "employer_stated": 3,
                }
                if j["source"] == "instahyre":
                    experience_rank.update(employer_stated=2, description=3)
                confidence_rank = {
                    "unknown": 0,
                    "low": 1,
                    "medium": 2,
                    "high": 3,
                }
                existing_experience_rank = (
                    experience_rank.get(str(existing[9] or "unknown"), 0),
                    confidence_rank.get(str(existing[10] or "unknown"), 0),
                )
                incoming_experience_rank = (
                    experience_rank.get(str(j["experience_provenance"]), 0),
                    confidence_rank.get(str(j["experience_confidence"]), 0),
                )
                if incoming_experience_rank < existing_experience_rank and not extraction_version_changed:
                    j["experience_min_years"] = existing[7]
                    j["experience_max_years"] = existing[8]
                    j["experience_provenance"] = existing[9]
                    j["experience_confidence"] = existing[10]
                if (
                    not extraction_version_changed
                    and (j["source"] != "instahyre" or j["experience_provenance"] not in {"description", "employer_stated"})
                ):
                    if j["experience_min_years"] is None:
                        j["experience_min_years"] = existing[7]
                    if j["experience_max_years"] is None:
                        j["experience_max_years"] = existing[8]

                posted_at_for_update = j["source_posted_at"]
                precision_for_update = j["posted_precision"]
                first_discovered_at = parse_relative(existing[2])
                incoming_posted_at = parse_relative(posted_at_for_update)
                if (
                    incoming_posted_at
                    and first_discovered_at
                    and incoming_posted_at > first_discovered_at
                ):
                    # Never backfill a moving relative label ("just now", "1 min ago")
                    # with a timestamp that contradicts the job's original discovery.
                    posted_at_for_update = None
                    precision_for_update = "unknown"

                replace_stale_linkedin_error = (
                    j["source"] == "linkedin"
                    and _linkedin_rate_limit_description_placeholder(str(existing[5] or ""))
                    and str((j.get("source_details") or {}).get("linkedin_detail_fetch_status") or "") == "fetched"
                )
                incoming_location = j.get("location") if (
                    public_board_job or j["source"] == "hackernews"
                ) else None
                next_precision = existing[4]
                if precision_for_update == "minute" or (
                    public_board_job
                    and precision_for_update == "date"
                    and next_precision == "unknown"
                ):
                    next_precision = precision_for_update

                conn.execute("""
                    UPDATE jobs SET
                    last_seen_at=CASE
                        WHEN julianday(?) > julianday(last_seen_at) THEN ?
                        ELSE last_seen_at
                    END,
                    source_posted_at=COALESCE(?, source_posted_at),
                    posted_precision=?,
                    description=CASE
                        WHEN ?=1 OR ?='markdown' OR (description_format!='markdown' AND length(?) > length(description)) THEN ?
                        ELSE description
                    END,
                    description_format=CASE
                        WHEN ?=1 OR ?='markdown' OR (description_format!='markdown' AND length(?) > length(description)) THEN ?
                        ELSE description_format
                    END,
                    experience_min_years=?,
                    experience_max_years=?,
                    experience_provenance=CASE
                        WHEN ?!='unknown' THEN ?
                        ELSE experience_provenance
                    END,
                    experience_confidence=CASE
                        WHEN ?!='unknown' THEN ?
                        ELSE experience_confidence
                    END,
                    experience_extraction_version=?,
                    location=COALESCE(?,location),
                    source_details_json=CASE
                        WHEN ? <> '{}' THEN ?
                        ELSE source_details_json
                    END,
                    source_owner_user_id=COALESCE(?,source_owner_user_id)
                    WHERE id=?
                """, (
                    iso(last_seen_at) or j["discovered_at"],
                    iso(last_seen_at) or j["discovered_at"],
                    posted_at_for_update, precision_for_update,
                    int(replace_stale_linkedin_error),
                    incoming_description_format, incoming_description, incoming_description,
                    int(replace_stale_linkedin_error),
                    incoming_description_format, incoming_description, incoming_description_format,
                    j["experience_min_years"], j["experience_max_years"],
                    j["experience_provenance"], j["experience_provenance"],
                    j["experience_confidence"], j["experience_confidence"],
                    EXPERIENCE_EXTRACTION_VERSION,
                    incoming_location or None,
                    source_details_json, source_details_json,
                    j.get("source_owner_user_id"), existing[0],
                ))

                newly_canonicalized = not existing[1]
                if newly_canonicalized:
                    _assign_canonical(conn, int(existing[0]))
                mark_initial_baseline(int(existing[0]), str(j["source"]))

                next_description = (
                    incoming_description if update_description else existing_description
                )
                next_format = (
                    incoming_description_format if update_description else existing_format
                )
                next_posted_at = posted_at_for_update or existing[3]
                experience_inputs_changed = (
                    j["experience_min_years"] != existing[7]
                    or j["experience_max_years"] != existing[8]
                    or j["experience_provenance"] != existing[9]
                    or j["experience_confidence"] != existing[10]
                    or int(existing[12] or 0) != EXPERIENCE_EXTRACTION_VERSION
                )
                evaluation_inputs_changed = (
                    next_description != existing_description
                    or next_format != existing_format
                    or next_posted_at != existing[3]
                    or next_precision != existing[4]
                    or experience_inputs_changed
                    or (incoming_location and incoming_location != existing[14])
                    or (has_structured_details and source_details_json != existing[15])
                )
                if evaluation_inputs_changed and j.get("source_owner_user_id") is None:
                    _persist_job_evaluation(conn, int(existing[0]), config)
                if evaluation_inputs_changed or newly_canonicalized:
                    affected_job_ids.append(int(existing[0]))
            else:
                if j.get("needs_jd_enrichment"):
                    j = enrich_linkedin_job(j)

                # LinkedIn enrichment may replace the original search snippet
                # with a full JD; persist the post-enrichment values.
                incoming_description = str(j.get("description") or "")
                experience_details = _experience_provenance_details(j)
                j["experience_min_years"] = experience_details["min_years"]
                j["experience_max_years"] = experience_details["max_years"]
                j["experience_provenance"] = experience_details["provenance"]
                j["experience_confidence"] = experience_details["confidence"]
                incoming_description_format = (
                    "markdown"
                    if str(j.get("description_format") or "plain").lower() == "markdown"
                    else "plain"
                )
                source_details = j.get("source_details")
                source_details = merge_description_skills(
                    source_details if isinstance(source_details, dict) else {},
                    incoming_description,
                )
                j["source_details"] = source_details
                source_details_json = json.dumps(
                    source_details,
                    ensure_ascii=False,
                    sort_keys=True,
                )

                cur = conn.execute("""
                    INSERT INTO jobs (
                        source, source_job_id, company, title, location, url,
                        source_posted_at, posted_precision, discovered_at,
                        discovery_latency_seconds, description, description_format,
                        experience_min_years, experience_max_years, experience_provenance,
                        experience_confidence, experience_extraction_version,
                        source_details_json, first_seen_at, last_seen_at, source_initial_baseline,
                        source_owner_user_id
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)
                """, (
                    j["source"], j["source_job_id"], j["company"], j["title"],
                    j["location"], j["url"], j["source_posted_at"],
                    j["posted_precision"], j["discovered_at"],
                    j["discovery_latency_seconds"], incoming_description,
                    incoming_description_format, j["experience_min_years"],
                    j["experience_max_years"], j["experience_provenance"],
                    j["experience_confidence"], EXPERIENCE_EXTRACTION_VERSION,
                    source_details_json, j["discovered_at"], iso(last_seen_at) or j["discovered_at"],
                    j.get("source_owner_user_id"),
                ))
                _assign_canonical(conn, int(cur.lastrowid))
                mark_initial_baseline(int(cur.lastrowid), str(j["source"]))
                if j.get("source_owner_user_id") is None:
                    _persist_job_evaluation(conn, int(cur.lastrowid), config)
                affected_job_ids.append(int(cur.lastrowid))
                new_count += 1
            # Collector payloads can contain hundreds of jobs. Commit each
            # small idempotent slice so auth and interactive API writes can
            # acquire SQLite's single writer slot between slices.
            if incoming_index % DB_WRITE_BATCH_SIZE == 0:
                conn.commit()
        conn.commit()
    # Shared ingestion evaluates only the touched jobs for every configured user.
    if affected_job_ids:
        refresh_configured_user_evaluations(affected_job_ids)
    return new_count

def record_google_alert_posting(
    owner_user_id: int,
    posting: dict[str, Any],
    *,
    history_backfill: bool,
) -> int:
    """Attach a freshly verified public posting to the owner's Gmail observation."""
    if not isinstance(posting, dict):
        raise ValueError("Verified job data is required.")
    canonical_url = canonicalize_url(str(posting.get("canonical_url") or posting.get("url") or ""))
    title = str(posting.get("title") or "").strip()
    company = str(posting.get("company") or "").strip()
    if not canonical_url or not title or not company:
        raise ValueError("Public JobPosting evidence is incomplete.")

    # Prefer an existing globally public canonical opportunity. A Gmail-only
    # observation must not create a duplicate public job row for the same URL.
    with connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        public = conn.execute(
            """SELECT j.id,j.canonical_opportunity_id
               FROM canonical_opportunities co
               JOIN jobs j ON j.canonical_opportunity_id=co.id
               WHERE co.canonical_url=? AND j.source_owner_user_id IS NULL
               ORDER BY CASE WHEN j.id=co.representative_job_id THEN 0 ELSE 1 END,
                        j.discovered_at DESC,j.id DESC
               LIMIT 1""",
            (canonical_url,),
        ).fetchone()

    if public is not None:
        job_id = int(public["id"])
        canonical_id = int(public["canonical_opportunity_id"])
    else:
        source_job_id = hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()
        normalized = normalize_job(
            source="google_alerts_gmail",
            source_id=source_job_id,
            company=company,
            title=title,
            location=str(posting.get("location") or "Not specified"),
            url=canonical_url,
            posted_at=parse_relative(posting.get("source_posted_at")),
            posted_precision=str(posting.get("posted_precision") or "unknown"),
            description=str(posting.get("description") or ""),
            description_format="plain",
            source_details={
                "verification_basis": "public_jsonld_jobposting",
                "verified_at": str(posting.get("verified_at") or iso(now())),
                "source_domain": str(posting.get("source_domain") or ""),
            },
        )
        normalized["source_owner_user_id"] = int(owner_user_id)
        upsert_jobs([normalized])
        with connect_sqlite(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                """SELECT id,canonical_opportunity_id
                   FROM jobs
                   WHERE source='google_alerts_gmail' AND source_job_id=?
                     AND source_owner_user_id=?""",
                (source_job_id, int(owner_user_id)),
            ).fetchone()
        if row is None or row["canonical_opportunity_id"] is None:
            raise RuntimeError("Verified Gmail observation was not persisted.")
        job_id = int(row["id"])
        canonical_id = int(row["canonical_opportunity_id"])

    stamp = iso(now())
    with db_lock, connect_sqlite(DB_PATH) as conn:
        conn.execute(
            """INSERT INTO google_alerts_gmail_opportunities(
                 user_id,canonical_opportunity_id,candidate_job_id,history_backfill,
                 first_observed_at,last_observed_at
               ) VALUES(?,?,?,?,?,?)
               ON CONFLICT(user_id,canonical_opportunity_id) DO UPDATE SET
                 candidate_job_id=excluded.candidate_job_id,
                 history_backfill=MAX(
                   google_alerts_gmail_opportunities.history_backfill,
                   excluded.history_backfill
                 ),
                 last_observed_at=excluded.last_observed_at""",
            (
                int(owner_user_id), canonical_id, job_id, int(bool(history_backfill)),
                stamp, stamp,
            ),
        )

    preferences = user_preferences.get_user_preferences(DB_PATH, int(owner_user_id))
    if preferences.get("onboarding_complete"):
        refresh_user_job_evaluations(int(owner_user_id), preferences, [job_id])
    return job_id


def _process_google_alert_candidate(
    owner_user_id: int,
    alert_result: Any,
    history_backfill: bool,
) -> None:
    """Verify the public destination and persist only public page fields."""
    try:
        posting = google_alerts_job_verifier.verify_public_job_posting(
            str(getattr(alert_result, "destination_url", "") or "")
        )
    except google_alerts_job_verifier.PublicJobVerificationError as exc:
        log.info("Google Alerts candidate skipped verification_code=%s", exc.code)
        return
    record_google_alert_posting(
        int(owner_user_id), posting, history_backfill=bool(history_backfill)
    )


async def google_alerts_gmail_worker() -> None:
    """Owner-only Gmail worker; polling sleeps at its configured cadence."""
    while not stop_event.is_set():
        gmail_config = None
        wait_seconds = 30
        try:
            gmail_config = google_alerts_gmail.load_config()
            if (
                gmail_config is not None
                and gmail_config.live_access_enabled
                and google_alerts_gmail.has_credentials(DB_PATH)
            ):
                result = await asyncio.to_thread(
                    google_alerts_gmail.run_sync_cycle,
                    DB_PATH,
                    gmail_config,
                    _process_google_alert_candidate,
                )
                if result.get("messages", {}).get("processed"):
                    log.info(
                        "Google Alerts sync: mode=%s stage=%s processed=%s skipped=%s",
                        result.get("sync_mode"), result.get("stage"),
                        result["messages"].get("processed", 0),
                        result["messages"].get("skipped", 0),
                    )
                if gmail_config.sync_mode == "polling" and result.get("stage") == "complete":
                    sync_counts = (result.get("sync") or {}).get("message_counts") or {}
                    pending_messages = sum(int(sync_counts.get(status, 0)) for status in ("queued", "processing", "retry"))
                    incremental_pending = result.get("staging", {}).get("incremental_complete") is False
                    if not pending_messages and not incremental_pending:
                        wait_seconds = gmail_config.poll_interval_seconds
        except google_alerts_gmail.GoogleAlertsGmailError as exc:
            if exc.status_code == 401 and gmail_config is not None:
                google_alerts_gmail.clear_access_token_cache(DB_PATH, gmail_config.owner_user_id)
            log.warning("Google Alerts worker stopped cycle error_code=%s", exc.code)
        except Exception as exc:
            log.error("Google Alerts worker failed error_type=%s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=wait_seconds)
        except asyncio.TimeoutError:
            pass


# Increment whenever deterministic matching/alertability rules change so
# persisted evaluations are invalidated and recomputed under the new rules.
MATCHER_RULES_VERSION = 8


def _config_fingerprint(config: dict[str, Any]) -> str:
    # Board-scoped scheduler runs pass a copy of the runtime configuration
    # with only one ATS board enabled. Poll cadence, source flags and board
    # lists do not affect match_details() or alertability_details(); including
    # them here makes every board poll invalidate the entire job inventory.
    # Keep this allowlist aligned with the configuration read by those two
    # evaluation functions. Bump MATCHER_RULES_VERSION when their logic changes.
    evaluation_config = {
        key: config.get(key)
        for key in (
            "target_roles",
            "skills",
            "locations",
            "work_mode_locations",
            "title_exclude",
            "excluded_role_terms",
            "remote_only",
            "remote_worldwide",
            "work_modes",
            "candidate_experience_years",
            "min_experience_years",
            "max_experience_years",
            "match_threshold",
            "notifications_enabled",
        )
    }
    payload = {
        "config": evaluation_config,
        "matcher_rules_version": MATCHER_RULES_VERSION,
    }
    serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


def _persist_job_evaluation(
    conn: sqlite3.Connection,
    job_id: int,
    config: dict[str, Any],
) -> dict[str, Any]:
    job = _job_for_canonical(conn, job_id)
    if not job:
        raise ValueError(f"Job {job_id} does not exist")

    details = match_details(job, config)
    alertability = alertability_details(job, details, config)
    evaluated_at = iso(now())
    fingerprint = _config_fingerprint(config)

    conn.execute("""
        INSERT INTO job_evaluations (
            job_id, evaluated_at, config_fingerprint, match, score,
            reasons_json, experience_min_years, experience_max_years,
            alertable, alertability_reasons_json
        ) VALUES (?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(job_id) DO UPDATE SET
            evaluated_at=excluded.evaluated_at,
            config_fingerprint=excluded.config_fingerprint,
            match=excluded.match,
            score=excluded.score,
            reasons_json=excluded.reasons_json,
            experience_min_years=excluded.experience_min_years,
            experience_max_years=excluded.experience_max_years,
            alertable=excluded.alertable,
            alertability_reasons_json=excluded.alertability_reasons_json
    """, (
        job_id,
        evaluated_at,
        fingerprint,
        int(details["match"]),
        int(details["score"]),
        json.dumps(details["reasons"], ensure_ascii=False),
        details["experience_min_years"],
        details["experience_max_years"],
        int(alertability["alertable"]),
        json.dumps(alertability["reasons"], ensure_ascii=False),
    ))
    return {
        "match": details["match"],
        "score": details["score"],
        "reasons": details["reasons"],
        "experience_min_years": details["experience_min_years"],
        "experience_max_years": details["experience_max_years"],
        "alertable": alertability["alertable"],
        "alertability_reasons": alertability["reasons"],
        "evaluated_at": evaluated_at,
        "config_fingerprint": fingerprint,
    }


def _ensure_notification_state(
    conn: sqlite3.Connection,
    canonical_opportunity_id: int,
    initial_status: str = "pending",
) -> None:
    timestamp = iso(now())
    conn.execute("""
        INSERT INTO notification_ledger (
            canonical_opportunity_id, status, created_at, updated_at
        ) VALUES (?,?,?,?)
        ON CONFLICT(canonical_opportunity_id) DO NOTHING
    """, (canonical_opportunity_id, initial_status, timestamp, timestamp))


def backfill_job_evaluations(config: dict[str, Any] | None = None) -> int:
    config = config or get_config()
    count = 0
    with db_lock, connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("""
            SELECT j.id
            FROM jobs j
            LEFT JOIN job_evaluations e ON e.job_id = j.id
            WHERE e.job_id IS NULL
              AND j.source_owner_user_id IS NULL
            ORDER BY j.first_seen_at ASC, j.id ASC
        """).fetchall()
        for row in rows:
            _persist_job_evaluation(conn, int(row["id"]), config)
            count += 1
        conn.commit()
    return count


def refresh_job_evaluations(config: dict[str, Any] | None = None) -> int:
    config = config or get_config()
    fingerprint = _config_fingerprint(config)
    count = 0
    with db_lock, connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("""
            SELECT j.id
            FROM jobs j
            LEFT JOIN job_evaluations e ON e.job_id = j.id
            WHERE (e.job_id IS NULL OR e.config_fingerprint != ?)
              AND j.source_owner_user_id IS NULL
            ORDER BY j.first_seen_at ASC, j.id ASC
        """, (fingerprint,)).fetchall()
        for row in rows:
            _persist_job_evaluation(conn, int(row["id"]), config)
            count += 1
        conn.commit()
    return count


def _persist_user_job_evaluation(
    conn: sqlite3.Connection,
    user_id: int,
    job_id: int,
    preferences: dict[str, Any],
) -> dict[str, Any]:
    preferences = _with_user_role_title_context(user_id, preferences)
    job = _job_for_canonical(conn, job_id)
    if not job:
        raise ValueError(f"Job {job_id} does not exist")
    details = match_details(job, preferences)
    evaluated_at = iso(now())
    fingerprint = user_preferences.preferences_fingerprint(
        preferences, MATCHER_RULES_VERSION
    )
    # Opt-in and destination checks remain in user_notifications. Persist the
    # source-evidence gate separately so partial listings cannot enter a
    # member's notification queue.
    notification_quality = _notification_evidence_details(job, details, preferences)
    alertability_reasons = notification_quality["reasons"]
    conn.execute(
        """INSERT INTO user_job_evaluations (
               user_id, job_id, preference_fingerprint, evaluated_at, match, score,
               reasons_json, experience_min_years, experience_max_years,
               alertable, alertability_reasons_json, relevant, relevance_reasons_json
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(user_id, job_id) DO UPDATE SET
               preference_fingerprint=excluded.preference_fingerprint,
               evaluated_at=excluded.evaluated_at,
               match=excluded.match,
               score=excluded.score,
               reasons_json=excluded.reasons_json,
               experience_min_years=excluded.experience_min_years,
               experience_max_years=excluded.experience_max_years,
               alertable=excluded.alertable,
               alertability_reasons_json=excluded.alertability_reasons_json,
               relevant=excluded.relevant,
               relevance_reasons_json=excluded.relevance_reasons_json""",
        (
            user_id, job_id, fingerprint, evaluated_at, int(details["match"]),
            int(details["score"]), json.dumps(details["reasons"], ensure_ascii=False),
            details["experience_min_years"], details["experience_max_years"],
            int(notification_quality["alertable"]),
            json.dumps(alertability_reasons),
            int(details["relevant"]),
            json.dumps(details["relevance_reasons"], ensure_ascii=False),
        ),
    )
    return {
        **details,
        "alertable": notification_quality["alertable"],
        "alertability_reasons": alertability_reasons,
        "evaluated_at": evaluated_at,
        "preference_fingerprint": fingerprint,
    }


def _with_user_role_title_context(
    user_id: int,
    preferences: dict[str, Any],
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    if "_personal_role_title_aliases" in preferences:
        return preferences
    database_path = db_path or DB_PATH
    try:
        categories = _supported_feed_role_categories()
        mappings = profile_taxonomy.list_enabled_role_title_mappings(database_path)
        role_signal_context = profile_taxonomy.list_enabled_role_category_signal_context(database_path)
        personal_aliases = profile_taxonomy.list_user_role_title_suggestions(database_path, user_id)
    except sqlite3.Error:
        categories = list(_JOB_ROLE_CATEGORIES)
        mappings = []
        role_signal_context = {"signals": [], "overrides": []}
        personal_aliases = []
    compiled_role_patterns = _feed_role_category_context(
        categories, mappings, role_signal_context["signals"], role_signal_context["overrides"],
    )
    return {
        **preferences,
        "_role_categories": categories,
        "_role_title_mappings": mappings,
        "_role_category_signals": role_signal_context["signals"],
        "_role_category_overrides": role_signal_context["overrides"],
        "_role_category_patterns": compiled_role_patterns,
        "_personal_role_title_aliases": personal_aliases,
    }


def refresh_user_job_evaluations(
    user_id: int,
    preferences: dict[str, Any],
    job_ids: list[int] | None = None,
    db_path: str | Path | None = None,
) -> int:
    database_path = db_path or DB_PATH
    preferences = _with_user_role_title_context(user_id, preferences, database_path)
    if not user_preferences.preferences_complete(preferences):
        return 0
    if job_ids and len(job_ids) > DB_WRITE_BATCH_SIZE:
        return sum(
            refresh_user_job_evaluations(
                user_id, preferences,
                job_ids[start:start + DB_WRITE_BATCH_SIZE], database_path,
            )
            for start in range(0, len(job_ids), DB_WRITE_BATCH_SIZE)
        )
    with connect_sqlite(database_path) as conn:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
    if not {"jobs", "user_job_evaluations"}.issubset(tables):
        return 0
    fingerprint = user_preferences.preferences_fingerprint(
        preferences, MATCHER_RULES_VERSION
    )
    if job_ids is None:
        with connect_sqlite(database_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """SELECT j.id
                   FROM jobs j
                   LEFT JOIN user_job_evaluations e
                     ON e.job_id=j.id AND e.user_id=?
                   WHERE (j.source_owner_user_id IS NULL OR j.source_owner_user_id=?)
                     AND (e.job_id IS NULL OR e.preference_fingerprint != ?)
                   ORDER BY COALESCE(j.discovered_at, j.first_seen_at) DESC, j.id DESC""",
                (int(user_id), int(user_id), fingerprint),
            ).fetchall()
        pending_job_ids = [int(row["id"]) for row in rows]
        changed = 0
        # Keep each SQLite write transaction short so auth and other users'
        # feed requests are not held behind one large evaluation batch.
        for start in range(0, len(pending_job_ids), DB_WRITE_BATCH_SIZE):
            changed += refresh_user_job_evaluations(
                user_id, preferences,
                pending_job_ids[start:start + DB_WRITE_BATCH_SIZE], database_path,
            )
        with db_lock, connect_sqlite(database_path) as conn:
            marker_table_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                ("user_job_evaluation_initializations",),
            ).fetchone()
            if marker_table_exists:
                conn.execute(
                    """INSERT INTO user_job_evaluation_initializations
                           (user_id, preference_fingerprint, initialized_at)
                       VALUES (?, ?, ?)
                       ON CONFLICT(user_id) DO UPDATE SET
                           preference_fingerprint=excluded.preference_fingerprint,
                           initialized_at=excluded.initialized_at""",
                    (int(user_id), fingerprint, iso(now())),
                )
                conn.commit()
        return changed

    changed = 0
    with db_lock, connect_sqlite(database_path) as conn:
        conn.row_factory = sqlite3.Row
        sql = """SELECT j.id
                 FROM jobs j
                 LEFT JOIN user_job_evaluations e
                   ON e.job_id=j.id AND e.user_id=?
                 WHERE (j.source_owner_user_id IS NULL OR j.source_owner_user_id=?)"""
        params: list[Any] = [int(user_id), int(user_id)]
        if job_ids:
            placeholders = ",".join("?" for _ in job_ids)
            sql += f" AND j.id IN ({placeholders})"
            params.extend(int(job_id) for job_id in job_ids)
        else:
            sql += " AND (e.job_id IS NULL OR e.preference_fingerprint != ?)"
            params.append(fingerprint)
        sql += " ORDER BY COALESCE(j.discovered_at, j.first_seen_at) DESC, j.id DESC"
        rows = conn.execute(sql, params).fetchall()
        for row in rows:
            _persist_user_job_evaluation(
                conn, int(user_id), int(row["id"]), preferences
            )
            changed += 1
        conn.commit()
    return changed


def _user_job_evaluation_initialization_fingerprint(
    user_id: int, db_path: str | Path | None = None
) -> str | None:
    with connect_sqlite(db_path or DB_PATH) as conn:
        marker_table_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            ("user_job_evaluation_initializations",),
        ).fetchone()
        if not marker_table_exists:
            return None
        initialized = conn.execute(
            "SELECT preference_fingerprint FROM user_job_evaluation_initializations WHERE user_id=?",
            (int(user_id),),
        ).fetchone()
    return str(initialized[0]) if initialized else None


def ensure_user_job_evaluations_initialized(
    user_id: int,
    preferences: dict[str, Any],
    db_path: str | Path | None = None,
) -> int:
    database_path = db_path or DB_PATH
    if not user_preferences.preferences_complete(preferences):
        return 0
    preferences = _with_user_role_title_context(user_id, preferences, database_path)
    fingerprint = user_preferences.preferences_fingerprint(
        preferences, MATCHER_RULES_VERSION
    )
    if _user_job_evaluation_initialization_fingerprint(user_id, database_path) == fingerprint:
        return 0
    return refresh_user_job_evaluations(user_id, preferences, db_path=database_path)


_USER_EVALUATION_INIT_LOCK = threading.Lock()
_USER_EVALUATION_INIT_PENDING: set[tuple[str, int]] = set()
_USER_EVALUATION_INIT_QUEUE: deque[tuple[int, dict[str, Any], str | Path]] = deque()
_USER_EVALUATION_INIT_WORKER: threading.Thread | None = None


def _user_evaluation_init_key(user_id: int, db_path: str | Path | None = None) -> tuple[str, int]:
    return (str(Path(db_path or DB_PATH).resolve()), int(user_id))


def _run_user_job_evaluation_initialization(
    user_id: int, preferences: dict[str, Any], db_path: str | Path
) -> None:
    try:
        ensure_user_job_evaluations_initialized(user_id, preferences, db_path)
    except Exception:
        log.exception("User job evaluation initialization failed user_id=%s", user_id)
    finally:
        with _USER_EVALUATION_INIT_LOCK:
            _USER_EVALUATION_INIT_PENDING.discard(_user_evaluation_init_key(user_id, db_path))


def _drain_user_job_evaluation_initialization_queue() -> None:
    global _USER_EVALUATION_INIT_WORKER
    while True:
        with _USER_EVALUATION_INIT_LOCK:
            if not _USER_EVALUATION_INIT_QUEUE:
                _USER_EVALUATION_INIT_WORKER = None
                return
            user_id, preferences, db_path = _USER_EVALUATION_INIT_QUEUE.popleft()
        _run_user_job_evaluation_initialization(user_id, preferences, db_path)


def _enqueue_user_job_evaluation_initialization(
    user_id: int, preferences: dict[str, Any], db_path: str | Path
) -> None:
    global _USER_EVALUATION_INIT_WORKER
    init_key = _user_evaluation_init_key(user_id, db_path)
    with _USER_EVALUATION_INIT_LOCK:
        if init_key not in _USER_EVALUATION_INIT_PENDING:
            return
        _USER_EVALUATION_INIT_QUEUE.append((int(user_id), preferences, db_path))
        if _USER_EVALUATION_INIT_WORKER and _USER_EVALUATION_INIT_WORKER.is_alive():
            return
        worker = threading.Thread(
            target=_drain_user_job_evaluation_initialization_queue,
            name="user-job-evaluation-init",
            daemon=True,
        )
        _USER_EVALUATION_INIT_WORKER = worker
        try:
            worker.start()
        except RuntimeError:
            _USER_EVALUATION_INIT_WORKER = None
            _USER_EVALUATION_INIT_PENDING.discard(init_key)
            log.exception("Could not start user job evaluation worker")


def schedule_user_job_evaluation_initialization(
    background_tasks: BackgroundTasks | None,
    user_id: int,
    preferences: dict[str, Any],
) -> None:
    """Queue the first full match pass without delaying a feed or filter response."""
    if not user_preferences.preferences_complete(preferences):
        return
    database_path = DB_PATH
    init_key = _user_evaluation_init_key(user_id, database_path)
    if background_tasks is not None:
        with _USER_EVALUATION_INIT_LOCK:
            if init_key in _USER_EVALUATION_INIT_PENDING:
                return
    preferences = _with_user_role_title_context(user_id, preferences, database_path)
    fingerprint = user_preferences.preferences_fingerprint(
        preferences, MATCHER_RULES_VERSION
    )
    if _user_job_evaluation_initialization_fingerprint(user_id, database_path) == fingerprint:
        return
    if background_tasks is None:
        # Keep direct calls used by scripts and unit tests behavior-compatible.
        ensure_user_job_evaluations_initialized(user_id, preferences, database_path)
        return
    with _USER_EVALUATION_INIT_LOCK:
        if init_key in _USER_EVALUATION_INIT_PENDING:
            return
        _USER_EVALUATION_INIT_PENDING.add(init_key)
    try:
        background_tasks.add_task(
            _enqueue_user_job_evaluation_initialization,
            int(user_id), preferences, database_path,
        )
    except Exception:
        with _USER_EVALUATION_INIT_LOCK:
            _USER_EVALUATION_INIT_PENDING.discard(init_key)
        raise


def refresh_configured_user_evaluations(job_ids: list[int] | None = None) -> int:
    with connect_sqlite(DB_PATH) as conn:
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if not {"users", "user_preferences", "jobs", "user_job_evaluations"}.issubset(tables):
            return 0
        conn.row_factory = sqlite3.Row
        users = conn.execute(
            """SELECT u.id, p.preferences_json
               FROM users u
               JOIN user_preferences p ON p.user_id=u.id
               WHERE u.status='active'"""
        ).fetchall()
    total = 0
    for row in users:
        try:
            stored = json.loads(row["preferences_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            stored = {}
        if not isinstance(stored, dict):
            continue
        preferences = {**user_preferences.PREFERENCE_DEFAULTS, **stored}
        if user_preferences.preferences_complete(preferences):
            total += refresh_user_job_evaluations(int(row["id"]), preferences, job_ids)
    return total


def _alert_age_timestamp(job: dict[str, Any]) -> dt.datetime | None:
    # Greenhouse first-seen time is not evidence of when the employer published
    # the role. Unknown or malformed publication timestamps must remain unknown
    # instead of being made to look fresh by the discovery timestamp.
    if str(job.get("source") or "").strip().lower() == "greenhouse":
        value = job.get("source_posted_at")
        return parse_relative(value) if value else None

    for field in ("source_posted_at", "discovered_at"):
        value = job.get(field)
        if value:
            parsed = parse_relative(value)
            if parsed:
                return parsed
    return None


def suppress_initial_source_snapshot_alerts(
    source: str,
    started_at: dt.datetime,
) -> int:
    """Persistently suppress first-inventory alerts for timestamp-unknown ATS sources.

    Partial first runs are also baseline inventory: subsequent partial runs keep
    suppressing only newly discovered records until one complete successful run
    is recorded. Existing canonical opportunities seen before this run are not
    modified, and other sources are never affected.
    """
    if source not in INITIAL_SNAPSHOT_BASELINE_SOURCES:
        return 0

    with db_lock, connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        has_successful_run = conn.execute(
            """
            SELECT 1 FROM source_runs
            WHERE source=? AND outcome='success'
            LIMIT 1
            """,
            (source,),
        ).fetchone()
        if has_successful_run:
            return 0

        cutoff = iso(started_at)
        timestamp = iso(now())
        reasons = json.dumps(
            [
                "initial source inventory baseline",
                "source has no reliable publication timestamp",
                "do not alert on listings already present before first successful source run",
            ],
            ensure_ascii=False,
        )
        canonical_ids = conn.execute(
            """
            SELECT DISTINCT j.canonical_opportunity_id
            FROM jobs j
            WHERE j.source=?
              AND j.canonical_opportunity_id IS NOT NULL
              AND j.first_seen_at >= ?
              AND NOT EXISTS (
                  SELECT 1
                  FROM jobs earlier
                  WHERE earlier.canonical_opportunity_id=j.canonical_opportunity_id
                    AND earlier.first_seen_at < ?
              )
            """,
            (source, cutoff, cutoff),
        ).fetchall()
        suppressed = 0
        for row in canonical_ids:
            cursor = conn.execute(
                """
                UPDATE notification_ledger
                SET status='suppressed',
                    candidate_job_id=NULL,
                    baseline_suppressed=1,
                    updated_at=?,
                    decision_reason_json=?
                WHERE canonical_opportunity_id=?
                  AND baseline_suppressed=0
                  AND status IN ('pending', 'queued', 'suppressed')
                  AND attempt_count=0
                  AND sent_at IS NULL
                """,
                (timestamp, reasons, int(row["canonical_opportunity_id"])),
            )
            suppressed += max(0, cursor.rowcount)
        conn.commit()
    return suppressed


def suppress_initial_board_snapshot_alerts(
    source: str,
    board_key: str,
) -> int:
    """Silence unattempted inventory for one newly scheduled/reactivated board."""
    if not board_key:
        return 0
    timestamp = iso(now())
    reasons = json.dumps([
        "initial employer-board inventory baseline",
        "board was newly added to the persistent per-board scheduler",
        "existing vacancies are retained in the feed but are not new-job alerts",
    ], ensure_ascii=False)
    suppressed = 0
    with DB_LOCK, connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id,canonical_opportunity_id,first_seen_at,source_details_json FROM jobs WHERE source=?",
            (source,),
        ).fetchall()
        for row in rows:
            try:
                details = json.loads(row["source_details_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                details = {}
            if not isinstance(details, dict) or str(details.get("board_key") or "").lower() != board_key.lower():
                continue
            job_id = int(row["id"])
            conn.execute("UPDATE jobs SET source_initial_baseline=1 WHERE id=?", (job_id,))
            canonical_id = row["canonical_opportunity_id"]
            if canonical_id is not None:
                ledger = conn.execute(
                    "SELECT candidate_job_id FROM notification_ledger WHERE canonical_opportunity_id=?",
                    (int(canonical_id),),
                ).fetchone()
                earlier_observation = conn.execute(
                    """SELECT 1 FROM jobs WHERE canonical_opportunity_id=? AND id<>?
                       AND (first_seen_at<? OR (first_seen_at=? AND id<?)) LIMIT 1""",
                    (int(canonical_id), job_id, row["first_seen_at"], row["first_seen_at"], job_id),
                ).fetchone()
                safe_to_suppress = bool(
                    ledger is not None and (
                        ledger["candidate_job_id"] == job_id
                        or (ledger["candidate_job_id"] is None and earlier_observation is None)
                    )
                )
                if safe_to_suppress:
                    conn.execute(
                        """UPDATE notification_ledger SET status='suppressed',candidate_job_id=NULL,
                               baseline_suppressed=1,next_attempt_at=NULL,claimed_at=NULL,updated_at=?,
                               decision_reason_json=? WHERE canonical_opportunity_id=?
                               AND (candidate_job_id IS NULL OR candidate_job_id=?)
                               AND baseline_suppressed=0 AND status IN ('pending','queued','suppressed')
                               AND attempt_count=0 AND sent_at IS NULL""",
                        (timestamp, reasons, int(canonical_id), job_id),
                    )
            conn.execute(
                """UPDATE user_notification_ledger SET status='cancelled',claimed_at=NULL,
                   next_attempt_at=NULL,last_error='initial_employer_board_baseline',updated_at=?
                   WHERE candidate_job_id=? AND status IN ('queued','failed','sending')
                   AND attempt_count=0 AND sent_at IS NULL""",
                (timestamp, job_id),
            )
            suppressed += 1
        conn.commit()
    return suppressed


def suppress_activated_board_inventory(source: str) -> int:
    """Silence the first snapshot of each newly activated employer board.

    Board discovery can identify an existing vacancy archive. These rows are
    useful in the dashboard, but should not be mistaken for freshly published
    jobs when an administrator first connects a company. The first successful
    source poll marks those board rows as baseline and cancels any unattempted
    legacy/member queue records for the same jobs.
    """
    suppressed_jobs = 0
    timestamp = iso(now())
    reasons = json.dumps([
        "initial employer-board inventory baseline",
        "board was explicitly activated after discovery and endpoint verification",
        "historical inventory is visible in the dashboard but is not a new-job alert",
    ], ensure_ascii=False)
    with DB_LOCK, connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        registry_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ats_board_registry'"
        ).fetchone()
        if not registry_exists:
            return 0
        pending_rows = conn.execute(
            "SELECT id FROM ats_board_registry WHERE collector_source=? AND baseline_pending=1 AND review_status='active'",
            (source,),
        ).fetchall()
        pending_ids = {int(row["id"]) for row in pending_rows}
        if not pending_ids:
            return 0
        rows = conn.execute(
            "SELECT id,canonical_opportunity_id,source_details_json,first_seen_at FROM jobs WHERE source=?",
            (source,),
        ).fetchall()
        seen_registry_ids: set[int] = set()
        for row in rows:
            try:
                details = json.loads(row["source_details_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                details = {}
            raw_registry_id = details.get("board_registry_id") if isinstance(details, dict) else None
            try:
                registry_id = int(raw_registry_id) if raw_registry_id is not None else None
            except (TypeError, ValueError):
                registry_id = None
            if registry_id not in pending_ids:
                continue
            seen_registry_ids.add(registry_id)
            job_id = int(row["id"])
            conn.execute("UPDATE jobs SET source_initial_baseline=1 WHERE id=?", (job_id,))
            canonical_id = row["canonical_opportunity_id"]
            if canonical_id is not None:
                ledger = conn.execute(
                    "SELECT candidate_job_id FROM notification_ledger WHERE canonical_opportunity_id=?",
                    (int(canonical_id),),
                ).fetchone()
                if ledger is not None:
                    candidate_job_id = ledger["candidate_job_id"]
                    earlier_observation = conn.execute(
                        """SELECT 1 FROM jobs
                           WHERE canonical_opportunity_id=? AND id<>? AND first_seen_at<?
                           LIMIT 1""",
                        (int(canonical_id), job_id, row["first_seen_at"]),
                    ).fetchone()
                    # A ledger row is often created before matching chooses a
                    # candidate. Suppress that null-candidate row only when this
                    # activated board introduced the canonical opportunity.
                    # Preserve an existing cross-source opportunity and any
                    # already-selected candidate from another source.
                    safe_to_suppress = (
                        candidate_job_id == job_id
                        or (candidate_job_id is None and earlier_observation is None)
                    )
                    if safe_to_suppress:
                        conn.execute(
                            """UPDATE notification_ledger
                               SET status='suppressed',candidate_job_id=NULL,baseline_suppressed=1,
                                   next_attempt_at=NULL,claimed_at=NULL,updated_at=?,decision_reason_json=?
                               WHERE canonical_opportunity_id=?
                                 AND (candidate_job_id IS NULL OR candidate_job_id=?)
                                 AND baseline_suppressed=0
                                 AND status IN ('pending','queued','suppressed')
                                 AND attempt_count=0 AND sent_at IS NULL""",
                            (timestamp, reasons, int(canonical_id), job_id),
                        )
            conn.execute(
                """UPDATE user_notification_ledger
                   SET status='cancelled',claimed_at=NULL,next_attempt_at=NULL,
                       last_error='initial_employer_board_baseline',updated_at=?
                   WHERE candidate_job_id=? AND status IN ('queued','failed','sending')
                     AND attempt_count=0 AND sent_at IS NULL""",
                (timestamp, job_id),
            )
            suppressed_jobs += 1
        for registry_id in seen_registry_ids:
            conn.execute(
                "UPDATE ats_board_registry SET baseline_pending=0,updated_at=? WHERE id=?",
                (timestamp, registry_id),
            )
        conn.commit()
    return suppressed_jobs


def refresh_notification_decisions(config: dict[str, Any] | None = None) -> int:
    config = config or get_config()
    now_value = now()
    max_age = int(config.get("max_age_hours", 72))
    rediscovery_cutoff = iso(now_value - dt.timedelta(minutes=10))
    changed = 0

    with db_lock, connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row

        candidates = conn.execute(
            """
            SELECT canonical_opportunity_id, status
            FROM notification_ledger
            WHERE baseline_suppressed=0
              AND (
                status IN ('pending', 'queued')
               OR (
                    status='suppressed'
                    AND EXISTS (
                        SELECT 1
                        FROM jobs j
                        WHERE j.canonical_opportunity_id =
                              notification_ledger.canonical_opportunity_id
                          AND j.discovered_at >= ?
                    )
               )
              )
            ORDER BY created_at ASC
            """,
            (rediscovery_cutoff,),
        ).fetchall()

        for row in candidates:
            opportunity_id = int(row["canonical_opportunity_id"])
            current_status = row["status"]

            observations = conn.execute(
                """
                SELECT
                    j.*,
                    e.match,
                    e.score,
                    e.reasons_json,
                    e.experience_min_years,
                    e.experience_max_years,
                    e.alertable,
                    e.alertability_reasons_json
                FROM jobs j
                JOIN job_evaluations e ON e.job_id=j.id
                WHERE j.canonical_opportunity_id=?
                ORDER BY
                    e.match DESC,
                    e.alertable DESC,
                    e.score DESC,
                    j.discovered_at DESC,
                    j.id DESC
                """,
                (opportunity_id,),
            ).fetchall()

            eligible = []
            fresh_matches = []
            recent_matches = []
            fresh_alertable = []

            for observation in observations:
                item = dict(observation)

                if not item["match"]:
                    continue

                eligible.append(item)

                age_timestamp = _alert_age_timestamp(item)
                is_greenhouse = (
                    str(item.get("source") or "").strip().lower()
                    == "greenhouse"
                )
                is_fresh = (
                    (
                        age_timestamp is not None
                        and age_timestamp >=
                        now_value - dt.timedelta(hours=max_age)
                    )
                    if is_greenhouse
                    else (
                        not age_timestamp
                        or age_timestamp >=
                        now_value - dt.timedelta(hours=max_age)
                    )
                )

                if not is_fresh:
                    continue

                fresh_matches.append(item)

                # Discovery is the alert trigger. Do not expire a valid
                # opportunity just because evaluation or queue processing took
                # longer than expected. max_age above remains the historical
                # relevance guard.
                recent_matches.append(item)

                if item["alertable"]:
                    fresh_alertable.append(item)

            timestamp = iso(now_value)

            if current_status == "queued":
                if (
                    fresh_alertable
                    and config.get("notifications_enabled", True)
                ):
                    candidate = fresh_alertable[0]
                    reasons = [
                        "revalidated queued opportunity",
                        "passes current match and alert policy",
                        "eligible opportunity queued for prompt delivery",
                    ]

                    conn.execute(
                        """
                        UPDATE notification_ledger
                        SET candidate_job_id=?,
                            updated_at=?,
                            decision_reason_json=?
                        WHERE canonical_opportunity_id=?
                          AND status='queued'
                        """,
                        (
                            candidate["id"],
                            timestamp,
                            json.dumps(reasons, ensure_ascii=False),
                            opportunity_id,
                        ),
                    )
                elif recent_matches:
                    reasons = [
                        "job is still fresh and relevant but is not alertable under the current policy; awaiting future re-evaluation"
                    ]

                    conn.execute(
                        """
                        UPDATE notification_ledger
                        SET status='pending',
                            candidate_job_id=NULL,
                            updated_at=?,
                            decision_reason_json=?
                        WHERE canonical_opportunity_id=?
                          AND status='queued'
                        """,
                        (
                            timestamp,
                            json.dumps(reasons, ensure_ascii=False),
                            opportunity_id,
                        ),
                    )
                else:
                    reasons = [
                        "queued opportunity is outside the real-time alert window"
                    ]

                    conn.execute(
                        """
                        UPDATE notification_ledger
                        SET status='suppressed',
                            candidate_job_id=NULL,
                            updated_at=?,
                            decision_reason_json=?
                        WHERE canonical_opportunity_id=?
                          AND status='queued'
                        """,
                        (
                            timestamp,
                            json.dumps(reasons, ensure_ascii=False),
                            opportunity_id,
                        ),
                    )

                changed += 1
                continue

            if (
                fresh_alertable
                and config.get("notifications_enabled", True)
            ):
                candidate = fresh_alertable[0]

                reasons = [
                    (
                        "new canonical opportunity"
                        if current_status == "pending"
                        else "new source observation for previously suppressed opportunity"
                    ),
                    "passes match and alert policy",
                    "eligible opportunity queued for prompt delivery",
                    f"within {max_age} hour age window",
                ]

                conn.execute(
                    """
                    UPDATE notification_ledger
                    SET status='queued',
                        candidate_job_id=?,
                        updated_at=?,
                        decision_reason_json=?
                    WHERE canonical_opportunity_id=?
                      AND status IN ('pending', 'suppressed')
                    """,
                    (
                        candidate["id"],
                        timestamp,
                        json.dumps(reasons, ensure_ascii=False),
                        opportunity_id,
                    ),
                )

            elif not eligible:
                reasons = ["no profile-matching observation"]

                conn.execute(
                    """
                    UPDATE notification_ledger
                    SET status='suppressed',
                        candidate_job_id=NULL,
                        updated_at=?,
                        decision_reason_json=?
                    WHERE canonical_opportunity_id=?
                      AND status='pending'
                    """,
                    (
                        timestamp,
                        json.dumps(reasons, ensure_ascii=False),
                        opportunity_id,
                    ),
                )

            elif not fresh_matches:
                reasons = [
                    f"no matching observation within {max_age} hour age window"
                ]

                conn.execute(
                    """
                    UPDATE notification_ledger
                    SET status='suppressed',
                        candidate_job_id=NULL,
                        updated_at=?,
                        decision_reason_json=?
                    WHERE canonical_opportunity_id=?
                      AND status='pending'
                    """,
                    (
                        timestamp,
                        json.dumps(reasons, ensure_ascii=False),
                        opportunity_id,
                    ),
                )

            elif not config.get("notifications_enabled", True):
                reasons = [
                    "Telegram notifications disabled; awaiting future re-evaluation"
                ]

                conn.execute(
                    """
                    UPDATE notification_ledger
                    SET status='pending',
                        candidate_job_id=NULL,
                        updated_at=?,
                        decision_reason_json=?
                    WHERE canonical_opportunity_id=?
                      AND status='pending'
                    """,
                    (
                        timestamp,
                        json.dumps(reasons, ensure_ascii=False),
                        opportunity_id,
                    ),
                )

            elif not recent_matches:
                reasons = [
                    "matching job was discovered too long ago; waiting for a new source observation"
                ]

                conn.execute(
                    """
                    UPDATE notification_ledger
                    SET status='suppressed',
                        candidate_job_id=NULL,
                        updated_at=?,
                        decision_reason_json=?
                    WHERE canonical_opportunity_id=?
                      AND status IN ('pending', 'suppressed')
                    """,
                    (
                        timestamp,
                        json.dumps(reasons, ensure_ascii=False),
                        opportunity_id,
                    ),
                )

            else:
                reasons = [
                    "profile match exists but is not alertable under current policy; awaiting future re-evaluation"
                ]

                conn.execute(
                    """
                    UPDATE notification_ledger
                    SET status='pending',
                        candidate_job_id=NULL,
                        updated_at=?,
                        decision_reason_json=?
                    WHERE canonical_opportunity_id=?
                      AND status='pending'
                    """,
                    (
                        timestamp,
                        json.dumps(reasons, ensure_ascii=False),
                        opportunity_id,
                    ),
                )

            changed += 1

        conn.commit()

    return changed

def _new_source_run_metrics() -> dict[str, Any]:
    return {
        **{field: 0 for field in SOURCE_METRIC_FIELDS},
        "request_duration_ms_min": None,
        "request_latency_buckets": {bucket: 0 for bucket in REQUEST_LATENCY_BUCKETS},
        "http_status_counts": {},
        "_lock": threading.Lock(),
    }


def _begin_source_run_metrics(source: str) -> None:
    metrics = _new_source_run_metrics()
    with source_metrics_lock:
        active_source_metrics[source] = metrics


def _source_metric_update(source: str, update) -> None:
    with source_metrics_lock:
        metrics = active_source_metrics.get(source)
        if metrics is None:
            return
        with metrics["_lock"]:
            update(metrics)


def _record_source_phase(source: str, phase: str, duration_ms: float) -> None:
    """Accumulate a bounded, named phase duration for the active source run."""
    if phase not in {
        "collector_duration_ms", "shadow_duration_ms", "upsert_duration_ms",
        "evaluation_duration_ms", "notification_duration_ms",
    }:
        return
    value = max(0.0, float(duration_ms))
    _source_metric_update(source, lambda metrics: metrics.__setitem__(
        phase, metrics.get(phase, 0.0) + value
    ))


def _record_source_request(
    source: str,
    *,
    status_code: int | None,
    duration_ms: float,
    exception: bool = False,
    retry_attempt: bool = False,
) -> None:
    def update(metrics: dict[str, Any]) -> None:
        duration = max(0.0, float(duration_ms))
        metrics["requests_attempted"] += 1
        metrics["request_duration_ms_total"] += duration
        current_min = metrics.get("request_duration_ms_min")
        metrics["request_duration_ms_min"] = duration if current_min is None else min(current_min, duration)
        metrics["request_duration_ms_max"] = max(metrics["request_duration_ms_max"], duration)
        if duration < 100:
            bucket = "lt_100ms"
        elif duration < 500:
            bucket = "100_500ms"
        elif duration < 1000:
            bucket = "500_1000ms"
        elif duration < 5000:
            bucket = "1_5s"
        elif duration < 15000:
            bucket = "5_15s"
        elif duration < 30000:
            bucket = "15_30s"
        else:
            bucket = "gte_30s"
        metrics["request_latency_buckets"][bucket] += 1
        if retry_attempt:
            metrics["retry_attempts"] += 1
        if exception:
            metrics["request_exceptions"] += 1
        if status_code is None:
            return
        metrics["responses_received"] += 1
        status_key = str(int(status_code))
        status_counts = metrics["http_status_counts"]
        status_counts[status_key] = status_counts.get(status_key, 0) + 1
        if 200 <= status_code < 300:
            metrics["http_2xx"] += 1
        elif 300 <= status_code < 400:
            metrics["http_3xx"] += 1
        elif 400 <= status_code < 500:
            metrics["http_4xx"] += 1
        elif 500 <= status_code < 600:
            metrics["http_5xx"] += 1
        if status_code == 429:
            metrics["http_429"] += 1

    _source_metric_update(source, update)


def _tracked_source_get(
    source: str,
    endpoint: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 20,
    retry_attempt: bool = False,
    allow_redirects: bool = True,
    stream: bool = False,
    session: requests.Session | None = None,
) -> requests.Response:
    """Record safe request metadata; never persist URLs, query strings or payloads."""
    started_monotonic = time.monotonic()
    try:
        client = session or requests
        response = client.get(
            endpoint, params=params, headers=headers, timeout=timeout,
            allow_redirects=allow_redirects,
            **({"stream": True} if stream else {}),
        )
    except Exception:
        _record_source_request(
            source,
            status_code=None,
            duration_ms=(time.monotonic() - started_monotonic) * 1000,
            exception=True,
            retry_attempt=retry_attempt,
        )
        raise
    _record_source_request(
        source,
        status_code=getattr(response, "status_code", None),
        duration_ms=(time.monotonic() - started_monotonic) * 1000,
        retry_attempt=retry_attempt,
    )
    return response


def _tracked_source_post(
    source: str,
    endpoint: str,
    *,
    json_body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 20,
    allow_redirects: bool = True,
    stream: bool = False,
    session: requests.Session | None = None,
    form_data: dict[str, str] | list[tuple[str, str]] | None = None,
) -> requests.Response:
    """Record safe request metadata for API and public search-form requests."""
    started_monotonic = time.monotonic()
    try:
        client = session or requests
        content = {"data": form_data} if form_data is not None else {"json": json_body}
        response = client.post(
            endpoint, headers=headers, timeout=timeout, allow_redirects=allow_redirects,
            **content, **({"stream": True} if stream else {}),
        )
    except Exception:
        _record_source_request(
            source, status_code=None,
            duration_ms=(time.monotonic() - started_monotonic) * 1000,
            exception=True,
        )
        raise
    _record_source_request(
        source, status_code=getattr(response, "status_code", None),
        duration_ms=(time.monotonic() - started_monotonic) * 1000,
    )
    return response


def _record_source_page(source: str, succeeded: bool) -> None:
    def update(metrics: dict[str, Any]) -> None:
        metrics["pages_attempted"] += 1
        metrics["pages_succeeded" if succeeded else "pages_failed"] += 1
    _source_metric_update(source, update)


def _record_source_board(source: str, succeeded: bool) -> None:
    def update(metrics: dict[str, Any]) -> None:
        metrics["boards_attempted"] += 1
        metrics["boards_succeeded" if succeeded else "boards_failed"] += 1
    _source_metric_update(source, update)


def _finish_source_run_metrics(source: str) -> dict[str, Any]:
    with source_metrics_lock:
        metrics = active_source_metrics.pop(source, None)
        if metrics is None:
            return {
                **{field: 0 for field in SOURCE_METRIC_FIELDS},
                "request_duration_ms_min": None,
                "request_latency_buckets": {bucket: 0 for bucket in REQUEST_LATENCY_BUCKETS},
                "http_status_counts": {},
            }
        with metrics["_lock"]:
            return {
                **{field: metrics[field] for field in SOURCE_METRIC_FIELDS},
                "request_latency_buckets": dict(metrics["request_latency_buckets"]),
                "http_status_counts": dict(metrics["http_status_counts"]),
            }


def record_run(
    source: str,
    started_at: dt.datetime,
    finished: dt.datetime,
    jobs_seen: int,
    new_jobs: int,
    error: str | None = None,
    *,
    run_id: str | None = None,
    outcome: str | None = None,
    duration_seconds: float | None = None,
    error_type: str | None = None,
    http_status: int | None = None,
    retry_after_seconds: float | None = None,
    cooldown_seconds: int | None = None,
    rate_limit_detected_at: str | None = None,
    request_metrics: dict[str, Any] | None = None,
) -> None:
    run_id = run_id or uuid.uuid4().hex
    if outcome is None:
        outcome = "failed" if error else "success"
    if duration_seconds is None:
        duration_seconds = max(0.0, (finished - started_at).total_seconds())
    metrics = request_metrics or {}
    status_counts_json = json.dumps(
        metrics.get("http_status_counts", {}), sort_keys=True
    )
    latency_buckets_json = json.dumps(
        metrics.get("request_latency_buckets", {bucket: 0 for bucket in REQUEST_LATENCY_BUCKETS}),
        sort_keys=True,
    )
    fields = list(SOURCE_METRIC_FIELDS)
    columns = ", ".join(fields)
    placeholders = ", ".join("?" for _ in fields)
    metric_values = [metrics.get(field) for field in fields]
    with db_lock, connect_sqlite(DB_PATH) as conn:
        conn.execute(
            f"""
            INSERT INTO source_runs(
                source, started_at, finished_at, jobs_seen, new_jobs, error,
                run_id, outcome, duration_seconds, error_type, http_status,
                retry_after_seconds, cooldown_seconds, rate_limit_detected_at,
                {columns}, http_status_counts_json, request_latency_buckets_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,{placeholders},?,?)
            """,
            (
                source, iso(started_at), iso(finished), jobs_seen, new_jobs, error,
                run_id, outcome, max(0.0, float(duration_seconds)), error_type,
                http_status, retry_after_seconds, cooldown_seconds,
                rate_limit_detected_at, *metric_values, status_counts_json, latency_buckets_json,
            ),
        )
        conn.commit()


def restore_linkedin_rate_limit_state() -> None:
    """Restore the LinkedIn 429 breaker from recent persisted source runs.

    The cooldown clock is monotonic within one process, so persist the UTC
    detection timestamp and reconstruct the remaining delay on startup.
    """
    global linkedin_last_rate_limit_monotonic
    global linkedin_rate_limit_streak, linkedin_rate_limited_until_monotonic

    cutoff = iso(now() - dt.timedelta(
        seconds=LINKEDIN_RATE_LIMIT_STREAK_RESET_SECONDS
    ))
    try:
        with db_lock, connect_sqlite(DB_PATH) as conn:
            rows = conn.execute(
                """
                SELECT started_at, finished_at, rate_limit_detected_at,
                       cooldown_seconds, retry_after_seconds
                FROM source_runs
                WHERE source='linkedin'
                  AND http_status=429
                  AND COALESCE(rate_limit_detected_at, finished_at) >= ?
                ORDER BY COALESCE(rate_limit_detected_at, finished_at) DESC, id DESC
                """,
                (cutoff,),
            ).fetchall()
    except sqlite3.Error:
        log.exception("linkedin: unable to restore persisted rate-limit state")
        return

    runtime = source_state.setdefault("linkedin", {})
    if not rows:
        linkedin_last_rate_limit_monotonic = 0.0
        linkedin_rate_limit_streak = 0
        linkedin_rate_limited_until_monotonic = 0.0
        for key in (
            "rate_limited_until",
            "rate_limit_cooldown_seconds",
            "rate_limit_retry_after_seconds",
            "rate_limit_detected_at",
        ):
            runtime.pop(key, None)
        return

    latest_detected_at = rows[0][2] or rows[0][1]
    detected_at = parse_relative(latest_detected_at)
    if detected_at is None:
        log.warning("linkedin: skipped invalid persisted rate-limit timestamp")
        return

    elapsed_seconds = max(0.0, (now() - detected_at).total_seconds())
    cooldown_seconds = max(0, int(rows[0][3] or 0))
    remaining_seconds = max(0.0, cooldown_seconds - elapsed_seconds)
    monotonic_now = time.monotonic()

    linkedin_rate_limit_streak = len(rows)
    linkedin_last_rate_limit_monotonic = monotonic_now - elapsed_seconds
    linkedin_rate_limited_until_monotonic = monotonic_now + remaining_seconds

    runtime["rate_limit_detected_at"] = iso(detected_at)
    runtime["rate_limit_cooldown_seconds"] = cooldown_seconds
    runtime["rate_limit_retry_after_seconds"] = rows[0][4]
    if remaining_seconds > 0:
        runtime["rate_limited_until"] = iso(
            now() + dt.timedelta(seconds=remaining_seconds)
        )
        log.warning(
            "linkedin: restored persisted 429 cooldown; streak=%s remaining=%ss",
            linkedin_rate_limit_streak,
            int(remaining_seconds),
        )
    else:
        runtime.pop("rate_limited_until", None)
        log.info(
            "linkedin: restored 429 streak from recent history; streak=%s",
            linkedin_rate_limit_streak,
        )


def restore_workday_rate_limit_state() -> None:
    """Restore the latest Workday Retry-After cooldown after an application restart."""
    runtime = source_state.setdefault("workday", {})
    try:
        with db_lock, connect_sqlite(DB_PATH) as conn:
            row = conn.execute(
                "SELECT http_status,rate_limit_detected_at,finished_at,cooldown_seconds,retry_after_seconds "
                "FROM source_runs WHERE source='workday' ORDER BY id DESC LIMIT 1"
            ).fetchone()
    except sqlite3.Error:
        log.exception("workday: unable to restore persisted 429 cooldown")
        return

    if not row or int(row[0] or 0) != 429:
        for key in (
            "rate_limited_until", "rate_limited_until_monotonic",
            "rate_limit_cooldown_seconds", "rate_limit_retry_after_seconds",
            "rate_limit_detected_at",
        ):
            runtime.pop(key, None)
        return

    detected_at = parse_relative(row[1] or row[2])
    if detected_at is None:
        log.warning("workday: skipped invalid persisted rate-limit timestamp")
        return
    cooldown_seconds = max(60, min(
        WORKDAY_MAX_429_COOLDOWN_SECONDS,
        int(row[3] or WORKDAY_DEFAULT_429_COOLDOWN_SECONDS),
    ))
    elapsed_seconds = max(0.0, (now() - detected_at).total_seconds())
    remaining_seconds = max(0.0, cooldown_seconds - elapsed_seconds)
    runtime["rate_limit_detected_at"] = iso(detected_at)
    runtime["rate_limit_cooldown_seconds"] = cooldown_seconds
    runtime["rate_limit_retry_after_seconds"] = row[4]
    if remaining_seconds > 0:
        runtime["rate_limited_until"] = iso(now() + dt.timedelta(seconds=remaining_seconds))
        runtime["rate_limited_until_monotonic"] = time.monotonic() + remaining_seconds
        log.warning("workday: restored persisted 429 cooldown; remaining=%ss", int(remaining_seconds))
    else:
        runtime.pop("rate_limited_until", None)
        runtime.pop("rate_limited_until_monotonic", None)


def normalize_phrase(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


def phrase_hits(terms: list[str], text: str) -> list[str]:
    normalized_text = f" {normalize_phrase(text)} "
    hits: list[str] = []
    for term in terms:
        normalized_term = normalize_phrase(term)
        if normalized_term and f" {normalized_term} " in normalized_text:
            hits.append(term)
    return hits


def title_allowed(title: str, config: dict[str, Any]) -> bool:
    return not phrase_hits(config.get("title_exclude", []), title)


def location_terms(config: dict[str, Any]) -> list[str]:
    terms: list[str] = []
    aliases = {
        "bengaluru": ["bengaluru", "bangalore"],
        "bangalore": ["bengaluru", "bangalore"],
        "gurugram": ["gurugram", "gurgaon"],
        "gurgaon": ["gurugram", "gurgaon"],
    }
    for raw in config.get("locations", []):
        primary = normalize_phrase(str(raw).split(",")[0])
        if not primary:
            continue
        terms.append(primary)
        if primary in aliases:
            terms.extend(aliases[primary])
    return sorted(set(terms))


def _locations_for_job_mode(config: dict[str, Any], job_mode: str | None) -> list[str]:
    mode_locations = config.get("work_mode_locations")
    if isinstance(mode_locations, dict) and mode_locations:
        normalized_mode = str(job_mode or "").strip().casefold().replace("on-site", "onsite")
        mode_label = {"remote": "Remote", "hybrid": "Hybrid", "onsite": "On-site"}.get(normalized_mode)
        if mode_label:
            values = mode_locations.get(mode_label, [])
            return values if isinstance(values, list) else []
        preferred = {
            str(mode).strip().casefold().replace("on-site", "onsite")
            for mode in config.get("work_modes", [])
        }
        combined: list[str] = []
        for raw_mode, values in mode_locations.items():
            key = str(raw_mode).strip().casefold().replace("on-site", "onsite")
            if preferred and key not in preferred:
                continue
            if key == "remote" and isinstance(values, list):
                values = [item for item in values if str(item).strip().casefold() != "anywhere in the world"]
            if isinstance(values, list):
                combined.extend(values)
        return list(dict.fromkeys(combined))
    normalized_mode = str(job_mode or "").strip().casefold().replace("on-site", "onsite")
    if config.get("remote_worldwide") and normalized_mode == "remote":
        return []
    locations = config.get("locations", [])
    return locations if isinstance(locations, list) else []


def location_allowed(location: str, config: dict[str, Any], job_mode: str | None = None) -> bool:
    value = normalize_phrase(location)
    is_remote = bool(phrase_hits(["remote"], value)) and not bool(
        phrase_hits(["hybrid", "on site", "onsite"], value)
    )
    normalized_mode = str(job_mode or "").strip().casefold().replace("on-site", "onsite")
    mode_locations = config.get("work_mode_locations")
    if isinstance(mode_locations, dict) and mode_locations:
        mode_label = {"remote": "Remote", "hybrid": "Hybrid", "onsite": "On-site"}.get(normalized_mode)
        if mode_label:
            scoped_locations = mode_locations.get(mode_label, [])
        else:
            preferred = {
                str(mode).strip().casefold().replace("on-site", "onsite")
                for mode in config.get("work_modes", [])
            }
            scoped_locations = []
            for raw_mode, values in mode_locations.items():
                key = str(raw_mode).strip().casefold().replace("on-site", "onsite")
                if preferred and key not in preferred:
                    continue
                if key == "remote":
                    # A missing/unknown job mode cannot inherit Remote's global scope.
                    values = [item for item in values if str(item).strip().casefold() != "anywhere in the world"]
                scoped_locations.extend(values if isinstance(values, list) else [])
            if not scoped_locations:
                return False
        scoped_locations = scoped_locations if isinstance(scoped_locations, list) else []
        if any(str(item).strip().casefold() == "anywhere in the world" for item in scoped_locations):
            return True
        if not scoped_locations:
            # Older saved profiles can have an enabled mode with no explicit scope;
            # keep their former unrestricted-location behavior.
            return is_remote if config.get("remote_only") else True
        scoped_config = {**config, "locations": scoped_locations, "remote_worldwide": False}
        scoped_config.pop("work_mode_locations", None)
        return location_allowed(location, scoped_config, job_mode=job_mode)
    if config.get("remote_worldwide") and (normalized_mode == "remote" or (not normalized_mode and is_remote)):
        return True
    configured_locations = config.get("locations", [])
    if any(str(item).strip().casefold() == "anywhere in the world" for item in configured_locations):
        configured_locations = []
    if not configured_locations:
        # An empty location list means no geographic restriction. The legacy
        # remote_only flag still represents a Remote-only work-mode selection;
        # it never stands in for a location or work-mode preference.
        return is_remote if config.get("remote_only") else True
    if not value:
        return False
    if config.get("remote_only") and not is_remote:
        return False

    # A configured region such as "Remote, India" is not a wildcard for
    # every remote job worldwide. Match its qualifier as well as "remote".
    # A plain "Remote" entry intentionally remains a global remote filter.
    for raw in configured_locations:
        parts = str(raw).split(",", 1)
        primary = normalize_phrase(parts[0])
        if primary != "remote" or not is_remote:
            continue
        qualifier = normalize_phrase(parts[1]) if len(parts) > 1 else ""
        if not qualifier or phrase_hits([qualifier], value):
            return True

    terms = [
        term for term in location_terms(config)
        if term != "remote"
    ]
    return any(phrase_hits([term], value) for term in terms)



def _job_source_details(job: dict[str, Any]) -> dict[str, Any]:
    details = job.get("source_details")
    if isinstance(details, dict):
        return details
    raw = job.get("source_details_json")
    if not isinstance(raw, str) or raw in {"", "{}"}:
        return {}
    try:
        details = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return details if isinstance(details, dict) else {}


def _serialize_job_description(job: dict[str, Any]) -> None:
    job["description_format"] = "markdown" if job.get("description_format") == "markdown" else "plain"
    job["source_details"] = _job_source_details(job)
    mode = _feed_work_mode(job.get("description", ""), job["source_details"], job.get("location", ""))
    job["work_mode"] = {"remote": "Remote", "hybrid": "Hybrid", "onsite": "On-site"}.get(mode, "Not specified")
    job["location"] = canonical_location_display(
        resolve_work_location(
            job.get("description", ""), job.get("location", ""), job.get("title", "")
        )[0]
    )
    job["location_hierarchy"] = [
        classify_location(location)
        for location in split_location_values(job.get("location", ""))
        if location
    ]
    skills = clean_skills(job["source_details"].get("key_skills"))
    if not skills:
        skills = listed_skills(job.get("description") or "")
        if skills:
            job["source_details"]["key_skills_from_description"] = True
    if skills or "key_skills" in job["source_details"]:
        job["source_details"]["key_skills"] = skills
    if job["source"] != "instahyre" or job["description_format"] != "plain":
        return
    keyword_stub = re.fullmatch(r"Keywords: ([^\r\n]+)", job.get("description") or "")
    if keyword_stub:
        job["source_details"].setdefault(
            "key_skills", [skill.strip() for skill in keyword_stub[1].split(",") if skill.strip()],
        )
        job["description"] = ""


def job_location_for_matching(
    job: dict[str, Any],
    remote_only: bool = False,
) -> str:
    """Prefer explicit work location and source-provided remote workplace data."""
    location, supplied_mode = resolve_work_location(
        str(job.get("description") or ""), str(job.get("location") or ""),
        str(job.get("title") or ""),
    )
    if not remote_only:
        return location

    source_details = _job_source_details(job)
    workplace = str(
        source_details.get("workplace_type")
        or job.get("workplace_type")
        or supplied_mode
        or ""
    ).strip().casefold().replace("-", "_").replace(" ", "_")
    if workplace in {"hybrid", "on_site", "onsite"}:
        label = "Hybrid" if workplace == "hybrid" else "On-site"
        return f"{location} ({label})".strip()
    is_remote = workplace in {
        "remote", "fully_remote", "fullyremote", "work_from_home", "wfh"
    } or source_details.get("telecommuting") is True

    if is_remote and not phrase_hits(["remote"], location):
        return f"Remote - {location}".strip(" -")
    return location



def _clean_experience_text(text: str) -> str:
    raw = html_lib.unescape(str(text or "")).replace("\xa0", " ")
    raw = re.sub(r"[‐‑‒–—−]", "-", raw)
    raw = re.sub(r"\s+", " ", raw).strip().lower()
    return re.sub(r"\((\d{1,2})\)(?=\s+(?:years?|yrs?)\b)", r"\1", raw)


def extract_experience(text: str) -> tuple[float | None, float | None]:
    raw = _clean_experience_text(text)
    if not raw:
        return None, None

    # Prefer explicit experience ranges before generic single-number matches.
    ranges = re.findall(
        r"(\d+(?:\.\d+)?)\s*(?:-|to)\s*(\d+(?:\.\d+)?)\s*(?:years?|yrs?)\b",
        raw,
    )
    if ranges:
        lows = [float(a) for a, _ in ranges]
        highs = [float(b) for _, b in ranges]
        return min(lows), max(highs)

    plus = re.search(
        r"(\d+(?:\.\d+)?)\s*\+\s*(?:years?|yrs?)\b",
        raw,
    )
    if plus:
        years = float(plus.group(1))
        return years, None

    single = re.search(
        r"(\d+(?:\.\d+)?)\s*(?:years?|yrs?)\b",
        raw,
    )
    if single:
        years = float(single.group(1))
        return years, years

    # A few JDs write the requirement in reverse order.
    reverse_range = re.search(
        r"experience(?:\s+of|\s*[:\-])\s*"
        r"(\d+(?:\.\d+)?)\s*(?:-|to)\s*(\d+(?:\.\d+)?)\s*(?:years?|yrs?)\b",
        raw,
    )
    if reverse_range:
        return float(reverse_range.group(1)), float(reverse_range.group(2))

    return None, None


def extract_jd_experience(text: str) -> tuple[float | None, float | None]:
    raw = _clean_experience_text(text)
    if not raw:
        return None, None

    # Prefer explicit "overall/total experience" statements. This avoids
    # accidentally selecting unrelated numeric requirements elsewhere in a JD.
    priority_patterns = (
        r"(\d+(?:\.\d+)?)\s*(?:-|to)\s*(\d+(?:\.\d+)?)\s*"
        r"(?:years?|yrs?)\s+of\s+(?:overall|total)\b[^.!?]{0,160}\bexperience\b",
        r"(\d+(?:\.\d+)?)\s*\+\s*(?:years?|yrs?)\s+of\s+"
        r"(?:overall|total|professional|work)\b[^.!?]{0,160}\bexperience\b",
        r"(?:overall|total|professional|work)\b[^.!?]{0,120}\bexperience\b"
        r"[^.!?]{0,80}?(\d+(?:\.\d+)?)\s*\+\s*(?:years?|yrs?)\b",
        r"(?:overall|total)\s+(?:software\s+engineering|professional|work\s+)?"
        r"experience\b[^.!?]{0,120}?(\d+(?:\.\d+)?)\s*(?:-|to)\s*"
        r"(\d+(?:\.\d+)?)\s*(?:years?|yrs?)\b",
        r"(?:minimum|at\s+least|requires?|required)\s+(?:of\s+)?"
        r"(\d+(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)\b"
        r"[^.!?]{0,120}\bexperience\b",
        r"(\d+(?:\.\d+)?)\s*\+\s*(?:years?|yrs?)\s+"
        r"(?:of\s+)?[^.!?]{0,120}\bexperience\b",
    )

    for pattern in priority_patterns:
        match = re.search(pattern, raw, re.I)
        if not match:
            continue
        values = [float(value) for value in match.groups() if value is not None]
        if len(values) >= 2:
            return values[0], values[1]
        if values:
            return values[0], None

    software_range = _software_experience_range(text)
    if software_range != (None, None):
        return software_range

    # Fall back to the normal experience parser, but inspect focused
    # experience-bearing chunks first.
    chunks = [
        chunk.strip()
        for chunk in re.split(r"(?<=[.!?])\s+|\n+|•", raw)
        if chunk.strip()
    ]
    priority = [
        chunk
        for chunk in chunks
        if re.search(r"\bexperience\b", chunk, re.I)
    ]
    for chunk in priority + chunks:
        result = extract_experience(chunk)
        if result != (None, None):
            return result

    return None, None


def _software_experience_range(text: str) -> tuple[float | None, float | None]:
    """Recognize a job requirement phrased as years spent building software."""
    match = re.search(
        r"(?:^|\n)\s*(?:[-*•]\s+)?(\d{1,2}(?:\.\d+)?)\s*(?:[-–—]|to)\s*"
        r"(\d{1,2}(?:\.\d+)?)\s+(?:years?|yrs?)\s+of\s+"
        r"(?:building|developing|designing|operating|maintaining)\s+"
        r"(?:(?:and|or)\s+(?:building|developing|designing|operating|maintaining)\s+)?"
        r"(?:production\s+)?(?:software|applications)\b",
        text,
        re.I,
    )
    if match:
        low, high = map(float, match.groups())
        if 0 <= low <= high <= 60:
            return low, high
    return None, None


def _experience_is_reliably_known_for_shadow(job: dict[str, Any]) -> bool:
    """Return true only when deterministic experience evidence is strong enough to skip Gemini review.

    Generic regex matches are deliberately reviewable: they can select tool-specific
    or incidental years from a longer description and should not suppress a bounded
    Gemini check merely because a number was found.
    """
    description = str(job.get("description") or "")
    source = str(job.get("source") or "").casefold()
    labeled = extract_linkedin_labeled_experience(description)
    if source == "linkedin" and labeled != (None, None):
        return True

    parsed = extract_jd_experience(description)
    if parsed == (None, None):
        return False

    # Trust only explicit overall/total/professional/work context. Phrases like
    # "3+ years of Python experience" or "5+ years of software development
    # experience" remain reviewable because they may be skill/domain-specific.
    return bool(re.search(
        r"\b(?:overall|total)\b[^.!?]{0,120}\bexperience\b"
        r"|\b(?:professional|work)\s+experience\b",
        description,
        re.I,
    ))


def extract_linkedin_labeled_experience(text: str) -> tuple[float | None, float | None]:
    """Parse LinkedIn's structured metadata label, e.g. 'Experience: 4.00-6.00 Years'.

    This is intentionally stricter than the generic JD parser so incidental
    mentions of years in a search-card snippet cannot masquerade as the job's
    experience requirement.
    """
    raw = _clean_experience_text(text)
    if not raw:
        return None, None

    range_match = re.search(
        r"\bexperience\s*:\s*(\d+(?:\.\d+)?)\s*(?:-|to)\s*"
        r"(\d+(?:\.\d+)?)\s*(?:years?|yrs?)\b",
        raw,
        re.I,
    )
    if range_match:
        return float(range_match.group(1)), float(range_match.group(2))

    plus_match = re.search(
        r"\bexperience\s*:\s*(\d+(?:\.\d+)?)\s*\+\s*(?:years?|yrs?)\b",
        raw,
        re.I,
    )
    if plus_match:
        return float(plus_match.group(1)), None

    single_match = re.search(
        r"\bexperience\s*:\s*(\d+(?:\.\d+)?)\s*(?:years?|yrs?)\b",
        raw,
        re.I,
    )
    if single_match:
        years = float(single_match.group(1))
        return years, years
    return None, None


_EXPERIENCE_NUMBER_WORDS = (
    "zero one two three four five six seven eight nine ten eleven twelve "
    "thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty"
).split()
_JD_MINIMUM_RE = re.compile(
    r"^[ \t]*(?:[-*•]\s+)?(\d{1,2}|" + "|".join(_EXPERIENCE_NUMBER_WORDS)
    + r")\s+or\s+more\s+years?\s+(?:of|in)\s+",
    re.I | re.M,
)


def _experience_provenance_details(job: dict[str, Any]) -> dict[str, Any]:
    """Resolve job-level experience bounds and where the evidence came from.

    LinkedIn's explicit Experience label is treated as employer-stated source
    metadata. Explicit requirements parsed from the job description are
    description-derived. Generic year mentions remain marked inferred rather
    than being presented as an employer requirement.
    """
    description = str(job.get("description") or "")
    source = str(job.get("source") or "").casefold()

    if job.get("jd_experience_source") == "gemini_verified":
        low = job.get("jd_experience_min_years")
        high = job.get("jd_experience_max_years")
        if low is not None or high is not None:
            return {"min_years": low, "max_years": high, "provenance": "description", "confidence": "high"}

    if source == "linkedin":
        low, high = extract_linkedin_labeled_experience(description)
        if low is not None or high is not None:
            return {"min_years": low, "max_years": high, "provenance": "employer_stated", "confidence": "high"}
    # A subordinate experience requirement belongs in the JD, but should not
    # replace the overall minimum from the first part of the same sentence.
    experience_text = re.sub(
        r"(\b\d+(?:\.\d+)?\s*\+\s*years?\s+of\s+experience\b[^.!?\n]{0,180}?),\s+with\s+at\s+least\b[^.!?\n]*",
        r"\1",
        description,
        flags=re.I,
    )
    low, high = extract_linkedin_labeled_experience(experience_text)
    if low is not None and 0 <= low <= (high if high is not None else low) <= 60:
        return {"min_years": low, "max_years": high, "provenance": "description", "confidence": "medium"}
    low, high = extract_jd_experience(experience_text)
    explicit_context = bool(re.search(
        r"\b(?:overall|total|professional)\b[^.!?]{0,120}\bexperience\b"
        r"|\bfull[- ]time\b[^.!?\n]{0,120}\bexperience\b"
        r"|\bwork\s+experience\b"
        r"|\bexperience\b[^.!?]{0,80}\b(?:required|minimum|at\s+least)\b"
        r"|\b(?:minimum|at\s+least|required|requires?)\b[^.!?]{0,100}\bexperience\b"
        r"|(?:\b\d+(?:\.\d+)?|\(\d{1,2}\))\s*\+?\s*(?:years?|yrs?)\s+(?:of\s+)?experience\b",
        description,
        re.I,
    ))
    if low is not None and 0 <= low <= (high if high is not None else low) <= 60 and (
        explicit_context or (low, high) == _software_experience_range(description)
    ):
        return {"min_years": low, "max_years": high, "provenance": "description", "confidence": "medium"}

    minimum = _JD_MINIMUM_RE.search(description)
    if minimum:
        value = minimum[1].casefold()
        low = int(value) if value.isdecimal() else _EXPERIENCE_NUMBER_WORDS.index(value)
        if 0 <= low <= 60:
            return {"min_years": low, "max_years": None, "provenance": "description", "confidence": "medium"}

    def explicit_bound(value: Any) -> float | None:
        if type(value) in {int, float}:
            return float(value)
        if isinstance(value, str):
            if re.fullmatch(r"\s*\d{1,2}(?:\.\d+)?\s*", value):
                return float(value.strip())
            parsed_low, parsed_high = extract_experience(value)
            if parsed_low is not None and parsed_low == parsed_high:
                return parsed_low
        return None

    details = _job_source_details(job)
    low = explicit_bound(details.get("experience_min_years"))
    high = explicit_bound(details.get("experience_max_years"))
    if (
        (type(low) in {int, float} or type(high) in {int, float})
        and (low is None or 0 <= low <= 60)
        and (high is None or 0 <= high <= 60)
        and (low is None or high is None or low <= high)
    ):
        return {"min_years": low, "max_years": high, "provenance": "employer_stated", "confidence": "high"}
    for key, value in (("minimum_experience", details.get("minimum_experience")),
                       ("experience_level", details.get("experience_level"))):
        if isinstance(value, dict):
            value = value.get("label") or value.get("name")
        low, high = extract_experience(value) if isinstance(value, str) else (None, None)
        if key == "minimum_experience" and low is not None and high == low:
            high = None
        if low is not None and 0 <= low <= (high if high is not None else low) <= 60:
            return {"min_years": low, "max_years": high, "provenance": "employer_stated", "confidence": "high"}
    yoe_range = details.get("yoe_range")
    if isinstance(yoe_range, dict):
        low, high = yoe_range.get("min"), yoe_range.get("max")
        if type(low) in {int, float} and type(high) in {int, float} and 0 <= low <= high <= 60:
            return {"min_years": low, "max_years": high, "provenance": "employer_stated", "confidence": "high"}
    elif isinstance(yoe_range, str):
        low, high = extract_experience(yoe_range)
        if low is not None and 0 <= low <= (high if high is not None else low) <= 60:
            return {"min_years": low, "max_years": high, "provenance": "employer_stated", "confidence": "high"}
    badge = details.get("listing_experience")
    if isinstance(badge, str):
        low, high = extract_experience(badge)
        if low is not None and 0 <= low <= (high if high is not None else low) <= 60:
            return {"min_years": low, "max_years": high, "provenance": "employer_stated", "confidence": "high"}

    low, high = extract_experience(f"{job.get('title', '')} {description}")
    if low is not None or high is not None:
        return {"min_years": low, "max_years": high, "provenance": "inferred", "confidence": "low"}

    return {"min_years": None, "max_years": None, "provenance": "unknown", "confidence": "unknown"}


def _linkedin_job_id(url: str) -> str | None:
    match = re.search(r"(?:-|/)(\d{8,})(?:[/?#]|$)", url or "")
    return match.group(1) if match else None


def _clean_detail_text(value: str) -> str:
    return description_to_text(value)


def _linkedin_job_description(url: str, *, title: str = "", company: str = "") -> str:
    parsed_url = urlsplit((url or "").strip())
    host = (parsed_url.hostname or "").lower().rstrip(".")
    if (
        parsed_url.scheme != "https"
        or not (host == "linkedin.com" or host.endswith(".linkedin.com"))
        or parsed_url.port not in {None, 443}
        or parsed_url.username is not None
        or parsed_url.password is not None
    ):
        return ""

    job_id = _linkedin_job_id(url)
    endpoints = []
    if url:
        # Regional job pages can serve the full posting even when LinkedIn's
        # guest API on www.linkedin.com is throttled or returns only a stub.
        # Preserve the validated regional host and request the page first.
        endpoints.append(urlunsplit(("https", host, parsed_url.path, "", "")))
    if job_id:
        endpoints.append(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}")

    for endpoint in endpoints:
        try:
            response = _linkedin_http_get(
                endpoint,
                headers={**UA, "Accept": "text/html,application/xhtml+xml"},
                timeout=10,
                allow_redirects=False,
            )
            if response.status_code != 200:
                continue
        except LinkedInRateLimitCooldown:
            return ""
        except requests.RequestException as exc:
            if getattr(getattr(exc, "response", None), "status_code", None) == 429:
                log.warning("linkedin JD enrichment stopped after HTTP 429")
                return ""
            continue

        soup = BeautifulSoup(response.text, "html.parser")
        candidates: list[str] = []
        detail_body_candidates: list[str] = []
        # LinkedIn's structured experience range is often rendered in the
        # unified job header, outside the description body. Read only those
        # labeled insight containers so incidental years elsewhere on the page
        # cannot be mistaken for the employer's experience requirement.
        experience_insights = soup.select(
            "div.job-details-jobs-unified-top-card__job-insight"
        )
        labeled_experience = extract_linkedin_labeled_experience(
            " ".join(node.get_text(" ", strip=True) for node in experience_insights)
        )

        # Prefer JSON-LD JobPosting descriptions when available. This is
        # independent of LinkedIn's frequently changing CSS classes.
        for script in soup.select('script[type="application/ld+json"]'):
            raw_json = script.string or script.get_text()
            if not raw_json:
                continue
            try:
                payload = json.loads(raw_json)
            except (json.JSONDecodeError, TypeError):
                continue

            stack = payload if isinstance(payload, list) else [payload]
            while stack:
                item = stack.pop()
                if isinstance(item, list):
                    stack.extend(item)
                    continue
                if not isinstance(item, dict):
                    continue

                item_type = item.get("@type")
                is_job_posting = (
                    item_type == "JobPosting"
                    or (
                        isinstance(item_type, list)
                        and "JobPosting" in item_type
                    )
                )
                if is_job_posting and item.get("description"):
                    detail_text = _clean_detail_text(str(item["description"]))
                    candidates.append(detail_text)
                    detail_body_candidates.append(detail_text)

                for value in item.values():
                    if isinstance(value, (dict, list)):
                        stack.append(value)

        detail_body_selectors = (
            "div.show-more-less-html__markup",
            "div.description__text",
            "div.jobs-description__content",
            "section.show-more-less-html",
            "div.decorated-job-posting__details",
        )
        for selector in (*detail_body_selectors, "[class*='description']"):
            for node in soup.select(selector):
                text = _clean_detail_text(str(node))
                if text:
                    candidates.append(text)
                    if selector in detail_body_selectors:
                        detail_body_candidates.append(text)

        # Some LinkedIn responses put the complete posting directly in <main>
        # without the description classes above. Use that fallback only when
        # it contains an unmistakable job-content heading; generic page chrome
        # inside <main> must not be treated as a posting description.
        if not detail_body_candidates:
            for node in soup.select("main"):
                text = _clean_detail_text(str(node))
                if len(text) >= 80 and re.search(
                    r"\b(?:job\s+qualifications?|requirements?|responsibilities|what\s+you(?:'|’)ll\s+do)\b",
                    text,
                    re.I,
                ):
                    candidates.append(text)
                    detail_body_candidates.append(text)

        # Meta fallbacks help when LinkedIn changes its rendered description
        # markup but still publishes a description summary.
        for selector in (
            'meta[name="description"]',
            'meta[property="og:description"]',
        ):
            node = soup.select_one(selector)
            if node and node.get("content"):
                candidates.append(_clean_detail_text(node.get("content", "")))

        unique = list(dict.fromkeys(text for text in candidates if text))
        if unique:
            # Meta descriptions and OpenGraph summaries can mention the word
            # "experience" without containing the job requirements. Prefer
            # complete posting bodies (including JSON-LD JobPosting content)
            # before considering any page-level summary fallback.
            full_details = list(dict.fromkeys(
                text for text in detail_body_candidates if text
            ))
            source_pool = full_details or unique
            with_experience = [
                text for text in source_pool
                if re.search(r"\bexperience\b", text, re.I)
            ]
            pool = with_experience or source_pool
            selected = max(pool, key=len)[:MAX_JOB_DESCRIPTION_CHARS]
            # LinkedIn sometimes renders its Experience field outside the
            # description element. Preserve that structured field explicitly
            # and place it first so it takes precedence over generic JD mentions.
            if labeled_experience != (None, None):
                low, high = labeled_experience
                label = (
                    f"Experience: {low:g}-{high:g} years"
                    if high is not None and high != low
                    else (f"Experience: {low:g}+ years" if high is None else f"Experience: {low:g} years")
                )
                if extract_linkedin_labeled_experience(selected) != labeled_experience:
                    selected = f"{label}. {selected}"
            return selected[:MAX_JOB_DESCRIPTION_CHARS]

        # Keep short text taken directly from LinkedIn's JobPosting payload or
        # description container so the expanded view can show what the source
        # actually provided. assess_job_description still labels it preview or
        # incomplete, which keeps it out of notifications until more evidence
        # is available. Meta/OG snippets and recommendation-card text never
        # qualify for this fallback.
        short_details = [
            text for text in dict.fromkeys(detail_body_candidates)
            if len(text.strip()) >= 20
            and assess_job_description(
                text, title=title, company=company
            )["reason"] not in {"search_result_preview", "source_placeholder"}
        ]
        if short_details:
            return max(short_details, key=len)[:20000]

    return ""


def _recent_linkedin_description(job_id: str) -> tuple[str, str] | None:
    if not job_id or not Path(DB_PATH).exists():
        return None
    try:
        with connect_sqlite(DB_PATH) as conn:
            row = conn.execute(
                "SELECT description, source_details_json FROM jobs WHERE source='linkedin' AND source_job_id=?",
                (job_id,),
            ).fetchone()
        if row is None:
            return None
        details = json.loads(row[1])
    except (sqlite3.Error, TypeError, ValueError):
        return None
    if not isinstance(details, dict):
        return None
    saved_at = details.get("linkedin_details_fetched_at")
    stamp = parse_relative(saved_at) if isinstance(saved_at, str) else None
    current = now()
    if stamp is None or not current - dt.timedelta(hours=LINKEDIN_DETAIL_REFRESH_HOURS) <= stamp <= current:
        return None
    try:
        extraction_version = int(details.get("linkedin_detail_extraction_version") or 0)
    except (TypeError, ValueError):
        extraction_version = 0
    if (
        details.get("linkedin_detail_fetch_status") != "fetched"
        and extraction_version < 2
    ):
        return None
    description = str(row[0] or "").strip()
    description = re.sub(r"^JD:\s*", "", description, flags=re.I)
    return (description, saved_at) if description else None


def enrich_linkedin_job(job: dict[str, Any]) -> dict[str, Any]:
    if job.get("source") != "linkedin":
        return job

    # Reuse a verified full description during its freshness window. This
    # prevents each search poll from fetching the same LinkedIn detail page
    # again, while still refreshing old descriptions and retryable failures.
    job_id = _linkedin_job_id(str(job.get("url") or ""))
    cached_detail = _recent_linkedin_description(job_id or "")
    detail = cached_detail[0] if cached_detail else _linkedin_job_description(job.get("url", ""))
    if not detail:
        source_details = dict(job.get("source_details") or {})
        cooldown_remaining = int(_linkedin_cooldown_remaining())
        retry_seconds = max(cooldown_remaining, 15 * 60)
        source_details["linkedin_detail_fetch_status"] = (
            "rate_limited" if cooldown_remaining else "retry_pending"
        )
        source_details["linkedin_detail_retry_at"] = iso(
            now() + dt.timedelta(seconds=retry_seconds)
        )
        job["source_details"] = source_details
        job.pop("needs_jd_enrichment", None)
        return job

    # The source listing already provides title/company/location separately.
    # Store the complete posting body alone so a search-card summary cannot
    # consume the description budget or make the expanded view look truncated.
    job["description"] = description_to_text(detail)
    job["description_format"] = "plain"
    source_details = dict(job.get("source_details") or {})
    source_details["linkedin_detail_fetch_status"] = "fetched"
    source_details["linkedin_details_fetched_at"] = (
        cached_detail[1] if cached_detail else iso(now())
    )
    source_details["linkedin_detail_extraction_version"] = 2
    source_details.pop("linkedin_detail_retry_at", None)
    source_details.pop("description_is_excerpt", None)
    source_details.pop("linkedin_listing_preview", None)
    source_details = merge_description_skills(source_details, job["description"])
    job["source_details"] = source_details

    # The labeled LinkedIn metadata is more reliable than incidental years
    # mentioned elsewhere in the JD (for example, '2 years of Python experience').
    detail_experience = extract_linkedin_labeled_experience(detail)
    if detail_experience == (None, None):
        detail_experience = extract_jd_experience(detail)
    if detail_experience != (None, None):
        job["jd_experience_min_years"] = detail_experience[0]
        job["jd_experience_max_years"] = detail_experience[1]

    job.pop("needs_jd_enrichment", None)
    return job


def _hydrate_linkedin_detail_for_response(
    job: dict[str, Any], user_id: int, preferences: dict[str, Any],
) -> bool:
    """Fetch and persist missing LinkedIn JD content when a member opens a job."""
    del user_id, preferences  # Reserved for a future per-user enrichment policy.
    if str(job.get("source") or "").casefold() != "linkedin":
        return False
    try:
        job_id = int(job.get("id"))
    except (TypeError, ValueError):
        return False

    source_details = _job_source_details(job)
    description = str(job.get("description") or "")
    fetched_at = source_details.get("linkedin_details_fetched_at")
    fetched_time = parse_relative(fetched_at) if isinstance(fetched_at, str) else None
    if (
        source_details.get("linkedin_detail_fetch_status") == "fetched"
        and fetched_time is not None
        and now() - dt.timedelta(hours=LINKEDIN_DETAIL_REFRESH_HOURS) <= fetched_time <= now()
    ):
        return False
    quality = assess_job_description(
        description,
        title=str(job.get("title") or ""),
        company=str(job.get("company") or ""),
        source_details=source_details,
    )
    if quality.get("status") == "complete":
        return False
    retry_at = source_details.get("linkedin_detail_retry_at")
    retry_time = parse_relative(retry_at) if isinstance(retry_at, str) else None
    if retry_time and retry_time > now():
        return False

    enriched = dict(job)
    enriched["source_details"] = source_details
    enrich_linkedin_job(enriched)
    new_description = str(enriched.get("description") or "")
    new_details = enriched.get("source_details")
    if not isinstance(new_details, dict):
        new_details = source_details
    changed = bool(new_description and new_description != description)
    if not changed and new_details == source_details:
        return False

    assignments = ["source_details_json=?"]
    values: list[Any] = [json.dumps(new_details, ensure_ascii=False)]
    if changed:
        assignments.extend(("description=?", "description_format='plain'"))
        values.append(new_description)
        job["description"] = new_description
        job["description_format"] = "plain"
        job["source_details"] = new_details
        job["source_details_json"] = json.dumps(new_details, ensure_ascii=False)

        experience = _experience_provenance_details({**job, **enriched})
        if experience["min_years"] is not None or experience["max_years"] is not None:
            provenance_rank = {"unknown": 0, "inferred": 1, "description": 2, "employer_stated": 3}
            old_provenance = str(job.get("experience_provenance") or "unknown")
            if provenance_rank.get(experience["provenance"], 0) >= provenance_rank.get(old_provenance, 0):
                assignments.extend((
                    "experience_min_years=?", "experience_max_years=?",
                    "experience_provenance=?", "experience_confidence=?",
                ))
                values.extend((
                    experience["min_years"], experience["max_years"],
                    experience["provenance"], experience["confidence"],
                ))
                job["experience_min_years"] = experience["min_years"]
                job["experience_max_years"] = experience["max_years"]
                job["experience_provenance"] = experience["provenance"]
                job["experience_confidence"] = experience["confidence"]

    values.append(job_id)
    with db_lock, connect_sqlite(DB_PATH) as conn:
        conn.execute(
            f"UPDATE jobs SET {', '.join(assignments)} WHERE id=? AND source='linkedin'",
            values,
        )
    return changed


def _linkedin_existing_detail_states(source_job_ids: list[str]) -> dict[str, dict[str, Any]]:
    ids = list(dict.fromkeys(str(value) for value in source_job_ids if value))
    if not ids or not Path(DB_PATH).exists():
        return {}

    placeholders = ",".join("?" for _ in ids)
    try:
        with db_lock, connect_sqlite(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                f"""SELECT source_job_id, description, description_format,
                           source_details_json
                    FROM jobs
                    WHERE source='linkedin' AND source_job_id IN ({placeholders})""",
                ids,
            ).fetchall()
    except sqlite3.Error:
        return {}

    states: dict[str, dict[str, Any]] = {}
    for row in rows:
        try:
            details = json.loads(row["source_details_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            details = {}
        states[str(row["source_job_id"])] = {
            "description": str(row["description"] or ""),
            "description_format": str(row["description_format"] or "plain"),
            "source_details": details if isinstance(details, dict) else {},
        }
    return states


def _linkedin_rate_limit_description_placeholder(value: str) -> bool:
    return bool(re.search(
        r"temporarily limiting full-description requests|full-description requests.*cooldown",
        str(value or ""),
        re.I,
    ))


def _linkedin_pending_detail_jobs(limit: int = 100) -> list[dict[str, Any]]:
    """Return previously rate-limited LinkedIn rows whose retry time has passed."""
    if not Path(DB_PATH).exists():
        return []
    try:
        with db_lock, connect_sqlite(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """SELECT id, source_job_id, company, title, location, url,
                          source_posted_at, posted_precision, discovered_at,
                          description, description_format, source_details_json,
                          source_owner_user_id
                   FROM jobs
                   WHERE source='linkedin'
                     AND (source_details_json LIKE '%linkedin_detail_fetch_status%'
                          OR description LIKE '%temporarily limiting full-description requests%'
                          OR (length(description)>=29500
                              AND source_details_json LIKE '%linkedin_detail_fetch_status%'))
                   ORDER BY discovered_at ASC
                   LIMIT 500"""
            ).fetchall()
    except sqlite3.Error:
        return []

    pending: list[dict[str, Any]] = []
    current = now()
    for row in rows:
        try:
            details = json.loads(row["source_details_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            details = {}
        if not isinstance(details, dict):
            details = {}

        status = str(details.get("linkedin_detail_fetch_status") or "").lower()
        description = str(row["description"] or "")
        legacy_truncated_detail = (
            status == "fetched"
            and int(details.get("linkedin_detail_extraction_version") or 0) < 2
        )
        if status == "fetched" and not legacy_truncated_detail:
            continue
        retry_at = parse_relative(details.get("linkedin_detail_retry_at"))
        if retry_at and retry_at > current:
            continue
        legacy_rate_limit_text = _linkedin_rate_limit_description_placeholder(description)
        if legacy_truncated_detail:
            details["linkedin_detail_fetch_status"] = "retry_pending"
            details.pop("linkedin_detail_retry_at", None)
        if (
            status not in {"rate_limited", "retry_pending"}
            and not legacy_rate_limit_text
            and not legacy_truncated_detail
        ):
            continue

        pending.append({
            "id": int(row["id"]),
            "source": "linkedin",
            "source_job_id": str(row["source_job_id"]),
            "company": str(row["company"] or ""),
            "title": str(row["title"] or ""),
            "location": str(row["location"] or ""),
            "url": str(row["url"] or ""),
            "source_posted_at": row["source_posted_at"],
            "posted_precision": str(row["posted_precision"] or "unknown"),
            "discovered_at": str(row["discovered_at"] or iso(current)),
            "description": description,
            "description_format": str(row["description_format"] or "plain"),
            "source_details": details,
            "source_owner_user_id": row["source_owner_user_id"],
            "needs_jd_enrichment": True,
        })
        if len(pending) >= limit:
            break
    return pending


def _job_profile_relevance_details(
    job: dict[str, Any], config: dict[str, Any], combined: str,
) -> dict[str, Any]:
    """Find background relevance independently of location and match thresholds."""
    title = str(job.get("title") or "")
    selected_roles = config.get("target_roles", [])
    role_hits: list[str] = []
    role_source = "category mapping"

    personal_aliases = config.get("_personal_role_title_aliases", [])
    for alias in personal_aliases if isinstance(personal_aliases, list) else []:
        if not isinstance(alias, dict):
            continue
        category = str(alias.get("category") or "")
        phrase = str(alias.get("title") or "")
        if _role_category_matches(category, selected_roles) and phrase_hits([phrase], title):
            role_hits = [category]
            role_source = "your title suggestion"
            break

    if config.get("_role_categories"):
        patterns = config.get("_role_category_patterns")
        title_categories = (
            _feed_role_categories_for_context(
                title, "", None, patterns,
            ) if patterns else _feed_role_categories(
                title,
                config.get("_role_categories"),
                config.get("_role_title_mappings", []),
                "",
                None,
                config.get("_role_category_signals", []),
                config.get("_role_category_overrides", []),
            )
        )
        categories = (
            _feed_role_categories_for_context(
                title, job.get("description") or "", job.get("source_details_json"), patterns,
            ) if patterns else _feed_role_categories(
                title,
                config.get("_role_categories"),
                config.get("_role_title_mappings", []),
                job.get("description") or "",
                job.get("source_details_json"),
                config.get("_role_category_signals", []),
                config.get("_role_category_overrides", []),
            )
        )
        category_hits = [
            role for role in selected_roles
            if str(role).casefold() != "other"
            and any(_role_category_matches(category, [role]) for category in categories)
        ]
        if category_hits:
            role_hits = list(dict.fromkeys([*role_hits, *category_hits]))
            title_category_hits = [
                role for role in selected_roles
                if str(role).casefold() != "other"
                and any(_role_category_matches(category, [role]) for category in title_categories)
            ]
            if role_source == "category mapping":
                role_source = "title" if title_category_hits else "category mapping"
            if len(role_hits) > len(category_hits):
                role_source = "category and skill mapping"

    if not role_hits:
        role_hits = phrase_hits(selected_roles, title)
        if role_hits:
            role_source = "title"

    configured_skills = config.get("skills", [])
    skill_hits = phrase_hits(configured_skills, combined)
    listed_skills = _job_source_details(job).get("key_skills")
    if configured_skills and isinstance(listed_skills, list):
        source_hits = {
            hit for skill in listed_skills if isinstance(skill, str)
            for hit in phrase_hits(configured_skills, skill)
        }
        skill_hits = [
            skill for skill in configured_skills
            if skill in source_hits or skill in skill_hits
        ]

    excluded = (
        not title_allowed(title, config)
        or bool(config.get("excluded_role_terms")
                and phrase_hits(config["excluded_role_terms"], title))
    )
    # A single common skill (for example SQL) should not make an unrelated
    # role look relevant in a user's background feed. Role/category matches
    # remain sufficient on their own; skill-only relevance needs corroboration
    # from at least two distinct selected skills.
    skill_only_relevant = len(skill_hits) >= 2
    reasons = []
    if not excluded and role_hits:
        reasons.append(f"role: {', '.join(role_hits[:3])}")
    if not excluded and skill_hits and (role_hits or skill_only_relevant):
        reasons.append(f"skills: {', '.join(skill_hits[:5])}")
    return {
        "relevant": bool(not excluded and (role_hits or skill_only_relevant)),
        "relevance_reasons": reasons,
        "role_hits": role_hits,
        "role_source": role_source,
        "skill_hits": skill_hits,
    }


def match_details(job: dict[str, Any], config: dict[str, Any] | None = None) -> dict[str, Any]:
    config = config or get_config()
    title = job.get("title") or ""
    description = job.get("description") or ""
    structured_skill_text = ""
    if str(job.get("source") or "").casefold() in {"theirstack", "theirstack_api"}:
        source_details = job.get("source_details")
        if not isinstance(source_details, dict):
            raw_source_details = job.get("source_details_json")
            if isinstance(raw_source_details, str) and raw_source_details:
                try:
                    parsed_source_details = json.loads(raw_source_details)
                except (TypeError, json.JSONDecodeError):
                    parsed_source_details = {}
                source_details = parsed_source_details if isinstance(parsed_source_details, dict) else {}
            else:
                source_details = {}
        technology_slugs = source_details.get("technology_slugs")
        if isinstance(technology_slugs, list):
            structured_skill_text = " ".join(
                value.replace("-", " ").replace("_", " ")
                for value in technology_slugs[:100]
                if isinstance(value, str) and value.strip()
            )
    combined = f"{title} {description} {structured_skill_text}"
    reasons: list[str] = []
    profile_relevance = _job_profile_relevance_details(job, config, combined)

    def result(
        match: bool, score: int, match_reasons: list[str],
        exp_min: float | None = None, exp_max: float | None = None,
    ) -> dict[str, Any]:
        return {
            "match": match,
            "score": score,
            "reasons": match_reasons,
            "experience_min_years": exp_min,
            "experience_max_years": exp_max,
            "relevant": profile_relevance["relevant"],
            "relevance_reasons": profile_relevance["relevance_reasons"],
        }

    if not title_allowed(title, config):
        return result(False, 0, ["excluded title"])

    if config.get("excluded_role_terms") and phrase_hits(config["excluded_role_terms"], title):
        return result(False, 0, ["excluded role/category"])

    job_mode = _feed_work_mode(description, _job_source_details(job), job.get("location", ""))
    if not location_allowed(
        job_location_for_matching(job, remote_only=bool(config.get("remote_only"))),
        config,
        job_mode=job_mode,
    ):
        return result(False, 0, ["location outside configured targets"])

    preferred_modes = {
        {"on-site": "onsite"}.get(str(value).strip().casefold(), str(value).strip().casefold())
        for value in config.get("work_modes", [])
    }
    if preferred_modes:
        if job_mode and job_mode not in preferred_modes:
            return result(False, 0, [f"work mode outside preferences: {job_mode}"])

    effective_location_targets = _locations_for_job_mode(config, job_mode)
    has_location_target = bool(effective_location_targets) and not any(
        str(item).strip().casefold() == "anywhere in the world"
        for item in effective_location_targets
    )
    score = 20 if has_location_target else 0
    reasons.append("target location" if has_location_target else "location not configured (neutral)")

    if preferred_modes:
        if job_mode and job_mode not in preferred_modes:
            return result(False, 0, [f"work mode outside preferences: {job_mode}"])

    effective_location_targets = _locations_for_job_mode(config, job_mode)
    has_location_target = bool(effective_location_targets) and not any(
        str(item).strip().casefold() == "anywhere in the world"
        for item in effective_location_targets
    )
    score = 20 if has_location_target else 0
    reasons.append("target location" if has_location_target else "location not configured (neutral)")

    role_hits = profile_relevance["role_hits"]
    role_source = profile_relevance["role_source"]

    if role_hits:
        role_bonus = 35 if role_source == "title" else 30
        score += role_bonus
        reasons.append(f"role ({role_source}): {', '.join(role_hits[:3])}")
    else:
        reasons.append("no configured target-role match")

    skill_hits = profile_relevance["skill_hits"]
    if skill_hits:
        score += min(30, 6 * len(skill_hits))
        reasons.append("skills: " + ", ".join(skill_hits[:5]))
    elif config.get("skills_must_match"):
        return result(False, 0, ["none of the selected skills were found"])

    exp_min = job.get("jd_experience_min_years")
    exp_max = job.get("jd_experience_max_years")
    if exp_min is None and exp_max is None:
        experience = _experience_provenance_details(job)
        exp_min, exp_max = experience["min_years"], experience["max_years"]
        if exp_min is None and exp_max is None and not job.get("source"):
            exp_min, exp_max = extract_jd_experience(description)

    # A year count attached to a specific tool or an ambiguous sentence is not
    # a total-experience requirement. Keep it as uncertain extraction metadata,
    # but never use it to exclude or score a candidate.
    experience_provenance = str(job.get("experience_provenance") or "").casefold()
    if not experience_provenance and (exp_min is not None or exp_max is not None):
        experience_provenance = _experience_provenance_details(job)["provenance"]
    if experience_provenance == "inferred" and job.get("jd_experience_source") != "gemini_verified":
        exp_min, exp_max = None, None

    mismatch = experience_mismatch(exp_min, exp_max, config)
    if mismatch:
        return result(False, 0, [mismatch], exp_min, exp_max)

    candidate_years = config.get("candidate_experience_years")
    if exp_min is not None or exp_max is not None:
        effective_min = exp_min if exp_min is not None else exp_max
        score += 15
        experience_label = (
            f"{effective_min:g}"
            + (f"-{exp_max:g}" if exp_max is not None else "+")
        )
        candidate_label = (
            f"{float(candidate_years):g} years"
            if candidate_years is not None
            else "configured profile"
        )
        reasons.append(
            f"experience compatible: candidate {candidate_label}; "
            f"job {experience_label}"
        )
    else:
        # Unknown experience is neutral for matching. The separate
        # alertability policy decides whether it can generate an alert.
        reasons.append("experience not stated in captured source data")

    threshold = int(config.get("match_threshold", 55))

    return result(score >= threshold and bool(role_hits), min(score, 100), reasons, exp_min, exp_max)


def _notification_evidence_details(
    job: dict[str, Any],
    details: dict[str, Any],
    config: dict[str, Any],
) -> dict[str, Any]:
    if not details.get("match"):
        return {"alertable": False, "reasons": ["not a profile match"]}

    quality = assess_job_description(
        job.get("description"),
        title=str(job.get("title") or ""),
        company=str(job.get("company") or ""),
        source_details=_job_source_details(job),
    )
    if quality["status"] != "complete":
        return {"alertable": False, "reasons": ["waiting for a complete job description"]}

    preferred_modes = {
        {"on-site": "onsite"}.get(str(value).strip().casefold(), str(value).strip().casefold())
        for value in config.get("work_modes", [])
    }
    job_mode = _feed_work_mode(
        str(job.get("description") or ""),
        _job_source_details(job),
        str(job.get("location") or ""),
    )
    all_modes = {"remote", "hybrid", "onsite"}
    if preferred_modes and not job_mode and preferred_modes != all_modes:
        return {"alertable": False, "reasons": ["waiting for a source-stated work mode"]}

    return {"alertable": True, "reasons": ["source evidence is sufficient for notification"]}


def alertability_details(job: dict[str, Any], details: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    if not details["match"]:
        return {"alertable": False, "reasons": ["not a profile match"]}

    if not config.get("notifications_enabled", True):
        return {"alertable": False, "reasons": ["Telegram notifications disabled"]}

    if job.get("source") == "instahyre" and not instahyre_details.has_complete_detail(
        str(job.get("description") or ""), _job_source_details(job)
    ):
        return {"alertable": False, "reasons": ["waiting for the verified Instahyre job description"]}

    evidence = _notification_evidence_details(job, details, config)
    if not evidence["alertable"]:
        return evidence

    if job.get("source") in public_job_boards.LABELS and not job.get("description"):
        return {"alertable": False, "reasons": ["waiting for the employer job description"]}

    if job.get("source") == "instahyre":
        if not instahyre_details.has_complete_detail(
            str(job.get("description") or ""), _job_source_details(job)
        ):
            return {"alertable": False, "reasons": ["waiting for the verified Instahyre job description"]}
        if (
            job.get("experience_provenance") not in {"description", "employer_stated"}
            or (job.get("experience_min_years") is None and job.get("experience_max_years") is None)
            or (job.get("experience_extraction_version") or 0) < instahyre_details.MIN_EXPERIENCE_EXTRACTION_VERSION
        ):
            return {"alertable": False, "reasons": ["waiting for source-backed Instahyre experience"]}

    return {"alertable": True, "reasons": ["passes match threshold and notification policy"]}




def likely_match(job: dict[str, Any]) -> bool:
    return bool(match_details(job)["match"])


class LinkedInRateLimitCooldown(RuntimeError):
    """Raised when a previous LinkedIn HTTP 429 is still in its cooldown window."""


def _linkedin_cooldown_remaining() -> float:
    return max(0.0, linkedin_rate_limited_until_monotonic - time.monotonic())


def _retry_after_seconds(response: requests.Response) -> float | None:
    raw = str(getattr(response, "headers", {}).get("Retry-After", "") or "").strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(raw)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return max(0.0, (parsed.astimezone(UTC) - now()).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None



def _set_workday_rate_limit(response: requests.Response) -> int:
    """Record a conservative source-wide Workday cooldown from a 429 response."""
    return _set_source_rate_limit(
        "workday", response,
        default_seconds=WORKDAY_DEFAULT_429_COOLDOWN_SECONDS,
        maximum_seconds=WORKDAY_MAX_429_COOLDOWN_SECONDS,
    )


def _workday_cooldown_remaining() -> float:
    return _source_cooldown_remaining("workday")


def _set_source_rate_limit(
    source: str,
    response: requests.Response,
    *,
    default_seconds: int = 300,
    maximum_seconds: int = 3600,
) -> int:
    """Persist a conservative source-wide Retry-After cooldown in runtime state."""
    retry_after = _retry_after_seconds(response)
    requested = default_seconds if retry_after is None else max(60, retry_after)
    cooldown_seconds = int(min(maximum_seconds, requested))
    runtime = source_state.setdefault(source, {})
    runtime["rate_limit_retry_after_seconds"] = retry_after
    runtime["rate_limit_cooldown_seconds"] = cooldown_seconds
    runtime["rate_limit_detected_at"] = iso(now())
    runtime["rate_limited_until_monotonic"] = time.monotonic() + cooldown_seconds
    runtime["rate_limited_until"] = iso(now() + dt.timedelta(seconds=cooldown_seconds))
    log.warning("%s: HTTP 429; pausing source requests for %ss", source, cooldown_seconds)
    return cooldown_seconds


def _source_cooldown_remaining(source: str) -> float:
    return max(
        0.0,
        float(source_state.get(source, {}).get("rate_limited_until_monotonic", 0.0))
        - time.monotonic(),
    )


def restore_source_rate_limit_state(source: str) -> None:
    """Restore one source's last persisted HTTP 429 cooldown after restart."""
    runtime = source_state.setdefault(source, {})
    try:
        with DB_LOCK, connect_sqlite(DB_PATH) as conn:
            row = conn.execute(
                "SELECT http_status,rate_limit_detected_at,finished_at,cooldown_seconds,retry_after_seconds "
                "FROM source_runs WHERE source=? ORDER BY id DESC LIMIT 1", (source,)
            ).fetchone()
    except sqlite3.Error:
        log.exception("%s: unable to restore persisted 429 cooldown", source)
        return
    if not row or int(row[0] or 0) != 429:
        for key in ("rate_limited_until", "rate_limited_until_monotonic", "rate_limit_cooldown_seconds", "rate_limit_retry_after_seconds", "rate_limit_detected_at"):
            runtime.pop(key, None)
        return
    detected_at = parse_relative(row[1] or row[2])
    if detected_at is None:
        log.warning("%s: skipped invalid persisted rate-limit timestamp", source)
        return
    maximum_cooldown = 21_600 if source == "theirstack_api" else 3600
    cooldown_seconds = max(60, min(maximum_cooldown, int(row[3] or 300)))
    remaining = max(0.0, cooldown_seconds - max(0.0, (now() - detected_at).total_seconds()))
    runtime["rate_limit_detected_at"] = iso(detected_at)
    runtime["rate_limit_cooldown_seconds"] = cooldown_seconds
    runtime["rate_limit_retry_after_seconds"] = row[4]
    if remaining > 0:
        runtime["rate_limited_until"] = iso(now() + dt.timedelta(seconds=remaining))
        runtime["rate_limited_until_monotonic"] = time.monotonic() + remaining
        log.warning("%s: restored persisted 429 cooldown; remaining=%ss", source, int(remaining))
    else:
        runtime.pop("rate_limited_until", None)
        runtime.pop("rate_limited_until_monotonic", None)


def _source_run_error_metadata(exc: Exception) -> dict[str, Any]:
    """Return safe, structured error details without persisting exception URLs or secrets."""
    response = getattr(exc, "response", None)
    raw_status = getattr(response, "status_code", None)
    try:
        http_status = int(raw_status) if raw_status is not None else None
    except (TypeError, ValueError):
        http_status = None
    retry_after_seconds = _retry_after_seconds(response) if response is not None else None
    rate_limited = http_status == 429 or isinstance(exc, LinkedInRateLimitCooldown)
    if http_status is not None:
        safe_error = f"HTTP {http_status}"
    else:
        safe_error = type(exc).__name__
    return {
        "error": safe_error,
        "error_type": type(exc).__name__,
        "http_status": http_status,
        "retry_after_seconds": retry_after_seconds,
        "rate_limited": rate_limited,
    }


def _activate_linkedin_rate_limit(response: requests.Response) -> float:
    """Back off globally when any LinkedIn endpoint returns HTTP 429."""
    global linkedin_rate_limited_until_monotonic
    global linkedin_last_rate_limit_monotonic
    global linkedin_rate_limit_streak, linkedin_rate_limit_generation

    remaining = _linkedin_cooldown_remaining()
    if remaining > 0:
        return remaining

    monotonic_now = time.monotonic()
    # Keep escalation across the long cooldowns used for repeated 429s.
    # A full 24 hours without another rate-limit response is required before
    # returning to the five-minute initial backoff.
    if (
        linkedin_last_rate_limit_monotonic
        and monotonic_now - linkedin_last_rate_limit_monotonic
        >= LINKEDIN_RATE_LIMIT_STREAK_RESET_SECONDS
    ):
        linkedin_rate_limit_streak = 0
    linkedin_rate_limit_streak += 1
    linkedin_last_rate_limit_monotonic = monotonic_now
    multiplier = 2 ** min(linkedin_rate_limit_streak - 1, 6)
    fallback = min(
        LINKEDIN_RATE_LIMIT_MAX_COOLDOWN_SECONDS,
        LINKEDIN_RATE_LIMIT_BASE_COOLDOWN_SECONDS * multiplier,
    )
    retry_after = _retry_after_seconds(response)
    cooldown = max(fallback, retry_after or 0.0)
    linkedin_rate_limited_until_monotonic = monotonic_now + cooldown
    linkedin_rate_limit_generation += 1

    until_utc = now() + dt.timedelta(seconds=cooldown)
    source_runtime = source_state.setdefault("linkedin", {})
    source_runtime["rate_limited_until"] = iso(until_utc)
    source_runtime["rate_limit_cooldown_seconds"] = int(cooldown)
    source_runtime["rate_limit_retry_after_seconds"] = retry_after
    source_runtime["rate_limit_detected_at"] = iso(until_utc - dt.timedelta(seconds=cooldown))
    log.warning(
        "linkedin: HTTP 429; pausing all LinkedIn HTTP requests for %ss "
        "(streak=%s, retry_after=%s)",
        int(cooldown),
        linkedin_rate_limit_streak,
        int(retry_after) if retry_after is not None else "not-provided",
    )
    return cooldown


def _linkedin_http_get(
    endpoint: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 25,
    retry_attempt: bool = False,
    allow_redirects: bool = True,
) -> requests.Response:
    """Serialize and pace all LinkedIn HTTP calls, including JD enrichment."""
    global linkedin_last_http_request_monotonic

    with linkedin_http_lock:
        remaining = _linkedin_cooldown_remaining()
        if remaining > 0:
            raise LinkedInRateLimitCooldown(
                f"LinkedIn HTTP cooldown active for {int(remaining)}s"
            )

        spacing = LINKEDIN_MIN_REQUEST_INTERVAL_SECONDS - (
            time.monotonic() - linkedin_last_http_request_monotonic
        )
        if spacing > 0:
            time.sleep(spacing)

        # Re-check after waiting in case another worker received a 429.
        remaining = _linkedin_cooldown_remaining()
        if remaining > 0:
            raise LinkedInRateLimitCooldown(
                f"LinkedIn HTTP cooldown active for {int(remaining)}s"
            )

        linkedin_last_http_request_monotonic = time.monotonic()
        response = _tracked_source_get(
            "linkedin",
            endpoint,
            params=params,
            headers=headers or UA,
            timeout=timeout,
            retry_attempt=retry_attempt,
            allow_redirects=allow_redirects,
        )
        if response.status_code == 429:
            _activate_linkedin_rate_limit(response)
            response.raise_for_status()
        return response


def _linkedin_request(endpoint: str, params: dict[str, Any]) -> requests.Response:
    for attempt in range(3):
        response = _linkedin_http_get(
            endpoint,
            params=params,
            headers=UA,
            timeout=25,
            retry_attempt=attempt > 0,
        )
        if response.status_code not in {500, 502, 503, 504}:
            response.raise_for_status()
            return response
        wait = min(30, 2 ** attempt * 2)
        retry_after = response.headers.get("Retry-After")
        if retry_after and retry_after.isdigit():
            wait = min(60, int(retry_after))
        time.sleep(wait)
    response.raise_for_status()
    return response


def _linkedin_parse_page(response: requests.Response) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    soup = BeautifulSoup(response.text, "html.parser")

    links = soup.select("a.base-card__full-link")
    if not links:
        links = soup.select('a[href*="/jobs/view/"]')

    seen_ids: set[str] = set()
    for link in links:
        card = link.find_parent("div", class_="base-card")
        if card is None:
            card = link.find_parent("li") or link

        title = card.select_one("h3.base-search-card__title")
        company = card.select_one("h4.base-search-card__subtitle")
        loc = card.select_one("span.job-search-card__location")
        posted = card.select_one("time")
        if not title:
            continue

        url = (link.get("href") or "").split("?")[0]
        source_id = _linkedin_job_id(url) or hashlib.sha1(url.encode()).hexdigest()[:20]
        if source_id in seen_ids:
            continue
        seen_ids.add(source_id)

        visible = posted.get_text(" ", strip=True) if posted else ""
        posted_at = parse_relative(visible)
        precision = "minute" if re.search(
            r"(just now|\d+\s*(?:minute|min|hour|hr)s?\s*ago)", visible.lower()
        ) else "date"
        if not posted_at and posted and posted.get("datetime"):
            posted_at = parse_relative(posted.get("datetime"))

        jobs.append({
            **normalize_job(
                "linkedin", source_id,
                company.get_text(" ", strip=True) if company else "",
                title.get_text(" ", strip=True),
                loc.get_text(" ", strip=True) if loc else "",
                url, posted_at, precision,
                card.get_text(" ", strip=True),
                source_details={
                    "description_is_excerpt": True,
                    "linkedin_listing_preview": True,
                },
            ),
            "needs_jd_enrichment": True,
        })

    return jobs

def _linkedin_search_page(query: str, location: str, start: int, fast: bool = True) -> list[dict[str, Any]]:
    endpoint = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
    params = {
        "keywords": query,
        "location": location,
        "f_TPR": LINKEDIN_FAST_TPR if fast else LINKEDIN_DEEP_TPR,
        "sortBy": "DD",
        "start": start,
    }
    # The fast lane must search the full LinkedIn result set. Restricting it
    # to Easy Apply jobs can postpone otherwise relevant fresh postings until
    # the slower deep scan, increasing discovery latency.
    response = _linkedin_request(endpoint, params)
    return _linkedin_parse_page(response)


def linkedin_collect(config: dict[str, Any]) -> list[dict[str, Any]]:
    global linkedin_last_deep_scan_at, linkedin_fast_target_cursor
    scan_started = time.monotonic()
    if _linkedin_cooldown_remaining() > 0:
        remaining = int(_linkedin_cooldown_remaining())
        log.info("linkedin scan skipped; rate-limit cooldown has %ss remaining", remaining)
        return []
    jobs: list[dict[str, Any]] = []
    last_deep = linkedin_last_deep_scan_at
    last_deep_at = parse_relative(last_deep) if last_deep else None
    # Save the request budget for fresh results and their descriptions while
    # recovering from a recent 429. The same quiet window resets backoff.
    recovering = (
        linkedin_rate_limit_streak > 0
        and scan_started - linkedin_last_rate_limit_monotonic < LINKEDIN_RATE_LIMIT_STREAK_RESET_SECONDS
    )
    do_deep = not recovering and (
        last_deep_at is None
        or (now() - last_deep_at).total_seconds() >= LINKEDIN_DEEP_SCAN_SECONDS
    )

    # Spread first-page searches over consecutive cycles to reduce HTTP 429s.
    # If a target is rate-limited, keep the cursor on that target for the first
    # retry after cooldown instead of skipping the unattempted targets in its batch.
    scan_locations = list(config.get("locations", []))
    scan_queries = list(config.get("linkedin_queries", []))
    all_fast_targets = [
        (query, location, 0, True)
        for query in scan_queries
        for location in scan_locations
    ]
    if all_fast_targets:
        batch_size = min(LINKEDIN_FAST_TARGETS_PER_SCAN, len(all_fast_targets))
        start_index = linkedin_fast_target_cursor % len(all_fast_targets)
        end_index = start_index + batch_size
        if end_index <= len(all_fast_targets):
            fast_targets = all_fast_targets[start_index:end_index]
        else:
            fast_targets = all_fast_targets[start_index:] + all_fast_targets[:end_index % len(all_fast_targets)]
        linkedin_fast_target_cursor = end_index % len(all_fast_targets)
    else:
        fast_targets = []
    # Deep pagination is limited to the same small batch of pairs as the fast
    # lane, rather than creating a full-size burst on top of it.
    failed_pages = 0
    rate_limited = False
    search_requests_attempted = 0

    def run_batch(
        targets: list[tuple[str, str, int, bool]],
        *,
        retry_rate_limited_fast_target: bool = False,
    ) -> None:
        global linkedin_fast_target_cursor
        nonlocal failed_pages, rate_limited, search_requests_attempted
        # Run in paced order. Do not queue more search requests once a 429 occurs.
        for attempted, (query, location, start, fast) in enumerate(targets, start=1):
            search_requests_attempted += 1
            try:
                page_jobs = _linkedin_search_page(query, location, start, fast)
                _record_source_page("linkedin", True)
                jobs.extend(page_jobs)
            except Exception as exc:
                _record_source_page("linkedin", False)
                failed_pages += 1
                response = getattr(exc, "response", None)
                status_code = getattr(response, "status_code", None)
                if status_code == 429:
                    if _linkedin_cooldown_remaining() <= 0:
                        _activate_linkedin_rate_limit(response)
                    rate_limited = True
                    if retry_rate_limited_fast_target and all_fast_targets:
                        rewind = len(targets) - attempted + 1
                        linkedin_fast_target_cursor = (
                            linkedin_fast_target_cursor - rewind
                        ) % len(all_fast_targets)
                    log.warning("linkedin search batch stopped after HTTP 429")
                    break
                if isinstance(exc, LinkedInRateLimitCooldown):
                    rate_limited = True
                    if retry_rate_limited_fast_target and all_fast_targets:
                        rewind = len(targets) - attempted + 1
                        linkedin_fast_target_cursor = (
                            linkedin_fast_target_cursor - rewind
                        ) % len(all_fast_targets)
                    log.info("linkedin search batch stopped; rate-limit cooldown is active")
                    break
                log.warning("linkedin page request failed: %r", exc)

    run_batch(fast_targets, retry_rate_limited_fast_target=True)
    deep_targets: list[tuple[str, str, int, bool]] = []

    # A 429 on the fast lane is a strong signal to reduce pressure. Do not
    # compound it with deep pagination in this same scan.
    if do_deep and not rate_limited:
        deep_targets = [
            (query, location, start, False)
            for query, location, _, _ in fast_targets
            for start in range(10, 10 + LINKEDIN_DEEP_PAGE_BATCH * 10, 10)
        ]
        run_batch(deep_targets)
        linkedin_last_deep_scan_at = iso(now())

    pending_jobs = _linkedin_pending_detail_jobs()
    unique_jobs: dict[str, dict[str, Any]] = {
        str(job["source_job_id"]): job for job in jobs
    }
    for pending in pending_jobs:
        source_job_id = str(pending.get("source_job_id") or "")
        if not source_job_id:
            continue
        if source_job_id in unique_jobs:
            unique_jobs[source_job_id]["_linkedin_retry_pending"] = True
            unique_jobs[source_job_id]["source_details"] = pending["source_details"]
        else:
            pending["_linkedin_retry_pending"] = True
            unique_jobs[source_job_id] = pending
    jobs = list(unique_jobs.values())
    log.info(
        "linkedin discovery scan: queries=%s locations=%s requests_attempted=%s "
        "deep=%s unique_jobs=%s failed_requests=%s elapsed=%.1fs",
        len(scan_queries),
        len(scan_locations),
        search_requests_attempted,
        do_deep,
        len(jobs),
        failed_pages,
        time.monotonic() - scan_started,
    )

    detail_states = _linkedin_existing_detail_states([
        str(job.get("source_job_id") or "") for job in jobs
    ])
    for job in jobs:
        state = detail_states.get(str(job.get("source_job_id") or ""))
        if not state:
            continue
        existing_details = state.get("source_details") or {}
        current_details = job.get("source_details") or {}
        if isinstance(existing_details, dict):
            job["source_details"] = {**current_details, **existing_details}
        status = str(job.get("source_details", {}).get("linkedin_detail_fetch_status") or "").lower()
        retry_at = parse_relative(job.get("source_details", {}).get("linkedin_detail_retry_at"))
        if status == "fetched" or (retry_at and retry_at > now()):
            job.pop("needs_jd_enrichment", None)

    # Enrich independently of the final match threshold. LinkedIn's search
    # card often omits the JD skills needed to classify an otherwise-vague
    # title. Keep hard exclusions, location misses, and explicit experience
    # mismatches out of the detail-request budget.
    candidates = []
    detail_cooldown_remaining = _linkedin_cooldown_remaining()
    for job in jobs:
        if not job.get("needs_jd_enrichment"):
            continue
        combined = f"{job.get('title', '')} {job.get('description', '')}"
        labeled_experience = extract_linkedin_labeled_experience(combined)
        if labeled_experience != (None, None):
            job["jd_experience_min_years"] = labeled_experience[0]
            job["jd_experience_max_years"] = labeled_experience[1]
        preliminary = match_details(job, config)
        hard_mismatch_prefixes = (
            "excluded title",
            "excluded role/category",
            "location outside configured targets",
            "experience minimum ",
            "job maximum experience ",
            "experience range exceeds configured maximum",
        )
        hard_mismatch = any(
            str(reason).lower().startswith(hard_mismatch_prefixes)
            for reason in preliminary.get("reasons", [])
        )
        if not hard_mismatch:
            # One detail request is allowed per source scan. Prefer likely
            # profile matches, then inspect the newest vague titles so JD
            # skills can recover category matches on this very ingestion pass.
            job["_linkedin_detail_match_priority"] = 0 if preliminary["match"] else 1
            candidates.append(job)

    candidates.sort(key=lambda job: (
        bool(job.get("_linkedin_retry_pending")),
        int(job.get("_linkedin_detail_match_priority", 1)),
        -(parse_relative(job.get("source_posted_at")) or dt.datetime.min.replace(tzinfo=UTC)).timestamp(),
    ))
    candidates = candidates[:LINKEDIN_DETAIL_JOBS_PER_SCAN]
    for job in candidates:
        job.pop("_linkedin_detail_match_priority", None)

    with ThreadPoolExecutor(max_workers=LINKEDIN_DETAIL_WORKERS) as executor:
        futures = [executor.submit(enrich_linkedin_job, job) for job in candidates]
        for future in as_completed(futures):
            try:
                future.result()
            except LinkedInRateLimitCooldown:
                log.info("linkedin JD enrichment skipped; rate-limit cooldown is active")
            except Exception as exc:
                log.warning("linkedin JD enrichment failed: %r", exc)

    return jobs

# The public relay repository contains only the Naukri feed and its small
# scheduled collector workflow. The main application repository stays private.
NAUKRI_RELAY_URL = (
    "https://raw.githubusercontent.com/AvinashBhalla/"
    "job-beeper-naukri-relay/naukri-relay/dashboard/data/naukri_relay.json"
)
NAUKRI_RELAY_MAX_AGE_SECONDS = 15 * 60
NAUKRI_RELAY_FUTURE_TOLERANCE_SECONDS = 5 * 60
NAUKRI_LOCAL_RELAY_MAX_BYTES = 8 * 1024 * 1024


def _record_naukri_feed_state(
    feed_updated_at: dt.datetime,
    observed_at: dt.datetime,
    feed_age_seconds: float,
    jobs_count: int,
    payload_sha256: str,
) -> bool:
    with db_lock, connect_sqlite(DB_PATH) as conn:
        previous = conn.execute(
            "SELECT payload_sha256 FROM source_feed_state WHERE source='naukri'"
        ).fetchone()
        unchanged = bool(previous and previous[0] == payload_sha256)
        conn.execute(
            """
            INSERT INTO source_feed_state(
                source, feed_updated_at, last_observed_at, feed_age_seconds,
                jobs_count, payload_sha256, snapshot_unchanged
            ) VALUES('naukri', ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source) DO UPDATE SET
                feed_updated_at=excluded.feed_updated_at,
                last_observed_at=excluded.last_observed_at,
                feed_age_seconds=excluded.feed_age_seconds,
                jobs_count=excluded.jobs_count,
                payload_sha256=excluded.payload_sha256,
                snapshot_unchanged=excluded.snapshot_unchanged
            """,
            (
                iso(feed_updated_at),
                iso(observed_at),
                max(0.0, float(feed_age_seconds)),
                int(jobs_count),
                payload_sha256,
                int(unchanged),
            ),
        )
        conn.commit()
    return unchanged




def _fetch_naukri_public_relay() -> requests.Response:
    relay_headers = {**UA, "Accept": "application/json"}
    response: requests.Response | None = None
    retryable_statuses = {429, 500, 502, 503, 504}
    for attempt in range(4):
        try:
            candidate = _tracked_source_get(
                "naukri",
                NAUKRI_RELAY_URL,
                params={"t": int(time.time())},
                headers=relay_headers,
                timeout=20,
                retry_attempt=attempt > 0,
            )
            if candidate.status_code in retryable_statuses:
                if attempt == 3:
                    candidate.raise_for_status()
                wait = min(8, 2 ** attempt)
                log.warning(
                    "naukri relay fetch returned HTTP %s; retrying in %ss",
                    candidate.status_code,
                    wait,
                )
                time.sleep(wait)
                continue
            candidate.raise_for_status()
            response = candidate
            break
        except requests.HTTPError:
            _record_source_page("naukri", False)
            raise
        except requests.RequestException:
            if attempt == 3:
                _record_source_page("naukri", False)
                raise
            wait = min(8, 2 ** attempt)
            log.warning("naukri relay network fetch failed; retrying in %ss", wait)
            time.sleep(wait)

    if response is None:
        _record_source_page("naukri", False)
        raise RuntimeError("Naukri relay fetch returned no response")
    return response


def _read_naukri_local_relay() -> Any:
    try:
        with Path(DB_PATH).with_name("naukri-relay.json").open("rb") as snapshot:
            data = snapshot.read(NAUKRI_LOCAL_RELAY_MAX_BYTES + 1)
    except OSError as exc:
        raise RuntimeError("Naukri local relay snapshot is unavailable") from exc
    if len(data) > NAUKRI_LOCAL_RELAY_MAX_BYTES:
        raise RuntimeError("Naukri local relay snapshot exceeds the size limit")
    return json.loads(data)


def naukri_collect() -> list[dict[str, Any]]:
    # Both relay transports use the same freshness and snapshot checks.
    local_relay = os.getenv("JOB_BEEPER_NAUKRI_RELAY_MODE") == "local"
    response = None if local_relay else _fetch_naukri_public_relay()
    try:
        payload = _read_naukri_local_relay() if local_relay else response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("Naukri relay payload must be a JSON object")

        relay_jobs = payload.get("jobs")
        if not isinstance(relay_jobs, list) or not relay_jobs:
            raise RuntimeError("Naukri relay snapshot is empty or has no jobs list")

        reported_count = payload.get("count")
        if reported_count is not None:
            try:
                reported_count = int(reported_count)
            except (TypeError, ValueError):
                raise RuntimeError("Naukri relay count is invalid")
            if reported_count != len(relay_jobs):
                raise RuntimeError("Naukri relay count does not match the snapshot")

        relay_collected_at = payload.get("updated_at")
        collected_at = parse_relative(relay_collected_at) if relay_collected_at else None
        if collected_at is None:
            raise RuntimeError("Naukri relay updated_at timestamp is missing or invalid")

        observed_at = now()
        feed_age_seconds = (observed_at - collected_at).total_seconds()
        if feed_age_seconds < -NAUKRI_RELAY_FUTURE_TOLERANCE_SECONDS:
            raise RuntimeError("Naukri relay timestamp is too far in the future")
        if feed_age_seconds > NAUKRI_RELAY_MAX_AGE_SECONDS:
            age_minutes = int(feed_age_seconds // 60)
            raise RuntimeError(
                f"Naukri relay snapshot is stale ({age_minutes} minutes old; "
                f"limit {NAUKRI_RELAY_MAX_AGE_SECONDS // 60} minutes)"
            )

        jobs: list[dict[str, Any]] = []
        for item in relay_jobs:
            if not isinstance(item, dict):
                continue
            source_id = str(item.get("id") or item.get("url") or "")
            url = str(item.get("url") or "")
            if not source_id or not url:
                continue

            posted_raw = item.get("posted")
            posted_at = parse_relative(str(posted_raw)) if posted_raw else None

            experience = item.get("experience")
            if not isinstance(experience, dict):
                experience = {}
            skills = item.get("skills_detected")
            if not isinstance(skills, list):
                skills = []
            description = str(item.get("description") or "")
            source_details = (
                dict(item.get("source_details"))
                if isinstance(item.get("source_details"), dict)
                else {}
            )
            experience_label = str(experience.get("label") or "").strip()
            if experience_label:
                source_details.setdefault("listing_experience", experience_label)
            cleaned_skills = clean_skills(skills)
            if cleaned_skills:
                source_details["key_skills"] = list(dict.fromkeys(
                    [*clean_skills(source_details.get("key_skills")), *cleaned_skills]
                ))
                source_details["key_skills_source"] = "naukri_relay"

            job = normalize_job(
                "naukri",
                source_id,
                str(item.get("company") or ""),
                str(item.get("title") or ""),
                str(item.get("jd_location") or item.get("location") or ""),
                url,
                posted_at,
                "date" if posted_at else "unknown",
                description,
                description_format=str(item.get("description_format") or "plain"),
                source_details=source_details,
            )
            # Relay observation timestamps are distinct from the employer's
            # posted date and are optional for older snapshots.
            first_observed_at = parse_relative(item.get("relay_first_observed_at"))
            last_observed_at = parse_relative(item.get("relay_last_observed_at"))
            future_limit = observed_at + dt.timedelta(
                seconds=NAUKRI_RELAY_FUTURE_TOLERANCE_SECONDS
            )
            if first_observed_at and first_observed_at > future_limit:
                first_observed_at = None
            if last_observed_at and last_observed_at > future_limit:
                last_observed_at = None
            if (
                first_observed_at
                and last_observed_at
                and first_observed_at > last_observed_at
            ):
                first_observed_at = None
                last_observed_at = None

            # Older published feed items have no per-job fields. In that case,
            # the previous snapshot-level timestamp is the best available
            # observation proxy, with its coarser precision documented.
            job["discovered_at"] = (
                iso(first_observed_at)
                or iso(collected_at)
                or job["discovered_at"]
            )
            job["last_seen_at"] = (
                iso(last_observed_at)
                or iso(collected_at)
                or job["discovered_at"]
            )
            job["discovery_latency_seconds"] = None
            jobs.append(job)

        if not jobs:
            raise RuntimeError("Naukri relay snapshot contains no valid job records")

        # The relay timestamp changes on every successful build; hash only
        # job content so a fresh build with identical listings is detectable.
        fingerprint_jobs = [
            {
                key: value
                for key, value in item.items()
                if key not in {"relay_last_observed_at"}
            }
            for item in relay_jobs
            if isinstance(item, dict)
        ]
        fingerprint_jobs.sort(
            key=lambda item: (str(item.get("id") or ""), str(item.get("url") or ""))
        )
        fingerprint = hashlib.sha256(
            json.dumps(fingerprint_jobs, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        unchanged = _record_naukri_feed_state(
            collected_at,
            observed_at,
            feed_age_seconds,
            len(jobs),
            fingerprint,
        )
        _record_source_page("naukri", True)
        log.info(
            "naukri relay snapshot accepted: jobs=%s age_seconds=%s unchanged=%s",
            len(jobs),
            round(max(0.0, feed_age_seconds)),
            unchanged,
        )
        return jobs
    except Exception:
        _record_source_page("naukri", False)
        raise

INSTAHYRE_PAGE_SIZE = 35
INSTAHYRE_MAX_PAGES_PER_SCAN = 4
INSTAHYRE_MAX_DETAIL_FETCHES_PER_SCAN = 4
INSTAHYRE_DETAIL_MIN_DESCRIPTION_CHARS = 800
INSTAHYRE_DETAIL_FAILURE_BACKOFF_SECONDS = 15 * 60
INSTAHYRE_DETAIL_ROBOTS_BACKOFF_SECONDS = 24 * 60 * 60
INSTAHYRE_DETAIL_FORBIDDEN_BACKOFF_SECONDS = 3 * 60 * 60


def _instahyre_search_location(config: dict[str, Any]) -> str:
    """Map profile location labels to Instahyre's accepted city names."""
    configured = config.get("locations", [])
    locations = configured if isinstance(configured, list) else []
    selected = next(
        (
            str(value).split(",")[0].strip()
            for value in locations
            if str(value).strip() and "remote" not in str(value).lower()
        ),
        "",
    )
    if not selected:
        selected = next(
            (str(value).split(",")[0].strip() for value in locations if str(value).strip()),
            "Bangalore",
        )
    if not selected:
        selected = "Bangalore"

    aliases = {
        "bengaluru": "Bangalore",
        "gurugram": "Gurgaon",
        "delhi": "Delhi / NCR",
        "remote": "Work From Home",
        "remote india": "Work From Home",
        "work from home": "Work From Home",
    }
    return aliases.get(selected.casefold(), selected)


def _instahyre_job_url_is_allowed(value: str) -> bool:
    try:
        parsed = urlsplit(str(value or ""))
        return bool(
            parsed.scheme.lower() == "https"
            and (parsed.hostname or "").lower().rstrip(".") in {
                "instahyre.com", "www.instahyre.com",
            }
            and parsed.port in (None, 443)
            and parsed.username is None
            and parsed.password is None
            and parsed.path.startswith("/job-")
        )
    except ValueError:
        return False


def _instahyre_extract_page_description(page_html: str) -> str:
    """Extract the full description from Instahyre's public job detail page."""
    if not isinstance(page_html, str) or not page_html.strip():
        return ""
    soup = BeautifulSoup(page_html, "html.parser")
    candidates: list[str] = []

    def collect_job_postings(value: Any) -> None:
        if isinstance(value, list):
            for child in value:
                collect_job_postings(child)
        elif isinstance(value, dict):
            kind = value.get("@type")
            kinds = kind if isinstance(kind, list) else [kind]
            if any(str(name).casefold() == "jobposting" for name in kinds):
                description = value.get("description")
                if isinstance(description, str):
                    candidates.append(description)
            for key in ("@graph", "mainEntity", "mainEntityOfPage"):
                if key in value:
                    collect_job_postings(value[key])

    for script in soup.select('script[type="application/ld+json"]'):
        try:
            collect_job_postings(json.loads(script.string or script.get_text()))
        except (TypeError, json.JSONDecodeError):
            continue

    for node in soup.select(
        ".profile-content.job-description, [itemprop='description'], "
        "[class*='job-description'], [class*='jobDescription']"
    ):
        candidates.append(str(node))
    meta_description = soup.select_one('meta[name="description"]')
    if meta_description and meta_description.get("content"):
        candidates.append(str(meta_description["content"]))

    readable = [description_to_text(candidate) for candidate in candidates]
    readable = [candidate for candidate in readable if candidate]
    return max(readable, key=len, default="")


def _instahyre_job_description(url: str) -> str:
    """Fetch a public Instahyre detail page, accepting only its job URLs."""
    if not _instahyre_job_url_is_allowed(url):
        return ""
    runtime = source_state.setdefault("instahyre", {})
    runtime.pop("detail_last_http_status", None)
    try:
        response = _tracked_source_get(
            "instahyre",
            url,
            headers={**UA, "Referer": "https://www.instahyre.com/"},
            timeout=20,
            allow_redirects=False,
        )
        runtime["detail_last_http_status"] = int(response.status_code)
        if 300 <= int(response.status_code) < 400:
            redirected_url = urljoin(url, str(response.headers.get("Location") or ""))
            if not _instahyre_job_url_is_allowed(redirected_url):
                _record_source_page("instahyre", False)
                return ""
            response = _tracked_source_get(
                "instahyre",
                redirected_url,
                headers={**UA, "Referer": "https://www.instahyre.com/"},
                timeout=20,
                allow_redirects=False,
            )
            runtime["detail_last_http_status"] = int(response.status_code)
        response.raise_for_status()
        description = _instahyre_extract_page_description(response.text)
        _record_source_page("instahyre", bool(description))
        return description
    except Exception as exc:
        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
        if status_code is not None:
            runtime["detail_last_http_status"] = int(status_code)
        _record_source_page("instahyre", False)
        log.info("Instahyre detail fetch failed (%s)", type(exc).__name__)
        return ""


def _instahyre_detail_backlog() -> list[dict[str, Any]]:
    """Load a small ordered set of persisted Instahyre listings needing detail enrichment."""
    if not Path(DB_PATH).exists():
        return []
    try:
        with connect_sqlite(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """SELECT * FROM jobs
                   WHERE source='instahyre'
                     AND length(COALESCE(description, '')) < ?
                   ORDER BY discovered_at ASC, id ASC
                   LIMIT 100""",
                (INSTAHYRE_DETAIL_MIN_DESCRIPTION_CHARS,),
            ).fetchall()
    except sqlite3.Error:
        log.info("Instahyre detail backlog could not be read", exc_info=True)
        return []

    backlog: list[dict[str, Any]] = []
    for row in rows:
        job = dict(row)
        job["source_job_id"] = str(job.get("source_job_id") or "")
        job["source_details"] = _job_source_details(job)
        backlog.append(job)
    return backlog


def _hydrate_instahyre_listings(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Enrich a bounded set of short Instahyre listings, reserving one slot for backlog."""
    if not jobs:
        return jobs

    runtime = source_state.setdefault("instahyre", {})
    persisted_backlog = _instahyre_detail_backlog()
    supplied_ids = {str(job.get("source_job_id") or "") for job in jobs}
    working_jobs = list(jobs)
    working_jobs.extend(
        job for job in persisted_backlog
        if str(job.get("source_job_id") or "") not in supplied_ids
    )
    if not working_jobs:
        return jobs

    persisted_ids = {
        str(job.get("source_job_id") or "") for job in persisted_backlog
    }
    short_indexes = [
        index for index, job in enumerate(working_jobs)
        if len(str(job.get("description") or "")) < INSTAHYRE_DETAIL_MIN_DESCRIPTION_CHARS
        and _instahyre_job_url_is_allowed(str(job.get("url") or ""))
        and _job_source_details(job).get("instahyre_detail_fetch_status") != "fetched"
        and not (
            (retry_at := parse_relative(
                _job_source_details(job).get("instahyre_detail_retry_at")
            ))
            and retry_at > now()
        )
    ]
    if not short_indexes:
        return jobs

    cursor = int(runtime.get("detail_fetch_cursor", 0) or 0) % len(working_jobs)
    rotated_indexes = list(range(cursor, len(working_jobs))) + list(range(cursor))
    fresh_indexes = [
        index for index in rotated_indexes
        if index in short_indexes
        and str(working_jobs[index].get("source_job_id") or "") not in persisted_ids
    ]
    backlog_indexes = [
        index for index in rotated_indexes
        if index in short_indexes
        if str(working_jobs[index].get("source_job_id") or "") in persisted_ids
    ]
    fresh_budget = INSTAHYRE_MAX_DETAIL_FETCHES_PER_SCAN - (1 if backlog_indexes else 0)
    selected_indexes = fresh_indexes[:max(0, fresh_budget)]
    if backlog_indexes and len(selected_indexes) < INSTAHYRE_MAX_DETAIL_FETCHES_PER_SCAN:
        selected_indexes.extend(backlog_indexes[:1])

    persisted_updates: list[dict[str, Any]] = []
    for index in selected_indexes:
        job = working_jobs[index]
        details = job.get("source_details")
        details = dict(details) if isinstance(details, dict) else {}
        retry_at = parse_relative(details.get("instahyre_detail_retry_at"))
        if retry_at and retry_at > now():
            continue

        url = str(job.get("url") or "")
        if not google_alerts_job_verifier._robots_allows(url):
            details["instahyre_detail_retry_at"] = iso(
                now() + dt.timedelta(seconds=INSTAHYRE_DETAIL_ROBOTS_BACKOFF_SECONDS)
            )
            job["source_details"] = details
            if str(job.get("source_job_id") or "") in persisted_ids:
                persisted_updates.append(job)
            continue

        runtime.pop("detail_last_http_status", None)
        detail_description = _instahyre_job_description(url)
        status_code = runtime.pop("detail_last_http_status", None)
        if len(detail_description) > len(str(job.get("description") or "")):
            job["description"] = detail_description
            details = merge_description_skills(
                {**details, "instahyre_detail_fetch_status": "fetched"},
                detail_description,
            )
            details.pop("instahyre_detail_retry_at", None)
        else:
            if status_code == 403:
                details["instahyre_detail_fetch_status"] = "blocked_http_403"
                backoff = INSTAHYRE_DETAIL_FORBIDDEN_BACKOFF_SECONDS
            else:
                details["instahyre_detail_fetch_status"] = "empty_or_unavailable"
                backoff = INSTAHYRE_DETAIL_FAILURE_BACKOFF_SECONDS
            details["instahyre_detail_retry_at"] = iso(
                now() + dt.timedelta(seconds=backoff)
            )
        job["source_details"] = details
        if str(job.get("source_job_id") or "") in persisted_ids:
            persisted_updates.append(job)

    if persisted_updates:
        upsert_jobs(persisted_updates, get_config())
    runtime["detail_fetch_cursor"] = (selected_indexes[-1] + 1) % len(working_jobs)
    return jobs


def instahyre_collect(config: dict[str, Any]) -> list[dict[str, Any]]:
    endpoint = "https://www.instahyre.com/api/v1/job_search/"
    location = _instahyre_search_location(config)
    jobs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    offset = 0

    for _page_number in range(INSTAHYRE_MAX_PAGES_PER_SCAN):
        params = {
            "jobLocations": location,
            "limit": INSTAHYRE_PAGE_SIZE,
            "offset": offset,
        }
        try:
            response = _tracked_source_get(
                "instahyre",
                endpoint,
                params=params,
                headers={**UA, "Referer": "https://www.instahyre.com/"},
                timeout=25,
            )
            response.raise_for_status()
            payload = response.json()
            next_page = None
            if isinstance(payload, list):
                items = payload
            elif isinstance(payload, dict):
                items = None
                for key in ("objects", "jobs", "jobDetails", "results", "data", "job_details"):
                    value = payload.get(key)
                    if isinstance(value, list):
                        items = value
                        break
                meta = payload.get("meta")
                if isinstance(meta, dict):
                    next_page = meta.get("next")
                if items is None:
                    raise ValueError("Instahyre response did not contain a jobs list")
            else:
                raise ValueError("Instahyre response was not a jobs list or object")
        except Exception:
            _record_source_page("instahyre", False)
            raise

        _record_source_page("instahyre", True)
        for item in items:
            if not isinstance(item, dict):
                continue
            source_id = item.get("jobId") or item.get("id") or item.get("jobID")
            if not source_id:
                continue
            source_id = str(source_id)
            if source_id in seen_ids:
                continue
            seen_ids.add(source_id)

            employer = item.get("employer")
            employer_name = (
                employer.get("company_name") or employer.get("name") or ""
                if isinstance(employer, dict)
                else ""
            )
            url = str(
                item.get("public_url") or item.get("url") or item.get("publicUrl")
                or item.get("jobUrl")
                or f"https://www.instahyre.com/job-{source_id}-"
            )
            posted_raw = item.get("postedAt") or item.get("posted_at") or item.get("postedDate")
            posted_at = parse_relative(str(posted_raw)) if posted_raw else None

            raw_location = item.get("location") or item.get("locations") or ""
            if isinstance(raw_location, dict):
                job_location = str(raw_location.get("name") or "")
            elif isinstance(raw_location, list):
                job_location = ", ".join(str(value) for value in raw_location if value)
            else:
                job_location = str(raw_location)

            description = str(
                item.get("description") or item.get("descriptionText") or ""
            ).strip()
            description_format = "plain"
            if re.search(r"<(?:p|ul|ol|li|br|div|h[1-6])\b", description, re.I):
                description = instahyre_details.description_to_markdown(
                    BeautifulSoup(description, "html.parser")
                )
                description_format = "markdown" if description else "plain"
            skills = clean_skills(item.get("keywords"))

            jobs.append(normalize_job(
                "instahyre",
                source_id,
                str(item.get("companyName") or item.get("company") or employer_name),
                str(item.get("title") or item.get("jobTitle") or item.get("candidate_title") or ""),
                job_location,
                url,
                posted_at,
                "minute" if posted_at else "unknown",
                description,
                description_format,
                source_details={"key_skills": skills} if skills else {},
            ))

        if not items or not next_page:
            break
        next_offset = offset + INSTAHYRE_PAGE_SIZE
        if isinstance(next_page, str):
            match = re.search(r"(?:[?&])offset=(\d+)", next_page)
            if match:
                next_offset = int(match.group(1))
        if next_offset <= offset:
            break
        offset = next_offset

    _hydrate_instahyre_listings(jobs)

    return jobs


# The active development boards already hold about 31 MiB of description
# strings alone. Leave room for their metadata without growing unbounded.
GREENHOUSE_SNAPSHOT_CACHE_BYTES = 48 * 1024 * 1024
_greenhouse_snapshots: OrderedDict[tuple, tuple[str, list[dict[str, Any]], int]] = OrderedDict()
_greenhouse_snapshot_lock = threading.Lock()


def _cache_greenhouse_snapshot(key: tuple, etag: str, jobs: list[dict[str, Any]]) -> None:
    with _greenhouse_snapshot_lock:
        _greenhouse_snapshots.pop(key, None)
        if not etag:
            return
        size = getsizeof(jobs) + sum(
            getsizeof(job) + sum(getsizeof(value) for value in job.values()) for job in jobs
        )
        if size > GREENHOUSE_SNAPSHOT_CACHE_BYTES:
            return
        _greenhouse_snapshots[key] = (
            etag, [{**job, "source_details": dict(job["source_details"])} for job in jobs], size,
        )
        while sum(entry[2] for entry in _greenhouse_snapshots.values()) > GREENHOUSE_SNAPSHOT_CACHE_BYTES:
            _greenhouse_snapshots.popitem(last=False)


def greenhouse_collect(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect public Greenhouse job-board postings for configured employers.

    Greenhouse's public Job Board GET endpoint does not require authentication.
    The documented updated_at field describes an update time, not necessarily
    the original posting time, so it is intentionally not mapped to source_posted_at.
    """
    boards = config.get("greenhouse_boards", [])
    if not isinstance(boards, list) or not boards:
        raise RuntimeError("Greenhouse is enabled but no public greenhouse_boards are configured")

    jobs: list[dict[str, Any]] = []
    successful_boards = 0
    failures: list[str] = []

    for board in boards:
        token = str(board.get("token") or "").strip() if isinstance(board, dict) else ""
        company = str(board.get("company") or "").strip() if isinstance(board, dict) else ""
        if not token or not company:
            _record_source_board("greenhouse", False)
            failures.append(f"{token or '<missing-token>'}: invalid board configuration")
            continue

        endpoint = f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs"
        cache_key = (token, company, board.get("registry_id"))
        headers = {**UA, "Accept": "application/json"}
        with _greenhouse_snapshot_lock:
            cached = _greenhouse_snapshots.get(cache_key)
            if cached:
                _greenhouse_snapshots.move_to_end(cache_key)
                headers["If-None-Match"] = cached[0]
        try:
            response = _tracked_source_get(
                "greenhouse",
                endpoint,
                params={"content": "true"},
                headers=headers,
                timeout=20,
            )
            response.raise_for_status()
            if response.status_code == 304:
                if not cached:
                    raise ValueError("Greenhouse returned 304 without a cached snapshot")
            else:
                payload = response.json()
                if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
                    raise ValueError("Greenhouse response did not contain a jobs list")
            successful_boards += 1
            _record_source_board("greenhouse", True)
        except Exception as exc:
            _record_source_board("greenhouse", False)
            failures.append(f"{token}: {exc!r}")
            log.warning("greenhouse: board=%s failed: %r", token, exc)
            continue

        if response.status_code == 304:
            observed_at = now()
            observed_text = iso(observed_at)
            # Replay the exact current inventory so normal ingestion still
            # updates last_seen_at and applies baseline and alert rules.
            for job in cached[1]:
                posted_at = job["source_posted_at"]
                jobs.append({
                    **job, "discovered_at": observed_text,
                    "discovery_latency_seconds": (
                        max(0, int((observed_at - dt.datetime.fromisoformat(posted_at)).total_seconds()))
                        if posted_at and job["posted_precision"] == "minute" else None
                    ),
                    "source_details": dict(job["source_details"]),
                })
            continue

        board_jobs = []
        seen_ids = set()
        cacheable = True
        for item in payload["jobs"]:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            title = str(item.get("title") or "").strip()
            url = str(item.get("absolute_url") or "").strip()
            if raw_id is None or not title or not url:
                continue

            source_id = f"gh-{token}-{raw_id}"
            if source_id in seen_ids:
                continue
            seen_ids.add(source_id)

            raw_location = item.get("location")
            if isinstance(raw_location, dict):
                location = str(raw_location.get("name") or "").strip()
            elif isinstance(raw_location, str):
                location = raw_location.strip()
            else:
                location = ""

            if not location:
                offices = item.get("offices") or []
                office_names = []
                if isinstance(offices, list):
                    for office in offices:
                        if not isinstance(office, dict):
                            continue
                        label = str(office.get("location") or office.get("name") or "").strip()
                        if label and label not in office_names:
                            office_names.append(label)
                location = ", ".join(office_names)

            description = str(item.get("content") or "")
            departments = item.get("departments") or []
            department_names = [
                str(dept.get("name")).strip()
                for dept in departments
                if isinstance(dept, dict) and str(dept.get("name") or "").strip()
            ] if isinstance(departments, list) else []
            if department_names:
                description = f"{description} Department: {', '.join(department_names)}".strip()

            # first_published records when the job post first went live.
            # Never substitute updated_at, which may reflect a later edit.
            published_raw = item.get("first_published")
            published_at = (
                parse_relative(str(published_raw))
                if published_raw not in (None, "")
                else None
            )
            if published_at is None:
                posted_precision = "unknown"
            elif isinstance(published_raw, str) and re.search(
                r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", published_raw
            ):
                posted_precision = "minute"
            else:
                posted_precision = "date"

            job = normalize_job(
                "greenhouse",
                source_id,
                company,
                title,
                location,
                url,
                published_at,
                posted_precision,
                description,
                description_format="html",
                source_details={"board_registry_id": board.get("registry_id"), "board_key": token.lower()},
            )
            if published_at is not None and job["source_posted_at"] is None:
                cacheable = False  # Let a future timestamp be reconsidered on the next poll.
            board_jobs.append(job)

        etag = getattr(response, "headers", {}).get("ETag", "") if cacheable else ""
        _cache_greenhouse_snapshot(cache_key, etag, board_jobs)
        jobs.extend(board_jobs)

    if successful_boards == 0:
        details = "; ".join(failures) or "no valid boards configured"
        raise RuntimeError(f"All configured Greenhouse boards failed: {details}")

    unique_jobs = {}
    for job in jobs:
        unique_jobs.setdefault(job["source_job_id"], job)
    if failures:
        log.warning(
            "greenhouse: partial board failures=%s successful_boards=%s",
            len(failures),
            successful_boards,
        )
    log.info(
        "greenhouse: boards=%s successful=%s failed=%s jobs=%s",
        len(boards),
        successful_boards,
        len(failures),
        len(unique_jobs),
    )
    return list(unique_jobs.values())


def _parse_ashby_published_at(value: Any) -> tuple[dt.datetime | None, str]:
    """Parse Ashby's publishedAt field; missing or malformed values stay unknown."""
    if not isinstance(value, str) or not value.strip():
        return None, "unknown"
    raw = value.strip()
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        parsed = parsed.astimezone(UTC)
    except (OverflowError, OSError, TypeError, ValueError):
        return None, "unknown"
    precision = "minute" if re.search(r"\d{2}:\d{2}", raw) else "date"
    return parsed, precision


def ashby_collect(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect an explicit allowlist of public Ashby boards with bounded requests."""
    boards = config.get("ashby_boards", [])
    if not isinstance(boards, list) or not boards:
        raise RuntimeError("Ashby is enabled but no public ashby_boards are configured")

    jobs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    successful_boards = 0
    failures: list[str] = []

    for board in boards:
        name = str(board.get("board") or "").strip() if isinstance(board, dict) else ""
        company = str(board.get("company") or "").strip() if isinstance(board, dict) else ""
        if not company or not ASHBY_BOARD_NAME_RE.fullmatch(name):
            _record_source_board("ashby", False)
            failures.append(f"{name or '<missing-board>'}: invalid board configuration")
            continue

        endpoint = f"https://api.ashbyhq.com/posting-api/job-board/{name}"
        try:
            response = _tracked_source_get(
                "ashby", endpoint, headers={**UA, "Accept": "application/json"}, timeout=15
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
                raise ValueError("Ashby response did not contain a jobs list")
            successful_boards += 1
            _record_source_board("ashby", True)
        except Exception as exc:
            _record_source_board("ashby", False)
            failures.append(f"{name}: {type(exc).__name__}")
            log.warning("ashby: board=%s failed error_type=%s", name, type(exc).__name__)
            continue

        for item in payload["jobs"]:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            title = item.get("title")
            url = next((
                value.strip() for value in (item.get("applyUrl"), item.get("jobUrl"))
                if isinstance(value, str) and value.strip().lower().startswith("https://")
            ), "")
            if raw_id in (None, "") or not isinstance(title, str) or not title.strip():
                continue
            if not url:
                continue

            source_id = f"ashby-{name}-{raw_id}"
            if source_id in seen_ids:
                continue
            seen_ids.add(source_id)

            location_value = item.get("location")
            if isinstance(location_value, dict):
                location = str(location_value.get("name") or "").strip()
            elif isinstance(location_value, str):
                location = location_value.strip()
            else:
                location = ""
            if not location:
                location = str(item.get("locationName") or "").strip()

            html_description = item.get("descriptionHtml")
            plain_description = item.get("descriptionPlain")
            if isinstance(html_description, str) and html_description.strip():
                description, description_format = html_description, "html"
            else:
                description = plain_description.strip() if isinstance(plain_description, str) else ""
                description_format = "plain"

            published_at, posted_precision = _parse_ashby_published_at(item.get("publishedAt"))
            try:
                jobs.append(normalize_job(
                    "ashby", source_id, company, title.strip(), location,
                    url, published_at, posted_precision, description,
                    description_format=description_format,
                    source_details={"board_registry_id": board.get("registry_id"), "board_key": name.lower()},
                ))
            except (TypeError, ValueError) as exc:
                log.warning("ashby: board=%s skipped malformed job error_type=%s", name, type(exc).__name__)

    if successful_boards == 0:
        details = "; ".join(failures) or "no valid boards configured"
        raise RuntimeError(f"All configured Ashby boards failed: {details}")
    if failures:
        log.warning("ashby: partial board failures=%s successful_boards=%s", len(failures), successful_boards)
    log.info(
        "ashby: boards=%s successful=%s failed=%s jobs=%s timestamped=%s",
        len(boards), successful_boards, len(failures), len(jobs),
        sum(1 for job in jobs if job.get("source_posted_at")),
    )
    return jobs


def _lever_public_url(value: Any, *, site: str, instance: str, posting_id: str) -> str:
    """Accept only a Lever-hosted posting URL; derive its canonical public URL otherwise."""
    allowed_host = "jobs.eu.lever.co" if instance == "eu" else "jobs.lever.co"
    if isinstance(value, str) and value.strip():
        parsed = urlsplit(value.strip())
        expected_prefix = f"/{site}/"
        relative_path = unquote(parsed.path[len(expected_prefix):]) if parsed.path.startswith(expected_prefix) else ""
        path_segments = relative_path.split("/")
        if (
            parsed.scheme.lower() == "https"
            and parsed.hostname
            and parsed.hostname.lower() == allowed_host
            and parsed.port in (None, 443)
            and parsed.username is None
            and parsed.password is None
            and bool(relative_path)
            and all(segment not in {"", ".", ".."} for segment in path_segments)
            and "\\" not in relative_path
            and parsed.query == ""
            and parsed.fragment == ""
        ):
            return value.strip()
    return f"https://{allowed_host}/{site}/{posting_id}"


def _normalize_lever_posting(
    item: dict[str, Any],
    *,
    site: str,
    company: str,
    instance: str,
    registry_id: int | None = None,
) -> dict[str, Any] | None:
    raw_id = item.get("id")
    title = item.get("text")
    if raw_id in (None, "") or not isinstance(title, str) or not title.strip():
        return None

    posting_id = str(raw_id).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", posting_id):
        return None
    source_id = f"lever-{instance}-{site}-{posting_id}"
    hosted_url = _lever_public_url(
        item.get("hostedUrl"),
        site=site,
        instance=instance,
        posting_id=posting_id,
    )

    categories = item.get("categories")
    if not isinstance(categories, dict):
        categories = {}
    locations = categories.get("allLocations")
    location_values = (
        [value.strip() for value in locations if isinstance(value, str) and value.strip()]
        if isinstance(locations, list)
        else []
    )
    primary_location = categories.get("location")
    location = (
        primary_location.strip()
        if isinstance(primary_location, str) and primary_location.strip()
        else ", ".join(dict.fromkeys(location_values))
    )

    plain_description = item.get("descriptionPlain")
    if isinstance(plain_description, str) and plain_description.strip():
        description = plain_description.strip()
        description_format = "plain"
    else:
        html_description = item.get("description") or item.get("descriptionBody")
        description = description_to_markdown(
            BeautifulSoup(html_lib.unescape(html_description), "html.parser")
        ) if isinstance(html_description, str) else ""
        description_format = "markdown" if description else "plain"

    extra_lines: list[str] = []
    for field, label in (
        ("team", "Team"),
        ("department", "Department"),
        ("commitment", "Commitment"),
        ("level", "Level"),
    ):
        value = categories.get(field)
        if isinstance(value, str) and value.strip():
            extra_lines.append(f"{label}: {value.strip()}")

    workplace_type = item.get("workplaceType")
    if isinstance(workplace_type, str) and workplace_type.strip():
        extra_lines.append(f"Workplace type: {workplace_type.strip()}")

    sections = item.get("lists")
    if isinstance(sections, list):
        for section in sections:
            if not isinstance(section, dict):
                continue
            section_name = str(section.get("text") or "").strip()
            section_html = section.get("content")
            section_text = (
                description_to_markdown(
                    BeautifulSoup(html_lib.unescape(section_html), "html.parser")
                )
                if isinstance(section_html, str)
                else ""
            )
            if section_name or section_text:
                extra_lines.append(
                    f"### {section_name}\n\n{section_text}".strip()
                    if section_name and section_text
                    else section_name or section_text
                )
                if section_html and description_format == "plain":
                    description_format = "markdown"

    if extra_lines:
        description = "\n".join(part for part in (description, *extra_lines) if part)

    salary_range = item.get("salaryRange")
    source_details = {
        "lever_instance": instance,
        "lever_site": site,
        "board_key": f"{instance}:{site}".lower(),
        "board_registry_id": registry_id,
        "team": categories.get("team"),
        "department": categories.get("department"),
        "commitment": categories.get("commitment"),
        "level": categories.get("level"),
        "workplace_type": workplace_type if isinstance(workplace_type, str) else None,
        "salary_range": salary_range if isinstance(salary_range, dict) else None,
    }
    return normalize_job(
        "lever",
        source_id,
        company,
        title.strip(),
        location,
        hosted_url,
        None,
        "unknown",
        description,
        description_format=description_format,
        source_details=source_details,
    )


def lever_collect(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect published postings from explicit Lever public-site allowlist entries.

    The public Postings API uses skip/limit pagination. No authentication or
    application endpoint is used. The v0 public field contract does not promise
    a trustworthy publication timestamp, so source_posted_at stays unknown.
    """
    boards = config.get("lever_boards", [])
    if not isinstance(boards, list) or not boards:
        raise RuntimeError("Lever is enabled but no public lever_boards are configured")
    if len(boards) > LEVER_MAX_BOARDS:
        raise RuntimeError("Lever board allowlist exceeds the configured safety limit")

    jobs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    successful_boards = 0
    failures: list[str] = []

    for board in boards:
        site = str(board.get("site") or "").strip() if isinstance(board, dict) else ""
        company = str(board.get("company") or "").strip() if isinstance(board, dict) else ""
        instance = str(board.get("instance") or "global").strip().lower() if isinstance(board, dict) else "global"
        if (
            not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", site)
            or not company
            or len(company) > 120
            or instance not in {"global", "eu"}
        ):
            _record_source_board("lever", False)
            failures.append(f"{site or '<missing-site>'}: invalid board configuration")
            continue

        api_host = "api.eu.lever.co" if instance == "eu" else "api.lever.co"
        endpoint = f"https://{api_host}/v0/postings/{site}"
        successful_pages = 0

        for page_number in range(LEVER_MAX_PAGES_PER_BOARD):
            try:
                response = _tracked_source_get(
                    "lever",
                    endpoint,
                    params={
                        "mode": "json",
                        "limit": LEVER_PAGE_SIZE,
                        "skip": page_number * LEVER_PAGE_SIZE,
                    },
                    headers={**UA, "Accept": "application/json"},
                    timeout=20,
                )
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, list):
                    raise ValueError("Lever response did not contain a postings list")
            except Exception as exc:
                _record_source_page("lever", False)
                failures.append(
                    f"{site} page {page_number + 1}: {type(exc).__name__}"
                )
                log.warning(
                    "lever: site=%s page=%s failed error_type=%s",
                    site,
                    page_number + 1,
                    type(exc).__name__,
                )
                break

            _record_source_page("lever", True)
            successful_pages += 1
            for item in payload:
                if not isinstance(item, dict):
                    continue
                job = _normalize_lever_posting(
                    item,
                    site=site,
                    company=company,
                    instance=instance,
                    registry_id=board.get("registry_id"),
                )
                if job and job["source_job_id"] not in seen_ids:
                    seen_ids.add(job["source_job_id"])
                    jobs.append(job)

            if len(payload) < LEVER_PAGE_SIZE:
                break
            if page_number == LEVER_MAX_PAGES_PER_BOARD - 1:
                log.warning(
                    "lever: site=%s reached bounded pagination cap pages=%s page_size=%s",
                    site,
                    LEVER_MAX_PAGES_PER_BOARD,
                    LEVER_PAGE_SIZE,
                )

        if successful_pages:
            successful_boards += 1
            _record_source_board("lever", True)
        else:
            _record_source_board("lever", False)

    if successful_boards == 0:
        details = "; ".join(failures) or "no valid boards configured"
        raise RuntimeError(f"All configured Lever boards failed: {details}")
    if failures:
        log.warning(
            "lever: partial board/page failures=%s successful_boards=%s",
            len(failures),
            successful_boards,
        )
    log.info(
        "lever: boards=%s successful=%s failed=%s jobs=%s timestamped=0 pages_cap=%s",
        len(boards),
        successful_boards,
        len(failures),
        len(jobs),
        LEVER_MAX_PAGES_PER_BOARD,
    )
    return jobs


def _workday_get_board_poll_state(board_key: str) -> dict[str, Any]:
    with connect_sqlite(DB_PATH) as conn:
        row = conn.execute(
            """SELECT next_inventory_offset,last_inventory_attempt_at,
                      last_full_inventory_at,reported_total,facets_json,
                      inventory_complete,truncated_reason,facet_queue_json,
                      active_facets_json,active_facet_depth,active_facet_query,
                      facet_partition_started
               FROM workday_board_poll_state WHERE board_key=?""",
            (board_key,),
        ).fetchone()
    if not row:
        return {
            "next_inventory_offset": WORKDAY_PAGE_SIZE,
            "last_inventory_attempt_at": None,
            "last_full_inventory_at": None,
            "reported_total": None,
            "facets": [],
            "inventory_complete": False,
            "truncated_reason": None,
            "facet_queue": [],
            "active_facets": {},
            "active_facet_depth": 0,
            "active_facet_query": False,
            "facet_partition_started": False,
        }
    try:
        facets = json.loads(row[4] or "[]")
        if not isinstance(facets, (list, dict)):
            facets = []
    except (TypeError, ValueError):
        facets = []
    try:
        facet_queue = json.loads(row[7] or "[]")
        if not isinstance(facet_queue, list):
            facet_queue = []
    except (TypeError, ValueError):
        facet_queue = []
    try:
        active_facets = json.loads(row[8] or "{}")
        if not isinstance(active_facets, dict):
            active_facets = {}
    except (TypeError, ValueError):
        active_facets = {}
    return {
        "next_inventory_offset": max(0, int(row[0] or 0)),
        "last_inventory_attempt_at": row[1],
        "last_full_inventory_at": row[2],
        "reported_total": row[3],
        "facets": facets,
        "inventory_complete": bool(row[5]),
        "truncated_reason": row[6],
        "facet_queue": facet_queue,
        "active_facets": active_facets,
        "active_facet_depth": max(0, int(row[9] or 0)),
        "active_facet_query": bool(row[10]),
        "facet_partition_started": bool(row[11]),
    }


def _workday_set_board_poll_state(board_key: str, state: dict[str, Any]) -> None:
    facets = state.get("facets")
    if not isinstance(facets, (list, dict)):
        facets = []
    facets_json = json.dumps(facets, ensure_ascii=False, separators=(",", ":"))[:16_000]
    facet_queue = state.get("facet_queue")
    if not isinstance(facet_queue, list):
        facet_queue = []
    facet_queue_json = json.dumps(facet_queue[:WORKDAY_MAX_FACET_PARTITIONS], ensure_ascii=False, separators=(",", ":"))
    if len(facet_queue_json) > 1_000_000:
        raise ValueError("Workday facet queue exceeded the persisted state size limit")
    active_facets = state.get("active_facets")
    if not isinstance(active_facets, dict):
        active_facets = {}
    active_facets_json = json.dumps(active_facets, ensure_ascii=False, separators=(",", ":"))[:16_000]
    reported_total = state.get("reported_total")
    if isinstance(reported_total, bool) or not isinstance(reported_total, int) or reported_total < 0:
        reported_total = None
    next_offset = state.get("next_inventory_offset", WORKDAY_PAGE_SIZE)
    if isinstance(next_offset, bool) or not isinstance(next_offset, int) or next_offset < 0:
        next_offset = WORKDAY_PAGE_SIZE
    with DB_LOCK, connect_sqlite(DB_PATH) as conn:
        conn.execute(
            """INSERT INTO workday_board_poll_state(
                   board_key,next_inventory_offset,last_inventory_attempt_at,
                   last_full_inventory_at,reported_total,facets_json,
                   inventory_complete,truncated_reason,facet_queue_json,
                   active_facets_json,active_facet_depth,active_facet_query,
                   facet_partition_started,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(board_key) DO UPDATE SET
                   next_inventory_offset=excluded.next_inventory_offset,
                   last_inventory_attempt_at=excluded.last_inventory_attempt_at,
                   last_full_inventory_at=excluded.last_full_inventory_at,
                   reported_total=excluded.reported_total,
                   facets_json=excluded.facets_json,
                   inventory_complete=excluded.inventory_complete,
                   truncated_reason=excluded.truncated_reason,
                   facet_queue_json=excluded.facet_queue_json,
                   active_facets_json=excluded.active_facets_json,
                   active_facet_depth=excluded.active_facet_depth,
                   active_facet_query=excluded.active_facet_query,
                   facet_partition_started=excluded.facet_partition_started,
                   updated_at=excluded.updated_at""",
            (
                board_key, next_offset, state.get("last_inventory_attempt_at"),
                state.get("last_full_inventory_at"), reported_total, facets_json,
                int(bool(state.get("inventory_complete"))),
                state.get("truncated_reason"), facet_queue_json, active_facets_json,
                max(0, min(int(state.get("active_facet_depth") or 0), WORKDAY_MAX_FACET_DEPTH)),
                int(bool(state.get("active_facet_query"))),
                int(bool(state.get("facet_partition_started"))), iso(now()),
            ),
        )
        conn.commit()


def _workday_commit_pending_board_states() -> None:
    pending = source_state.setdefault("workday", {}).pop("pending_board_states", {})
    if not isinstance(pending, dict):
        return
    for board_key, state in pending.items():
        if isinstance(board_key, str) and isinstance(state, dict):
            _workday_set_board_poll_state(board_key, state)


def _workday_pick_subdivision_facet(
    facets: Any, *, already_applied: set[str]
) -> tuple[str, list[tuple[str, int]]] | None:
    """Choose a Workday subdivision facet from the public response metadata."""
    if not isinstance(facets, list):
        return None
    by_param: dict[str, list[tuple[str, int]]] = {}
    for facet in facets[:100]:
        if not isinstance(facet, dict):
            continue
        param = facet.get("facetParameter")
        values = facet.get("values")
        if (
            not isinstance(param, str) or param not in WORKDAY_SUBDIVISION_FACETS
            or param in already_applied or not isinstance(values, list)
        ):
            continue
        seen: set[str] = set()
        items: list[tuple[str, int]] = []
        for value in values[:WORKDAY_MAX_FACET_PARTITIONS]:
            if not isinstance(value, dict):
                continue
            value_id = value.get("id")
            count = value.get("count")
            if isinstance(count, bool):
                continue
            try:
                parsed_count = int(count)
            except (TypeError, ValueError, OverflowError):
                continue
            if (
                not isinstance(value_id, str) or not value_id.strip()
                or len(value_id) > 200 or value_id in seen or parsed_count <= 0
            ):
                continue
            seen.add(value_id)
            items.append((value_id, parsed_count))
        if len(items) > 1:
            by_param[param] = items
    for preferred in WORKDAY_SUBDIVISION_FACETS:
        if preferred in by_param:
            return preferred, by_param[preferred]
    if by_param:
        return max(by_param.items(), key=lambda entry: len(entry[1]))
    return None


def _workday_facet_children(
    applied_facets: dict[str, list[str]], depth: int, facets: Any,
    queue_size: int,
) -> tuple[list[dict[str, Any]], str | None]:
    """Build bounded child queries for one capped Workday query."""
    if depth >= WORKDAY_MAX_FACET_DEPTH:
        return [], "workday_facet_depth_limit_reached"
    selected = _workday_pick_subdivision_facet(
        facets, already_applied=set(applied_facets)
    )
    if selected is None:
        return [], "workday_no_usable_subdivision_facet"
    param, values = selected
    remaining = WORKDAY_MAX_FACET_PARTITIONS - queue_size
    if remaining <= 0:
        return [], "workday_facet_partition_budget_reached"
    children = [
        {"applied_facets": {**applied_facets, param: [value_id]}, "depth": depth + 1}
        for value_id, _count in values[:remaining]
    ]
    overflow_reason = (
        "workday_facet_partition_budget_reached"
        if len(children) < len(values) else None
    )
    return children, overflow_reason


def _workday_inventory_is_due(state: dict[str, Any], current: dt.datetime) -> bool:
    if state.get("truncated_reason") and not state.get("facet_queue") and not state.get("active_facet_query"):
        return False
    last_attempt = state.get("last_inventory_attempt_at")
    if state.get("inventory_complete"):
        last_full = state.get("last_full_inventory_at")
        if not last_full:
            return False
        try:
            parsed = dt.datetime.fromisoformat(str(last_full).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
        except ValueError:
            parsed = current - dt.timedelta(seconds=WORKDAY_FULL_INVENTORY_REFRESH_SECONDS)
        return (current - parsed).total_seconds() >= WORKDAY_FULL_INVENTORY_REFRESH_SECONDS
    if not last_attempt:
        return True
    try:
        parsed = dt.datetime.fromisoformat(str(last_attempt).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
    except ValueError:
        return True
    return (current - parsed).total_seconds() >= WORKDAY_INVENTORY_PAGE_INTERVAL_SECONDS


def _workday_details_from_cache(board_url: str, postings: list) -> dict:
    urls = [
        board_url + item["externalPath"]
        for item in postings
        if isinstance(item, dict) and isinstance(item.get("externalPath"), str)
    ]
    if not urls or not Path(DB_PATH).exists():
        return {}
    placeholders = ",".join("?" for _ in urls)
    try:
        with connect_sqlite(DB_PATH) as conn:
            rows = conn.execute(
                f"""SELECT url,source_job_id,title,location,description,source_details_json,first_seen_at
                    FROM jobs WHERE source='workday' AND url IN ({placeholders}) AND description<>''""",
                urls,
            ).fetchall()
    except sqlite3.Error:
        return {}
    oldest = now() - dt.timedelta(hours=WORKDAY_DETAIL_REFRESH_HOURS)
    cache = {}
    for url, source_id, title, location, description, raw_details, first_seen in rows:
        try:
            details = json.loads(raw_details)
        except (TypeError, ValueError):
            continue
        if not isinstance(details, dict) or not details.get("details_fetched"):
            continue
        refreshed = parse_relative(details.get("details_fetched_at") or first_seen)
        if refreshed is not None and refreshed >= oldest:
            cache[url] = (source_id, title, location, description, details)
    return cache


def workday_collect(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect a bounded set of public Workday career-site postings.

    This uses the public candidate career-site CXS interface, not the authenticated
    Workday REST API. Boards must be explicitly allowlisted by real career URL.
    The first page is polled frequently; pagination and detail calls are bounded.
    """
    boards = config.get("workday_boards", [])
    if not isinstance(boards, list) or not boards:
        raise RuntimeError("Workday is enabled but no public workday_boards are configured")
    if len(boards) > WORKDAY_MAX_BOARDS:
        raise RuntimeError("Workday board allowlist exceeds the configured safety limit")

    jobs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_urls: set[str] = set()
    successful_boards = 0
    failures: list[str] = []
    headers = {**UA, "Accept": "application/json", "Content-Type": "application/json"}

    for board in boards:
        parsed_board = _parse_workday_board_url(
            board.get("url") if isinstance(board, dict) else None
        )
        company = str(board.get("company") or "").strip() if isinstance(board, dict) else ""
        if not parsed_board or not company:
            _record_source_board("workday", False)
            failures.append("invalid Workday public board configuration")
            continue

        host = parsed_board["host"]
        tenant = parsed_board["tenant"]
        site = parsed_board["site"]
        board_url = parsed_board["url"]
        list_endpoint = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
        successful_pages = 0
        details_attempted = 0
        details_fetched = 0
        board_jobs: list[dict[str, Any]] = []
        rate_limited = False
        board_key = f"{tenant}:{site}"
        poll_state = _workday_get_board_poll_state(board_key)
        inventory_due = _workday_inventory_is_due(poll_state, now())
        inventory_offset = int(poll_state.get("next_inventory_offset") or 0)
        facet_queue = list(poll_state.get("facet_queue") or [])
        active_facets = dict(poll_state.get("active_facets") or {})
        active_facet_depth = int(poll_state.get("active_facet_depth") or 0)
        active_facet_query = bool(poll_state.get("active_facet_query"))
        facet_partition_started = bool(poll_state.get("facet_partition_started"))
        if poll_state.get("inventory_complete") and inventory_due:
            # Weekly refresh starts a new root sweep; the freshness request below
            # will decide whether it remains linear or needs facet partitions.
            inventory_offset = WORKDAY_PAGE_SIZE
            facet_queue = []
            active_facets = {}
            active_facet_depth = 0
            active_facet_query = False
            facet_partition_started = False
            poll_state = {
                **poll_state,
                "inventory_complete": False,
                "truncated_reason": None,
                "facet_queue": [],
                "active_facets": {},
                "active_facet_depth": 0,
                "active_facet_query": False,
                "facet_partition_started": False,
            }
        # Resume a queued partition only when its throttle window is due.
        if inventory_due and facet_partition_started and not active_facet_query and facet_queue:
            task = facet_queue.pop(0)
            task_filters = task.get("applied_facets") if isinstance(task, dict) else None
            task_depth = task.get("depth") if isinstance(task, dict) else None
            if isinstance(task_filters, dict) and all(
                isinstance(key, str) and isinstance(value, list)
                and all(isinstance(item, str) for item in value)
                for key, value in task_filters.items()
            ):
                active_facets = task_filters
                active_facet_depth = max(1, min(int(task_depth or 1), WORKDAY_MAX_FACET_DEPTH))
                active_facet_query = True
                inventory_offset = 0
            else:
                poll_state = {**poll_state, "truncated_reason": "workday_invalid_facet_queue_entry"}
        page_specs = [(0, True, {})]
        inventory_spec_added = False
        if inventory_due and active_facet_query and WORKDAY_MAX_PAGES_PER_BOARD > 1:
            page_specs.append((inventory_offset, False, active_facets))
            inventory_spec_added = True
        reported_total = poll_state.get("reported_total")
        facets = poll_state.get("facets", [])
        inventory_state_update: dict[str, Any] | None = None
        inventory_attempt_at = iso(now()) or ""

        for page_number, (offset, freshness_page, request_facets) in enumerate(page_specs):
            payload = {
                "appliedFacets": request_facets,
                "limit": WORKDAY_PAGE_SIZE,
                "offset": offset,
                "searchText": "",
            }
            try:
                response = _tracked_source_post(
                    "workday", list_endpoint, json_body=payload, headers=headers, timeout=20
                )
                response.raise_for_status()
                data = response.json()
                postings = data.get("jobPostings") if isinstance(data, dict) else None
                if not isinstance(postings, list):
                    raise ValueError("Workday response did not contain jobPostings")
                if isinstance(data, dict):
                    raw_total = data.get("total")
                    if isinstance(raw_total, int) and not isinstance(raw_total, bool) and raw_total >= 0:
                        reported_total = raw_total
                    raw_facets = data.get("facets")
                    if isinstance(raw_facets, list):
                        facets = raw_facets[:100]
                    elif isinstance(raw_facets, dict):
                        facets = dict(list(raw_facets.items())[:100])
                successful_pages += 1
                _record_source_page("workday", True)

                if freshness_page and inventory_due and not facet_partition_started:
                    if reported_total == WORKDAY_INVENTORY_MAX_OFFSET:
                        children, partition_error = _workday_facet_children(
                            {}, 0, facets, len(facet_queue)
                        )
                        if children:
                            facet_queue.extend(children)
                            facet_partition_started = True
                            active_facets = {}
                            active_facet_depth = 0
                            active_facet_query = False
                            inventory_offset = 0
                            inventory_state_update = {
                                **poll_state,
                                "next_inventory_offset": 0,
                                "last_inventory_attempt_at": inventory_attempt_at,
                                "reported_total": reported_total,
                                "facets": facets,
                                "facet_queue": facet_queue,
                                "active_facets": {},
                                "active_facet_depth": 0,
                                "active_facet_query": False,
                                "facet_partition_started": True,
                                "inventory_complete": False,
                                "truncated_reason": partition_error,
                            }
                            log.info(
                                "workday: tenant=%s site=%s capped total=%s; queued %s facet partitions",
                                tenant, site, reported_total, len(facet_queue),
                            )
                            # Do not waste this cycle paginating the capped root
                            # query. The next scheduled inventory request starts
                            # at the first child partition.
                            inventory_spec_added = True
                        elif partition_error:
                            log.warning(
                                "workday: tenant=%s site=%s cannot subdivide capped root query reason=%s",
                                tenant, site, partition_error,
                            )
                    if (
                        not inventory_spec_added
                        and not facet_partition_started
                        and WORKDAY_MAX_PAGES_PER_BOARD > 1
                    ):
                        page_specs.append((max(WORKDAY_PAGE_SIZE, inventory_offset), False, {}))
                        inventory_spec_added = True
            except Exception as exc:
                _record_source_page("workday", False)
                failed_response = getattr(exc, "response", None)
                if not freshness_page:
                    # Failed inventory pages are throttled too. Keep the offset
                    # unchanged so the page is retried after the inventory cadence.
                    inventory_state_update = {
                        **poll_state,
                        "next_inventory_offset": inventory_offset,
                        "last_inventory_attempt_at": inventory_attempt_at,
                        "reported_total": reported_total,
                        "facets": facets,
                        "facet_queue": facet_queue,
                        "active_facets": active_facets,
                        "active_facet_depth": active_facet_depth,
                        "active_facet_query": active_facet_query,
                        "facet_partition_started": facet_partition_started,
                    }
                if getattr(failed_response, "status_code", None) == 429:
                    _set_workday_rate_limit(failed_response)
                    rate_limited = True
                    failures.append(f"{tenant}/{site} list rate limited")
                else:
                    failures.append(
                        f"{tenant}/{site} page offset {offset}: {type(exc).__name__}"
                    )
                log.warning(
                    "workday: tenant=%s site=%s page=%s failed error_type=%s",
                    tenant, site, page_number + 1, type(exc).__name__,
                )
                break

            detail_cache = _workday_details_from_cache(board_url, postings)
            for item in postings:
                if not isinstance(item, dict):
                    continue
                title = item.get("title")
                external_path = item.get("externalPath")
                if not isinstance(title, str) or not title.strip():
                    continue
                if not isinstance(external_path, str) or not external_path.startswith("/job/"):
                    continue
                try:
                    parsed_path = urlsplit(external_path)
                except ValueError:
                    continue
                if (
                    parsed_path.scheme or parsed_path.netloc or parsed_path.query
                    or parsed_path.fragment or parsed_path.path != external_path
                    or external_path.startswith("//") or "\\" in external_path
                    or any(part in {".", ".."} for part in external_path.split("/"))
                ):
                    continue

                bullet_fields = item.get("bulletFields")
                safe_bullet_fields = (
                    [str(value).strip() for value in bullet_fields
                     if isinstance(value, (str, int)) and str(value).strip()][:10]
                    if isinstance(bullet_fields, list) else []
                )

                job_url = board_url + external_path
                if job_url in seen_urls:
                    continue
                seen_urls.add(job_url)
                cached = detail_cache.get(job_url)
                if cached:
                    source_id, cached_title, location, description, details = cached
                    if source_id not in seen_ids:
                        seen_ids.add(source_id)
                        board_jobs.append(normalize_job(
                            "workday", source_id, company, cached_title, location, job_url,
                            None, "unknown", description,
                            source_details={
                                **details, "board_registry_id": board.get("registry_id"),
                                "posted_on_label": item.get("postedOn") or details.get("posted_on_label"),
                                "locations_text": item.get("locationsText"),
                                "listing_bullet_fields": safe_bullet_fields,
                            },
                        ))
                    continue

                detail_info: dict[str, Any] = {}
                # Detail retrieval does not depend on the administrator's role or
                # location filters; per-user evaluation happens after ingestion.
                if freshness_page and details_attempted < WORKDAY_MAX_DETAILS_PER_BOARD:
                    try:
                        if details_attempted:
                            time.sleep(WORKDAY_DETAIL_DELAY_SECONDS)
                        details_attempted += 1
                        detail_response = _tracked_source_get(
                            "workday",
                            f"https://{host}/wday/cxs/{tenant}/{site}{external_path}",
                            headers={**UA, "Accept": "application/json"},
                            timeout=20,
                        )
                        detail_response.raise_for_status()
                        detail_payload = detail_response.json()
                        candidate_info = (
                            detail_payload.get("jobPostingInfo")
                            if isinstance(detail_payload, dict) else None
                        )
                        if isinstance(candidate_info, dict):
                            detail_info = candidate_info
                        details_fetched += 1
                    except Exception as exc:
                        status_code = getattr(getattr(exc, "response", None), "status_code", None)
                        log.warning(
                            "workday: tenant=%s site=%s detail failed status=%s error_type=%s",
                            tenant, site, status_code, type(exc).__name__,
                        )
                        if status_code == 429:
                            _set_workday_rate_limit(exc.response)
                            rate_limited = True
                            failures.append(f"{tenant}/{site} detail rate limited")
                            break

                raw_requisition_id = (
                    detail_info.get("jobReqId")
                    or (safe_bullet_fields[0] if safe_bullet_fields else None)
                    or detail_info.get("jobPostingId")
                    or detail_info.get("id")
                    or external_path.rsplit("/", 1)[-1]
                )
                requisition_id = re.sub(
                    r"[^A-Za-z0-9_-]+", "-", str(raw_requisition_id)
                ).strip("-_")
                if not requisition_id:
                    continue
                source_id = f"workday-{tenant}-{site}-{requisition_id}"
                if source_id in seen_ids:
                    continue
                seen_ids.add(source_id)

                locations: list[str] = []
                primary_location = (
                    detail_info.get("location")
                    or detail_info.get("jobRequisitionLocation")
                    or (safe_bullet_fields[1] if len(safe_bullet_fields) > 1 else None)
                    or item.get("locationsText")
                )
                if isinstance(primary_location, dict):
                    primary_location = (
                        primary_location.get("descriptor")
                        or primary_location.get("name")
                    )
                if isinstance(primary_location, str) and primary_location.strip():
                    locations.append(primary_location.strip())
                extra_locations = detail_info.get("additionalLocations")
                # Keep the job's primary geography in the normalized location
                # field. Workplace/additional-location labels are retained as
                # source metadata so they cannot poison geographic matching.
                location = ", ".join(dict.fromkeys(
                    value for value in locations
                    if valid_location_option(value)
                ))

                raw_description = detail_info.get("jobDescription")
                description = (
                    html_lib.unescape(raw_description)
                    if isinstance(raw_description, str) else ""
                )
                details = {
                    "workday_tenant": tenant,
                    "workday_cluster": parsed_board["cluster"],
                    "workday_site": site,
                    "board_key": board_key.lower(),
                    "board_registry_id": board.get("registry_id"),
                    "requisition_id": requisition_id,
                    "job_posting_id": detail_info.get("jobPostingId"),
                    "posted_on_label": item.get("postedOn") or detail_info.get("postedOn"),
                    "locations_text": item.get("locationsText"),
                    "employment_type": detail_info.get("timeType"),
                    "start_date": detail_info.get("startDate"),
                    "additional_locations": (
                        extra_locations if isinstance(extra_locations, list) else []
                    ),
                    "details_fetched": bool(detail_info),
                    "details_fetched_at": iso(now()) if detail_info else None,
                    "listing_bullet_fields": safe_bullet_fields,
                }
                board_jobs.append(normalize_job(
                    "workday",
                    source_id,
                    company,
                    str(detail_info.get("title") or title).strip(),
                    location,
                    job_url,
                    None,
                    "unknown",
                    description,
                    description_format="html" if description else "plain",
                    source_details=details,
                ))

            if not freshness_page:
                next_offset = offset + WORKDAY_PAGE_SIZE
                truncated_reason = poll_state.get("truncated_reason")
                inventory_complete = False
                last_full_inventory_at = poll_state.get("last_full_inventory_at")
                next_active = active_facet_query
                next_active_facets = active_facets
                next_active_depth = active_facet_depth
                next_partition_started = facet_partition_started
                next_queue = list(facet_queue)

                # A capped filtered query may be subdivided again using a
                # different facet. Keep the request budget bounded: one page
                # every 15 minutes, no fan-out.
                if (
                    reported_total == WORKDAY_INVENTORY_MAX_OFFSET
                    and next_active
                ):
                    children, partition_error = _workday_facet_children(
                        next_active_facets,
                        next_active_depth,
                        facets,
                        len(next_queue),
                    )
                    if children:
                        next_queue.extend(children)
                        next_active = False
                        next_active_facets = {}
                        next_active_depth = 0
                        next_offset = 0
                        if partition_error:
                            truncated_reason = partition_error
                        log.info(
                            "workday: tenant=%s site=%s query facets=%s capped; queued %s child partitions",
                            tenant, site, sorted(active_facets), len(children),
                        )
                    elif partition_error:
                        truncated_reason = partition_error
                        # No more safe facets are available. Continue this leaf
                        # query to its 2,000-result ceiling, then leave the
                        # board explicitly truncated.
                        if offset >= WORKDAY_INVENTORY_MAX_OFFSET - WORKDAY_PAGE_SIZE:
                            next_active = False
                            next_offset = 0
                        else:
                            next_offset = offset + WORKDAY_PAGE_SIZE

                elif (
                    not next_partition_started
                    and reported_total == WORKDAY_INVENTORY_MAX_OFFSET
                    and not next_active
                ):
                    # Root query had no usable facets. An empty page before the
                    # reported cap is inconsistent and should stop conservatively.
                    if len(postings) < WORKDAY_PAGE_SIZE:
                        truncated_reason = truncated_reason or "empty_page_before_reported_total_cap_requires_review"
                        next_offset = 0
                    elif offset >= WORKDAY_INVENTORY_MAX_OFFSET - WORKDAY_PAGE_SIZE:
                        truncated_reason = truncated_reason or "workday_no_usable_subdivision_facet"
                        next_offset = 0
                    else:
                        next_offset = offset + WORKDAY_PAGE_SIZE

                elif len(postings) < WORKDAY_PAGE_SIZE:
                    if next_active:
                        next_active = False
                        next_active_facets = {}
                        next_active_depth = 0
                        next_offset = 0
                    elif not next_partition_started:
                        next_offset = 0
                        inventory_complete = True
                        last_full_inventory_at = inventory_attempt_at
                    else:
                        next_offset = 0

                elif isinstance(reported_total, int) and reported_total < WORKDAY_INVENTORY_MAX_OFFSET and next_offset >= reported_total:
                    if next_active:
                        next_active = False
                        next_active_facets = {}
                        next_active_depth = 0
                    elif not next_partition_started:
                        inventory_complete = True
                        last_full_inventory_at = inventory_attempt_at
                    next_offset = 0

                elif (
                    not next_partition_started
                    and isinstance(reported_total, int)
                    and reported_total < WORKDAY_INVENTORY_MAX_OFFSET
                    and next_offset < reported_total
                ):
                    # Continue the ordinary unfiltered inventory query.
                    pass

                elif next_offset >= WORKDAY_INVENTORY_MAX_OFFSET:
                    truncated_reason = truncated_reason or "inventory_safety_offset_cap_reached"
                    next_offset = 0
                    next_active = False
                    next_active_facets = {}
                    next_active_depth = 0

                # If the last facet task completed successfully, mark the
                # overall sweep complete. A prior truncation always wins.
                if next_partition_started and not next_active and not next_queue:
                    if not truncated_reason:
                        inventory_complete = True
                        last_full_inventory_at = inventory_attempt_at
                    next_partition_started = False if inventory_complete else True

                inventory_state_update = {
                    **poll_state,
                    "next_inventory_offset": next_offset,
                    "last_inventory_attempt_at": inventory_attempt_at,
                    "last_full_inventory_at": last_full_inventory_at,
                    "reported_total": reported_total,
                    "facets": facets,
                    "inventory_complete": inventory_complete,
                    "truncated_reason": truncated_reason,
                    "facet_queue": next_queue,
                    "active_facets": next_active_facets,
                    "active_facet_depth": next_active_depth,
                    "active_facet_query": next_active,
                    "facet_partition_started": next_partition_started,
                }
                if truncated_reason:
                    log.warning(
                        "workday: tenant=%s site=%s inventory incomplete offset=%s total=%s reason=%s",
                        tenant, site, offset, reported_total, truncated_reason,
                    )
                elif inventory_complete:
                    log.info(
                        "workday: tenant=%s site=%s inventory sweep complete reported_total=%s",
                        tenant, site, reported_total,
                    )
            if rate_limited:
                break

        if inventory_state_update is not None:
            source_state.setdefault("workday", {}).setdefault("pending_board_states", {})[board_key] = inventory_state_update

        if successful_pages:
            successful_boards += 1
            _record_source_board("workday", True)
            jobs.extend(board_jobs)
        else:
            _record_source_board("workday", False)
        if rate_limited:
            break

    if successful_boards == 0:
        details = "; ".join(failures) or "no valid boards configured"
        raise RuntimeError(f"All configured Workday boards failed: {details}")
    if failures:
        log.warning(
            "workday: partial board/page failures=%s successful_boards=%s",
            len(failures), successful_boards,
        )
    log.info(
        "workday: boards=%s successful=%s failed=%s jobs=%s detail_attempt_cap_per_board=%s",
        len(boards), successful_boards, len(failures), len(jobs),
        WORKDAY_MAX_DETAILS_PER_BOARD,
    )
    return jobs


def _smartrecruiters_existing_detail_cache(
    company_identifier: str,
) -> dict[str, dict[str, str]]:
    """Reuse recent stored detail lookups instead of re-fetching them every poll.

    Listing pages are still fetched on every scheduled poll. A detail response is
    reused for seven days after a successful lookup, even when the provider
    returns no description; failed or expired lookups remain eligible for the
    per-board detail request budget.
    """
    db_path = Path(DB_PATH)
    if not db_path.exists():
        return {}

    prefix = f"smartrecruiters-{company_identifier}-"
    try:
        with db_lock, connect_sqlite(DB_PATH) as conn:
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()
            }
            required = {
                "source", "source_job_id", "source_details_json",
                "description", "url", "first_seen_at",
            }
            if not required.issubset(columns):
                return {}
            rows = conn.execute(
                """SELECT source_job_id, source_details_json, description,
                          url, first_seen_at
                   FROM jobs
                   WHERE source=? AND substr(source_job_id, 1, ?)=?""",
                ("smartrecruiters", len(prefix), prefix),
            ).fetchall()
    except sqlite3.Error:
        # A new/older test DB must not make a public collector fail. In that
        # case retain the old behavior and fetch details under the normal cap.
        return {}

    current = now()
    cache: dict[str, dict[str, str]] = {}
    refresh_window = dt.timedelta(hours=SMARTRECRUITERS_DETAIL_REFRESH_HOURS)
    for source_job_id, raw_details, description, url, first_seen_at in rows:
        try:
            details = json.loads(raw_details or "{}")
        except (TypeError, json.JSONDecodeError):
            details = {}
        if not isinstance(details, dict) or not details.get("details_fetched"):
            continue
        fetched_at = parse_relative(details.get("details_fetched_at") or first_seen_at)
        if not fetched_at or current - fetched_at > refresh_window:
            continue
        cache[str(source_job_id)] = {
            "description": str(description or ""),
            "url": str(url or ""),
            "details_fetched_at": iso(fetched_at) or "",
        }
    return cache


def smartrecruiters_collect(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect public SmartRecruiters listings and cache recent detail lookups."""
    boards = config.get("smartrecruiters_boards", [])
    if not isinstance(boards, list) or not boards:
        raise RuntimeError("SmartRecruiters is enabled but no smartrecruiters_boards are configured")
    jobs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    successful_boards = 0
    failures: list[str] = []
    total_detail_attempts = 0
    total_detail_cache_hits = 0
    headers = {**UA, "Accept": "application/json"}
    for board in boards:
        identifier = str(board.get("company_identifier") or board.get("identifier") or "").strip() if isinstance(board, dict) else ""
        company = str(board.get("company") or "").strip() if isinstance(board, dict) else ""
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", identifier) or not company:
            _record_source_board("smartrecruiters", False)
            failures.append("invalid SmartRecruiters board configuration")
            continue
        endpoint = f"https://api.smartrecruiters.com/v1/companies/{identifier}/postings"
        board_jobs: list[dict[str, Any]] = []
        pages_succeeded = 0
        detail_attempts = 0
        detail_cache_hits = 0
        total_found = None
        rate_limited = False
        detail_cache = _smartrecruiters_existing_detail_cache(identifier)
        for page_number in range(SMARTRECRUITERS_MAX_PAGES_PER_BOARD):
            offset = page_number * SMARTRECRUITERS_PAGE_SIZE
            try:
                response = _tracked_source_get(
                    "smartrecruiters", endpoint,
                    params={"limit": SMARTRECRUITERS_PAGE_SIZE, "offset": offset, "destination": "PUBLIC"},
                    headers=headers, timeout=20,
                )
                response.raise_for_status()
                payload = response.json()
                content = payload.get("content") if isinstance(payload, dict) else None
                if not isinstance(content, list):
                    raise ValueError("SmartRecruiters response did not contain a content list")
                total_found = payload.get("totalFound")
                pages_succeeded += 1
                _record_source_page("smartrecruiters", True)
            except Exception as exc:
                _record_source_page("smartrecruiters", False)
                failed_response = getattr(exc, "response", None)
                if getattr(failed_response, "status_code", None) == 429:
                    _set_source_rate_limit("smartrecruiters", failed_response)
                    rate_limited = True
                failures.append(f"{identifier} page {page_number + 1}: {type(exc).__name__}")
                log.warning("smartrecruiters: identifier=%s page=%s failed error_type=%s", identifier, page_number + 1, type(exc).__name__)
                break

            for item in content:
                if not isinstance(item, dict):
                    continue
                raw_id = item.get("id")
                title = str(item.get("name") or "").strip()
                if raw_id in (None, "") or not title:
                    continue
                source_id = f"smartrecruiters-{identifier}-{raw_id}"
                if source_id in seen_ids:
                    continue
                seen_ids.add(source_id)

                raw_location = item.get("location") if isinstance(item.get("location"), dict) else {}
                location_parts = [
                    str(raw_location.get(field) or "").strip()
                    for field in ("city", "region", "country")
                    if str(raw_location.get(field) or "").strip()
                ]
                location = str(raw_location.get("fullLocation") or ", ".join(location_parts)).strip()
                if raw_location.get("remote"):
                    location = f"{location} (Remote)".strip()
                elif raw_location.get("hybrid"):
                    location = f"{location} (Hybrid)".strip()
                published_raw = item.get("releasedDate")
                published_at = parse_relative(published_raw) if isinstance(published_raw, str) else None
                precision = "minute" if published_at and re.search(r"\d{2}:\d{2}", str(published_raw)) else "date" if published_at else "unknown"

                source_details_id = source_id
                cached = detail_cache.get(source_details_id)
                if cached is not None:
                    detail_cache_hits += 1
                detail: dict[str, Any] = {}
                details_fetched_at = cached.get("details_fetched_at") if cached else None
                if cached is None and detail_attempts < SMARTRECRUITERS_MAX_DETAILS_PER_BOARD:
                    try:
                        if detail_attempts:
                            time.sleep(SMARTRECRUITERS_DETAIL_DELAY_SECONDS)
                        detail_attempts += 1
                        detail_response = _tracked_source_get(
                            "smartrecruiters", f"{endpoint}/{raw_id}",
                            headers=headers, timeout=20,
                        )
                        detail_response.raise_for_status()
                        detail_payload = detail_response.json()
                        if isinstance(detail_payload, dict):
                            detail = detail_payload
                            details_fetched_at = iso(now())
                    except Exception as exc:
                        failed_response = getattr(exc, "response", None)
                        if getattr(failed_response, "status_code", None) == 429:
                            _set_source_rate_limit("smartrecruiters", failed_response)
                            rate_limited = True
                            failures.append(f"{identifier} detail rate limited")
                        log.warning("smartrecruiters: identifier=%s detail failed error_type=%s", identifier, type(exc).__name__)

                sections = (((detail.get("jobAd") or {}).get("sections")) if isinstance(detail.get("jobAd"), dict) else {})
                description_parts = []
                company_description = ""
                if isinstance(sections, dict):
                    for key in ("jobDescription", "qualifications", "additionalInformation"):
                        value = sections.get(key)
                        text_value = value.get("text") if isinstance(value, dict) else None
                        if isinstance(text_value, str) and text_value.strip():
                            label = {
                                "jobDescription": "Job description",
                                "qualifications": "Qualifications",
                                "additionalInformation": "Additional information",
                            }[key]
                            description_parts.append(f"<h3>{label}</h3>{text_value}")
                    company_section = sections.get("companyDescription")
                    if isinstance(company_section, dict) and isinstance(company_section.get("text"), str):
                        company_description = BeautifulSoup(
                            html_lib.unescape(company_section["text"]), "html.parser"
                        ).get_text(" ", strip=True)
                description = (
                    "\n".join(part for part in description_parts if part)
                    or (cached.get("description", "") if cached else "")
                )
                department = (item.get("department") or {}).get("label") if isinstance(item.get("department"), dict) else None
                function = (item.get("function") or {}).get("label") if isinstance(item.get("function"), dict) else None
                employment_type = (item.get("typeOfEmployment") or {}).get("label") if isinstance(item.get("typeOfEmployment"), dict) else None
                experience_level = (item.get("experienceLevel") or {}).get("label") if isinstance(item.get("experienceLevel"), dict) else None
                posting_url = (
                    detail.get("postingUrl") or item.get("postingUrl")
                    or detail.get("applyUrl") or item.get("applyUrl")
                    or (cached.get("url") if cached else None)
                )
                if not isinstance(posting_url, str) or not posting_url.startswith("https://"):
                    posting_url = f"https://jobs.smartrecruiters.com/{identifier}/{raw_id}"
                details = {
                    "company_identifier": identifier, "posting_id": str(raw_id),
                    "board_key": identifier.lower(),
                    "board_registry_id": board.get("registry_id"),
                    "job_ad_id": item.get("jobAdId"), "ref_number": item.get("refNumber"),
                    "department": department, "function": function,
                    "employment_type": employment_type, "experience_level": experience_level,
                    "company_description": company_description,
                    "details_fetched": bool(detail) or cached is not None,
                    "details_fetched_at": details_fetched_at,
                }
                board_jobs.append(normalize_job(
                    "smartrecruiters", source_id,
                    str((item.get("company") or {}).get("name") if isinstance(item.get("company"), dict) else "") or company,
                    title, location, posting_url, published_at, precision, description,
                    description_format="html" if description_parts else "plain",
                    source_details=details,
                ))
                if rate_limited:
                    break

            if rate_limited or len(content) < SMARTRECRUITERS_PAGE_SIZE:
                break
            if total_found is not None and offset + len(content) >= int(total_found):
                break
        total_detail_attempts += detail_attempts
        total_detail_cache_hits += detail_cache_hits
        if pages_succeeded:
            successful_boards += 1
            _record_source_board("smartrecruiters", True)
            jobs.extend(board_jobs)
        else:
            _record_source_board("smartrecruiters", False)
        if rate_limited:
            break
    if successful_boards == 0:
        raise RuntimeError("All configured SmartRecruiters boards failed: " + "; ".join(failures))
    if failures:
        log.warning("smartrecruiters: partial failures=%s successful_boards=%s", len(failures), successful_boards)
    log.info(
        "smartrecruiters: boards=%s successful=%s failed=%s jobs=%s "
        "detail_attempts=%s detail_cache_hits=%s",
        len(boards), successful_boards, len(failures), len(jobs),
        total_detail_attempts, total_detail_cache_hits,
    )
    return jobs


def workable_collect(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect a public Workable account's published job widget (details included)."""
    boards = config.get("workable_boards", [])
    if not isinstance(boards, list) or not boards:
        raise RuntimeError("Workable is enabled but no workable_boards are configured")
    jobs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    successful_boards = 0
    failures: list[str] = []
    for board in boards:
        account = str(board.get("account") or board.get("subdomain") or "").strip() if isinstance(board, dict) else ""
        company = str(board.get("company") or "").strip() if isinstance(board, dict) else ""
        if not re.fullmatch(r"[A-Za-z0-9-]{1,100}", account) or not company:
            _record_source_board("workable", False)
            failures.append("invalid Workable board configuration")
            continue
        endpoint = f"https://apply.workable.com/api/v1/widget/accounts/{account}"
        try:
            response = _tracked_source_get(
                "workable", endpoint, params={"details": "true"},
                headers={**UA, "Accept": "application/json"}, timeout=20,
            )
            response.raise_for_status()
            payload = response.json()
            postings = payload.get("jobs") if isinstance(payload, dict) else None
            if not isinstance(postings, list):
                raise ValueError("Workable response did not contain a jobs list")
            _record_source_page("workable", True)
            _record_source_board("workable", True)
            successful_boards += 1
        except Exception as exc:
            _record_source_page("workable", False)
            _record_source_board("workable", False)
            failed_response = getattr(exc, "response", None)
            if getattr(failed_response, "status_code", None) == 429:
                _set_source_rate_limit("workable", failed_response)
            failures.append(f"{account}: {type(exc).__name__}")
            log.warning("workable: account=%s failed error_type=%s", account, type(exc).__name__)
            if _source_cooldown_remaining("workable") > 0:
                break
            continue
        if len(postings) > WORKABLE_MAX_JOBS_PER_BOARD:
            log.warning("workable: account=%s returned %s jobs; processing first %s under the request budget", account, len(postings), WORKABLE_MAX_JOBS_PER_BOARD)
        for item in postings[:WORKABLE_MAX_JOBS_PER_BOARD]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            shortcode = str(item.get("shortcode") or item.get("code") or "").strip()
            if not title or not shortcode:
                continue
            source_id = f"workable-{account}-{shortcode}"
            if source_id in seen_ids:
                continue
            seen_ids.add(source_id)
            locations: list[str] = []
            raw_locations = item.get("locations")
            if isinstance(raw_locations, list):
                for value in raw_locations:
                    if not isinstance(value, dict):
                        continue
                    parts = [str(value.get(k) or "").strip() for k in ("city", "region", "country") if str(value.get(k) or "").strip()]
                    label = ", ".join(parts)
                    if label and label not in locations:
                        locations.append(label)
            if not locations:
                parts = [str(item.get(k) or "").strip() for k in ("city", "state", "country") if str(item.get(k) or "").strip()]
                if parts:
                    locations.append(", ".join(parts))
            workplace = str(item.get("workplace_type") or "").strip().lower()
            if not workplace and item.get("telecommuting"):
                workplace = "remote"
            location = ", ".join(locations)
            if workplace in {"remote", "hybrid", "on_site"}:
                location = f"{location} ({'On-site' if workplace == 'on_site' else workplace.title()})".strip()
            published_raw = item.get("published_on")
            published_at = parse_relative(published_raw) if isinstance(published_raw, str) else None
            precision = "date" if published_at else "unknown"
            description_html = item.get("description")
            description = description_html if isinstance(description_html, str) else ""
            posting_url = item.get("url") or item.get("application_url") or f"https://apply.workable.com/{account}/"
            if not isinstance(posting_url, str) or not posting_url.startswith("https://"):
                posting_url = f"https://apply.workable.com/{account}/"
            details = {
                "account": account, "shortcode": shortcode,
                "board_key": account.lower(),
                "board_registry_id": board.get("registry_id"),
                "employment_type": item.get("employment_type"),
                "department": item.get("department"), "function": item.get("function"),
                "industry": item.get("industry"), "experience": item.get("experience"),
                "education": item.get("education"), "telecommuting": bool(item.get("telecommuting")),
                "workplace_type": item.get("workplace_type"),
                "created_at": item.get("created_at"),
                "details_fetched": bool(description),
            }
            jobs.append(normalize_job(
                "workable", source_id, company or str(payload.get("name") or account),
                title, location, posting_url, published_at, precision, description,
                description_format="html",
                source_details=details,
            ))
    if successful_boards == 0:
        raise RuntimeError("All configured Workable boards failed: " + "; ".join(failures))
    if failures:
        log.warning("workable: partial failures=%s successful_boards=%s", len(failures), successful_boards)
    log.info("workable: boards=%s successful=%s failed=%s jobs=%s", len(boards), successful_boards, len(failures), len(jobs))
    return jobs



def _safe_board_redirect_url(url: str) -> str:
    """Validate every Keka careers-page redirect before following it."""
    return board_discovery._public_https_url(url)


def _keka_fetch_careers_page(source: str, careers_url: str) -> tuple[str, str]:
    current = _safe_board_redirect_url(careers_url)
    expected_host = (urlsplit(current).hostname or "").lower()
    headers = {**UA, "Accept": "text/html,application/xhtml+xml"}
    for _ in range(4):
        response = _tracked_source_get(
            source, current, headers=headers, timeout=20, allow_redirects=False
        )
        if response.status_code in {301, 302, 303, 307, 308}:
            location = response.headers.get("Location")
            if not location:
                raise ValueError("Keka careers page redirected without a destination.")
            next_url = _safe_board_redirect_url(urljoin(current, location))
            if (urlsplit(next_url).hostname or "").lower() != expected_host:
                raise ValueError("Keka careers page attempted to redirect to a different host.")
            current = next_url
            continue
        response.raise_for_status()
        if len(response.content) > board_discovery.MAX_HTML_BYTES:
            raise ValueError("Keka careers page exceeded the HTML size limit.")
        content_type = str(response.headers.get("Content-Type", "")).lower()
        if content_type and "html" not in content_type:
            raise ValueError("Keka careers page did not return HTML.")
        return current, response.text
    raise ValueError("Keka careers page exceeded the redirect limit.")


def keka_collect(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect published Keka jobs through the public careers-site embed feed."""
    boards = config.get("keka_boards", [])
    if not isinstance(boards, list) or not boards:
        raise RuntimeError("Keka is enabled but no keka_boards are configured")
    jobs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    successful_boards = 0
    failures: list[str] = []
    for board in boards:
        careers_url = str(board.get("careers_url") or board.get("url") or "").strip() if isinstance(board, dict) else ""
        company = str(board.get("company") or "").strip() if isinstance(board, dict) else ""
        detected = board_discovery.detect_ats_board(careers_url)
        if not detected or detected.get("provider") != "keka" or not company:
            _record_source_board("keka", False)
            failures.append("invalid Keka careers board configuration")
            continue
        tenant = str(detected["tenant"]).lower()
        portal = str(detected["portal"]).lower()
        careers_base = f"https://{detected['host']}/careers" if portal == "default" else f"https://{detected['host']}/careers/{portal}"
        try:
            final_url, html = _keka_fetch_careers_page("keka", careers_url)
            feed_match = re.search(
                r"/ats/documents/([0-9a-fA-F-]{16,})/careerportal/?",
                html,
                re.I,
            )
            if not feed_match:
                raise ValueError("Keka careers page did not expose a public career feed.")
            feed_id = feed_match.group(1)
            parsed = urlsplit(final_url)
            endpoint = f"https://{parsed.hostname}/careers/api/embedjobs/{portal}/active/{feed_id}"
            response = _tracked_source_get(
                "keka", endpoint,
                headers={**UA, "Accept": "application/json"},
                timeout=30, allow_redirects=False,
            )
            response.raise_for_status()
            if len(response.content) > 8_000_000:
                raise ValueError("Keka public career feed exceeded the response size limit.")
            payload = response.json()
            if not isinstance(payload, list):
                raise ValueError("Keka public career feed did not contain a jobs array.")
            _record_source_page("keka", True)
        except Exception as exc:
            _record_source_page("keka", False)
            failed_response = getattr(exc, "response", None)
            if getattr(failed_response, "status_code", None) == 429:
                _set_source_rate_limit("keka", failed_response)
            _record_source_board("keka", False)
            failures.append(f"{tenant}: {type(exc).__name__}")
            log.warning("keka: tenant=%s failed error_type=%s", tenant, type(exc).__name__)
            if _source_cooldown_remaining("keka") > 0:
                break
            continue

        successful_boards += 1
        _record_source_board("keka", True)
        if len(payload) > KEKA_MAX_JOBS_PER_BOARD:
            log.warning(
                "keka: tenant=%s returned %s jobs; processing first %s under the request budget",
                tenant, len(payload), KEKA_MAX_JOBS_PER_BOARD,
            )
        for item in payload[:KEKA_MAX_JOBS_PER_BOARD]:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            title = str(item.get("title") or "").strip()
            if raw_id in (None, "") or not title:
                continue
            source_id = f"keka-{tenant}-{raw_id}" if portal == "default" else f"keka-{tenant}-{portal}-{raw_id}"
            if source_id in seen_ids:
                continue
            seen_ids.add(source_id)

            locations: list[str] = []
            raw_locations = item.get("jobLocations")
            if isinstance(raw_locations, list):
                for loc in raw_locations:
                    if not isinstance(loc, dict):
                        continue
                    label = str(loc.get("name") or "").strip()
                    if not label:
                        parts = [
                            str(loc.get(field) or "").strip()
                            for field in ("city", "state", "countryName")
                            if str(loc.get(field) or "").strip()
                        ]
                        label = ", ".join(parts)
                    if label and label not in locations:
                        locations.append(label)
            location = "; ".join(locations)
            full_description = item.get("description")
            description_is_excerpt = not isinstance(full_description, str) or not full_description.strip()
            description_html = full_description or item.get("excerpt") or ""
            description = html_lib.unescape(str(description_html)) if description_html else ""
            published_raw = item.get("publishedOn")
            published_at = parse_relative(published_raw) if published_raw not in (None, "") else None
            precision = (
                "minute"
                if published_at and isinstance(published_raw, str)
                and re.search(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}", published_raw)
                else "date" if published_at else "unknown"
            )
            url = f"{careers_base}/jobdetails/{quote(str(raw_id), safe='')}"
            salary = item.get("salaryRange") if isinstance(item.get("salaryRange"), dict) else {}
            details = {
                "tenant": tenant,
                "portal": portal,
                "board_key": str(detected.get("board_key") or f"{tenant}:{portal}").lower(),
                "board_registry_id": board.get("registry_id"),
                "job_number": item.get("jobNumber"),
                "department_id": item.get("departmentIdentifier"),
                "department": item.get("departmentName"),
                "experience": item.get("experience"),
                "job_type_code": item.get("jobType"),
                "salary_currency": salary.get("currency"),
                "salary_period_code": salary.get("salaryPeriod"),
                "salary_range_format": item.get("salaryRangeFormat"),
                "skill_names": item.get("skillNames") if isinstance(item.get("skillNames"), list) else [],
                "published_since_days": item.get("publishedSinceDays"),
                "details_fetched": bool(description),
                "description_is_excerpt": description_is_excerpt and bool(description),
            }
            jobs.append(normalize_job(
                "keka", source_id, company, title, location, url,
                published_at, precision, description,
                description_format="html" if description else "plain",
                source_details=details,
            ))
    if successful_boards == 0:
        raise RuntimeError("All configured Keka boards failed: " + "; ".join(failures))
    if failures:
        log.warning("keka: partial failures=%s successful_boards=%s", len(failures), successful_boards)
    log.info("keka: boards=%s successful=%s failed=%s jobs=%s", len(boards), successful_boards, len(failures), len(jobs))
    return jobs


def darwinbox_collect(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect public candidate-site postings where the tenant exposes its careers feed."""
    boards = config.get("darwinbox_boards", [])
    if not isinstance(boards, list) or not boards:
        raise RuntimeError("Darwinbox is enabled but no darwinbox_boards are configured")
    jobs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    successful_boards = 0
    failures: list[str] = []
    headers = {**UA, "Accept": "application/json"}
    for board in boards:
        careers_url = str(board.get("careers_url") or board.get("url") or "").strip() if isinstance(board, dict) else ""
        company = str(board.get("company") or "").strip() if isinstance(board, dict) else ""
        detected = board_discovery.detect_ats_board(careers_url)
        if not detected or detected.get("provider") != "darwinbox" or not company:
            _record_source_board("darwinbox", False)
            failures.append("invalid Darwinbox careers board configuration")
            continue
        tenant = str(detected.get("tenant") or "").lower()
        company_id = str(detected["board_key"])
        parsed = urlsplit(detected["board_url"])
        origin = f"https://{parsed.netloc}"
        successful_pages = 0
        failed_pages = 0
        board_jobs: list[dict[str, Any]] = []
        rate_limited = False
        for page_number in range(1, DARWINBOX_MAX_PAGES_PER_BOARD + 1):
            if page_number > 1:
                time.sleep(DARWINBOX_PAGE_DELAY_SECONDS)
            endpoint = f"{origin}/ms/candidateapi/job/alljobs?companyId={company_id}"
            try:
                response = _tracked_source_post(
                    "darwinbox", endpoint,
                    json_body={
                        "companyId": company_id,
                        "page": page_number,
                        "sort_option": "new",
                        "limit": DARWINBOX_PAGE_SIZE,
                    },
                    headers={**headers, "Content-Type": "application/json", "Referer": detected["board_url"]},
                    timeout=25,
                    allow_redirects=False,
                )
                response.raise_for_status()
                payload = response.json()
                rows = payload.get("data") if isinstance(payload, dict) and payload.get("status") == "success" else None
                if not isinstance(rows, list):
                    raise ValueError("Darwinbox public candidate endpoint returned an unexpected response envelope.")
                _record_source_page("darwinbox", True)
                successful_pages += 1
            except Exception as exc:
                _record_source_page("darwinbox", False)
                failed_pages += 1
                failed_response = getattr(exc, "response", None)
                if getattr(failed_response, "status_code", None) == 429:
                    _set_source_rate_limit("darwinbox", failed_response)
                    rate_limited = True
                failures.append(f"{tenant}/{company_id} page {page_number}: {type(exc).__name__}")
                log.warning("darwinbox: tenant=%s page=%s failed error_type=%s", tenant, page_number, type(exc).__name__)
                break
            for item in rows:
                if not isinstance(item, dict):
                    continue
                raw_id = item.get("id")
                title = str(item.get("title") or "").strip()
                if raw_id in (None, "") or not title:
                    continue
                source_id = f"darwinbox-{tenant}-{company_id}-{raw_id}"
                if source_id in seen_ids:
                    continue
                seen_ids.add(source_id)
                raw_locations = item.get("tool_tip_locations")
                locations = []
                if isinstance(raw_locations, list):
                    for value in raw_locations:
                        label = BeautifulSoup(str(value or ""), "html.parser").get_text(" ", strip=True)
                        if label and label not in locations:
                            locations.append(label)
                if not locations:
                    label = str(item.get("locations") or "").strip()
                    if label:
                        locations.append(label)
                posted_raw = item.get("posted_on")
                if posted_raw in (None, ""):
                    posted_raw = item.get("created_on")
                published_at = parse_relative(posted_raw) if posted_raw not in (None, "") else None
                precision = (
                    "minute"
                    if published_at and (isinstance(posted_raw, (int, float)) or (isinstance(posted_raw, str) and re.search(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}", posted_raw)))
                    else "date" if published_at else "unknown"
                )
                description_html = item.get("jd") or ""
                description = html_lib.unescape(str(description_html))
                url = f"{origin}/ms/candidatev2/{company_id}/careers/jobDetails/{quote(str(raw_id), safe='')}"
                details = {
                    "tenant": tenant,
                    "company_id": company_id,
                    "board_key": str(detected.get("board_key") or company_id).lower(),
                    "board_registry_id": board.get("registry_id"),
                    "internal_job_code": item.get("internal_job_code"),
                    "experience": item.get("experience"),
                    "locations_raw": item.get("locations"),
                    "details_fetched": bool(description),
                }
                board_jobs.append(normalize_job(
                    "darwinbox", source_id, company, title, "; ".join(locations),
                    url, published_at, precision, description,
                    description_format="html" if description else "plain",
                    source_details=details,
                ))
            if len(rows) < DARWINBOX_PAGE_SIZE or rate_limited:
                break
        if successful_pages:
            successful_boards += 1
            _record_source_board("darwinbox", True)
            jobs.extend(board_jobs)
        else:
            _record_source_board("darwinbox", False)
        if rate_limited:
            break
    if successful_boards == 0:
        raise RuntimeError("All configured Darwinbox boards failed: " + "; ".join(failures))
    if failures:
        log.warning("darwinbox: partial failures=%s successful_boards=%s", len(failures), successful_boards)
    log.info("darwinbox: boards=%s successful=%s failed=%s jobs=%s", len(boards), successful_boards, len(failures), len(jobs))
    return jobs


def _tracked_hirebase_request(method: str, endpoint: str, **kwargs):
    """Record safe Hirebase request metrics without logging its key or query payload."""
    started_monotonic = time.monotonic()
    try:
        response = requests.request(method, endpoint, **kwargs)
    except Exception:
        _record_source_request(
            "hirebase", status_code=None,
            duration_ms=(time.monotonic() - started_monotonic) * 1000,
            exception=True,
        )
        raise
    _record_source_request(
        "hirebase", status_code=getattr(response, "status_code", None),
        duration_ms=(time.monotonic() - started_monotonic) * 1000,
    )
    return response


def _hirebase_local_usage(conn: sqlite3.Connection, period_start: str, today_start: str, provider: str) -> tuple[int, int, int]:
    row = conn.execute(
        """SELECT
             COALESCE(SUM(CASE WHEN status IN ('reserved','unknown','complete_unverified')
                               THEN reserved_jobs ELSE COALESCE(returned_jobs,0) END),0),
             COALESCE(SUM(CASE WHEN status IN ('reserved','unknown','complete_unverified')
                               THEN reserved_jobs ELSE COALESCE(returned_jobs,0) END),0),
             COALESCE(SUM(CASE WHEN status IN ('reserved','unknown','complete_unverified')
                               THEN reserved_jobs ELSE COALESCE(returned_jobs,0) END),0)
           FROM hirebase_usage_ledger
           WHERE period_start=? AND status IN ('reserved','unknown','complete_unverified','complete')
             AND created_at>=?""",
        (period_start, today_start),
    ).fetchone()
    daily_total = int(row[0] or 0) if row else 0
    provider_row = conn.execute(
        """SELECT COALESCE(SUM(CASE WHEN status IN ('reserved','unknown','complete_unverified')
                                    THEN reserved_jobs ELSE COALESCE(returned_jobs,0) END),0)
           FROM hirebase_usage_ledger
           WHERE period_start=? AND created_at>=? AND provider=?
             AND status IN ('reserved','unknown','complete_unverified','complete')""",
        (period_start, today_start, provider),
    ).fetchone()
    monthly_row = conn.execute(
        """SELECT COALESCE(SUM(CASE WHEN status IN ('reserved','unknown','complete_unverified')
                                    THEN reserved_jobs ELSE COALESCE(returned_jobs,0) END),0)
           FROM hirebase_usage_ledger
           WHERE period_start=? AND status IN ('reserved','unknown','complete_unverified','complete')""",
        (period_start,),
    ).fetchone()
    return int(monthly_row[0] or 0), daily_total, int(provider_row[0] or 0)


def _hirebase_reserve(provider: str, estimated_jobs: int, usage: dict[str, Any], *, reserve_jobs: int | None = None) -> int | None:
    today_start = iso(current_day_start_utc()) or iso(now())
    with db_lock, connect_sqlite(DB_PATH) as conn:
        monthly_used, daily_used, provider_daily_used = _hirebase_local_usage(
            conn, str(usage["period_start"]), str(today_start), provider
        )
        allowed = hirebase.provider_allowance(
            usage,
            local_monthly_used=monthly_used,
            local_daily_used=daily_used,
            provider_daily_used=provider_daily_used,
            monthly_cap=HIREBASE_MAX_MONTHLY_JOBS,
            daily_cap=HIREBASE_MAX_DAILY_JOBS,
            provider_daily_cap=HIREBASE_PROVIDER_DAILY_JOBS,
        )
        reservation_size = estimated_jobs if reserve_jobs is None else reserve_jobs
        if reservation_size > allowed or estimated_jobs <= 0 or reservation_size <= 0:
            return None
        cursor = conn.execute(
            """INSERT INTO hirebase_usage_ledger(
                   provider,created_at,period_start,period_end,estimated_jobs,
                   returned_jobs,reserved_jobs,status
               ) VALUES(?,?,?,?,?,NULL,?,'reserved')""",
            (provider, iso(now()), usage["period_start"], usage["period_end"],
             estimated_jobs, reservation_size),
        )
        conn.commit()
        return int(cursor.lastrowid)


def _hirebase_finish_reservation(reservation_id: int, *, jobs_returned: int | None,
                                 usage_headers: dict[str, Any] | None,
                                 uncertain: bool = False) -> None:
    if uncertain:
        status = "unknown"
        returned = None
        reserved = None
    elif jobs_returned is None:
        status = "failed"
        returned = None
        reserved = 0
    elif usage_headers is None:
        # Keep the full estimate reserved until a later usage-summary reconciliation.
        status = "complete_unverified"
        returned = jobs_returned
        reserved = None
    else:
        status = "complete"
        returned = jobs_returned
        reserved = 0
    with db_lock, connect_sqlite(DB_PATH) as conn:
        conn.execute(
            """UPDATE hirebase_usage_ledger
               SET status=?,returned_jobs=?,reserved_jobs=COALESCE(?,reserved_jobs),
                   included_used=?,included_remaining=?,response_verified=?
               WHERE id=?""",
            (status, returned, reserved,
             usage_headers.get("included_used") if usage_headers else None,
             usage_headers.get("included_remaining") if usage_headers else None,
             int(bool(usage_headers)), reservation_id),
        )
        conn.commit()


def _hirebase_get_window(provider: str) -> dict[str, Any] | None:
    with connect_sqlite(DB_PATH) as conn:
        row = conn.execute(
            "SELECT last_polled_at,window_start,next_page FROM hirebase_provider_state WHERE provider=?",
            (provider,),
        ).fetchone()
    if not row:
        return None
    return {
        "last_polled_at": str(row[0]),
        "window_start": str(row[1]),
        "next_page": max(1, int(row[2] or 1)),
    }


def _hirebase_set_window(provider: str, *, last_polled_at: str,
                         window_start: str, next_page: int) -> None:
    with db_lock, connect_sqlite(DB_PATH) as conn:
        conn.execute(
            """INSERT INTO hirebase_provider_state(
                   provider,last_polled_at,window_start,next_page,updated_at
               ) VALUES(?,?,?,?,?) ON CONFLICT(provider) DO UPDATE SET
                   last_polled_at=excluded.last_polled_at,
                   window_start=excluded.window_start,
                   next_page=excluded.next_page,
                   updated_at=excluded.updated_at""",
            (provider, last_polled_at, window_start, next_page, iso(now())),
        )
        conn.commit()


def _hirebase_commit_pending_watermarks() -> None:
    pending = source_state.setdefault("hirebase", {}).pop("pending_watermarks", {})
    if not isinstance(pending, dict):
        return
    for provider, cursor in pending.items():
        if provider not in hirebase.ALLOWED_PROVIDERS or not isinstance(cursor, dict):
            continue
        last_polled_at = cursor.get("last_polled_at")
        window_start = cursor.get("window_start")
        next_page = cursor.get("next_page")
        if (isinstance(last_polled_at, str) and isinstance(window_start, str)
                and isinstance(next_page, int) and not isinstance(next_page, bool) and next_page >= 1):
            _hirebase_set_window(
                provider, last_polled_at=last_polled_at,
                window_start=window_start, next_page=next_page,
            )


def _recent_source_failure(source: str, *, within_seconds: int = 3600) -> bool:
    runtime = source_state.get(source, {})
    outcome = str(runtime.get("last_run_outcome") or "").lower()
    if outcome not in {"failed", "partial_failed", "rate_limited", "partial_rate_limited"}:
        return False
    last_run = parse_relative(runtime.get("last_run"))
    return bool(last_run and 0 <= (now() - last_run).total_seconds() <= within_seconds)


def _theirstack_api_budget_exhausted() -> bool:
    current = dt.datetime.now(UTC)
    period_start = _theirstack_api_period_start(current)
    today_start = current.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    with connect_sqlite(DB_PATH) as conn:
        monthly, daily = conn.execute(
            """SELECT
                 COALESCE(SUM(CASE WHEN period_start=? THEN
                   CASE WHEN status IN ('reserved','unknown','complete_unverified')
                        THEN reserved_credits ELSE COALESCE(charged_credits,0) END ELSE 0 END),0),
                 COALESCE(SUM(CASE WHEN created_at>=? THEN
                   CASE WHEN status IN ('reserved','unknown','complete_unverified')
                        THEN reserved_credits ELSE COALESCE(charged_credits,0) END ELSE 0 END),0)
               FROM theirstack_api_usage_ledger
               WHERE status IN ('reserved','unknown','complete_unverified','complete')""",
            (period_start, today_start),
        ).fetchone()
    return (
        int(monthly or 0) >= THEIRSTACK_API_MAX_MONTHLY_CREDITS
        or int(daily or 0) >= THEIRSTACK_API_MAX_DAILY_CREDITS
    )


def _brightdata_budget_exhausted() -> bool:
    current = dt.datetime.now(UTC)
    period_start = _brightdata_period_start(current)
    today_start = current.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    with connect_sqlite(DB_PATH) as conn:
        monthly, daily = conn.execute(
            """SELECT
                 COALESCE(SUM(CASE WHEN period_start=? THEN
                   CASE WHEN status IN ('reserved','running','unknown')
                        THEN reserved_records ELSE COALESCE(charged_records,0) END ELSE 0 END),0),
                 COALESCE(SUM(CASE WHEN created_at>=? THEN
                   CASE WHEN status IN ('reserved','running','unknown')
                        THEN reserved_records ELSE COALESCE(charged_records,0) END ELSE 0 END),0)
               FROM brightdata_linkedin_usage_ledger
               WHERE status IN ('reserved','running','unknown','complete')""",
            (period_start, today_start),
        ).fetchone()
    return (
        int(monthly or 0) >= BRIGHTDATA_MAX_MONTHLY_RECORDS
        or int(daily or 0) >= BRIGHTDATA_MAX_DAILY_RECORDS
    )


def _hirebase_provider_unavailable(source: str) -> bool:
    if source == "linkedin":
        return _linkedin_cooldown_remaining() > 0 or _recent_source_failure(source)
    if source == "theirstack_api":
        return (
            not theirstack_api.api_key_configured()
            or _source_cooldown_remaining(source) > 0
            or _theirstack_api_budget_exhausted()
            or _recent_source_failure(source)
        )
    if source == "brightdata_linkedin":
        return (
            not brightdata_linkedin.api_key_configured()
            or _source_cooldown_remaining(source) > 0
            or _brightdata_budget_exhausted()
            or _recent_source_failure(source)
        )
    return True


def _hirebase_linkedin_fallback_needed(config: dict[str, Any]) -> bool:
    enabled = config.get("source_enabled", {})
    active_paths = [
        source for source in ("linkedin", "theirstack_api", "brightdata_linkedin")
        if enabled.get(source)
    ]
    if not active_paths:
        return False
    # A LinkedIn 429 disables the primary path even while an aggregator API is
    # healthy. Use Hirebase as a capped secondary feed during that cooldown so
    # the working provider does not prevent the backup from contributing.
    if enabled.get("linkedin") and _hirebase_provider_unavailable("linkedin"):
        return True
    # Outside a first-party LinkedIn cooldown, retain the stricter backup rule:
    # use Hirebase only after every enabled LinkedIn path is unavailable.
    return bool(active_paths) and all(
        _hirebase_provider_unavailable(source) for source in active_paths
    )


def hirebase_collect(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Fallback LinkedIn discovery through Hirebase under hard free-tier caps."""
    if not hirebase.api_key_configured():
        raise RuntimeError("Hirebase source enabled but HIREBASE_API_KEY is not configured")
    if not _hirebase_linkedin_fallback_needed(config):
        log.info("hirebase: LinkedIn fallback skipped; another configured source is available")
        return []
    try:
        usage = hirebase.usage_summary(requester=_tracked_hirebase_request)
    except hirebase.HirebaseError as exc:
        response = getattr(exc, "response", None)
        if getattr(response, "status_code", None) == 429:
            _set_source_rate_limit("hirebase", response, default_seconds=300, maximum_seconds=3600)
        raise RuntimeError(f"Hirebase usage preflight failed: {exc}") from exc

    jobs: list[dict[str, Any]] = []
    spent_this_run = 0
    pending_watermarks: dict[str, dict[str, Any]] = {}
    # This fallback is intentionally limited to LinkedIn. Hirebase's other ATS
    # indexes are not part of this source configuration.
    for provider in ("linkedin",):
        poll_started_at = iso(now()) or ""
        cursor = _hirebase_get_window(provider)
        if cursor:
            window_start = cursor["window_start"]
            page_number = cursor["next_page"]
        else:
            # First sample only starts with a seven-day discovery window. Pages
            # are drained oldest-first before the cursor advances to fresh data.
            initial_start = now() - dt.timedelta(days=7)
            window_start = iso(initial_start) or poll_started_at
            page_number = 1
        payload = hirebase.provider_query(
            provider, limit=HIREBASE_PROVIDER_LIMIT,
            ingested_after=window_start, page=page_number,
        )
        try:
            estimated = hirebase.estimate(payload, requester=_tracked_hirebase_request)
        except hirebase.HirebaseError as exc:
            response = getattr(exc, "response", None)
            status_code = getattr(response, "status_code", None)
            if status_code == 429:
                _set_source_rate_limit("hirebase", response, default_seconds=300, maximum_seconds=3600)
                _record_source_board("hirebase", False)
                log.warning("hirebase: provider=%s estimate rate-limited; remaining estimates stopped", provider)
                break
            if status_code in {401, 403}:
                _record_source_board("hirebase", False)
                raise RuntimeError(f"Hirebase estimate preflight failed: {exc}") from exc
            _record_source_board("hirebase", False)
            log.warning("hirebase: provider=%s estimate failed error=%s", provider, str(exc))
            continue
        _record_source_page("hirebase", True)
        if estimated == 0:
            # The current page is empty, so drain is complete. Resume from the
            # poll start minus two hours to catch late-indexed rows next cycle.
            next_window = iso(now() - dt.timedelta(hours=2)) or poll_started_at
            _hirebase_set_window(
                provider, last_polled_at=poll_started_at,
                window_start=next_window, next_page=1,
            )
            _record_source_board("hirebase", True)
            continue
        # Estimate may exceed one page. The API charges by rows returned, so
        # page through results while atomically reserving only the bounded page.
        with connect_sqlite(DB_PATH) as conn:
            local_monthly, local_daily, provider_daily = _hirebase_local_usage(
                conn, str(usage["period_start"]), iso(current_day_start_utc()) or iso(now()), provider
            )
        allowance = hirebase.provider_allowance(
            usage, local_monthly_used=local_monthly,
            local_daily_used=local_daily, provider_daily_used=provider_daily,
            monthly_cap=HIREBASE_MAX_MONTHLY_JOBS,
            daily_cap=HIREBASE_MAX_DAILY_JOBS,
            provider_daily_cap=HIREBASE_PROVIDER_DAILY_JOBS,
        )
        query_limit = min(HIREBASE_PROVIDER_LIMIT, estimated, allowance)
        if query_limit <= 0:
            log.info("hirebase: provider=%s skipped; LinkedIn fallback budget is exhausted", provider)
            _record_source_board("hirebase", True)
            continue
        payload["limit"] = query_limit
        reservation_id = _hirebase_reserve(
            provider, query_limit, usage, reserve_jobs=query_limit
        )
        if reservation_id is None:
            log.info("hirebase: provider=%s skipped; local or provider allowance would be exceeded", provider)
            _record_source_board("hirebase", True)
            continue
        try:
            raw_jobs, meter_headers, pagination = hirebase.search(
                payload, requester=_tracked_hirebase_request
            )
        except hirebase.HirebaseError as exc:
            message = str(exc)
            response = getattr(exc, "response", None)
            status_code = getattr(response, "status_code", None)
            uncertain = response is None or status_code >= 500 if status_code is not None else True
            # A successful HTTP response with invalid JSON/shape may already have
            # consumed credits; retain the reservation until usage reconciliation.
            if status_code == 200:
                uncertain = True
            _hirebase_finish_reservation(
                reservation_id, jobs_returned=None, usage_headers=None, uncertain=uncertain
            )
            _record_source_page("hirebase", False)
            if status_code == 429:
                _set_source_rate_limit(
                    "hirebase", response,
                    default_seconds=300, maximum_seconds=3600,
                )
                _record_source_board("hirebase", False)
                log.warning("hirebase: provider=%s rate limited; remaining provider searches stopped", provider)
                break
            _record_source_board("hirebase", False)
            log.warning("hirebase: provider=%s search failed error=%s", provider, message)
            if status_code in {401, 403}:
                raise RuntimeError(f"Hirebase search rejected authentication/authorization: {message}") from exc
            continue

        normalized: list[dict[str, Any]] = []
        for item in raw_jobs:
            if str(item.get("job_board") or "").strip().lower() != "linkedin":
                continue
            parsed = hirebase.normalize_provider_job(item)
            if not parsed:
                continue
            normalized.append(normalize_job(
                "hirebase", parsed["source_job_id"], parsed["company"],
                parsed["title"], parsed["location"], parsed["url"],
                parsed["posted_at"], parsed["posted_precision"],
                parsed["description"],
                description_format=parsed.get("description_format", "plain"),
                source_details=parsed["source_details"],
            ))
        _hirebase_finish_reservation(
            reservation_id, jobs_returned=len(raw_jobs), usage_headers=meter_headers
        )
        _record_source_page("hirebase", True)
        _record_source_board("hirebase", True)
        if pagination["page"] < pagination["total_pages"]:
            next_window = window_start
            next_page = pagination["page"] + 1
        else:
            next_window = iso(dt.datetime.fromisoformat(poll_started_at) - dt.timedelta(hours=2)) or poll_started_at
            next_page = 1
        pending_watermarks[provider] = {
            "last_polled_at": poll_started_at,
            "window_start": next_window,
            "next_page": next_page,
        }
        jobs.extend(normalized)
        spent_this_run += len(raw_jobs)
        if meter_headers:
            usage["remaining"] = meter_headers["included_remaining"]
        else:
            # No metering confirmation: stop after this search rather than risk a second request.
            usage["remaining"] = 0
            break
        if spent_this_run >= HIREBASE_MAX_DAILY_JOBS:
            break
    if pending_watermarks:
        source_state.setdefault("hirebase", {})["pending_watermarks"] = pending_watermarks
    return jobs


def _theirstack_api_period_start(at: dt.datetime | None = None) -> str:
    current = at or dt.datetime.now(UTC)
    current = current.astimezone(UTC)
    return current.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()


def _theirstack_api_reserve(period_start: str, today_start: str) -> tuple[int, int] | None:
    """Atomically reserve the full requested limit against local hard caps."""
    with db_lock, connect_sqlite(DB_PATH) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """SELECT
                 COALESCE(SUM(CASE WHEN period_start=? AND status IN ('reserved','unknown','complete_unverified','complete')
                                   THEN CASE WHEN status IN ('reserved','unknown','complete_unverified')
                                             THEN reserved_credits ELSE COALESCE(charged_credits,0) END ELSE 0 END),0),
                 COALESCE(SUM(CASE WHEN created_at>=? AND status IN ('reserved','unknown','complete_unverified','complete')
                                   THEN CASE WHEN status IN ('reserved','unknown','complete_unverified')
                                             THEN reserved_credits ELSE COALESCE(charged_credits,0) END ELSE 0 END),0)
               FROM theirstack_api_usage_ledger
               WHERE status IN ('reserved','unknown','complete_unverified','complete')""",
            (period_start, today_start),
        ).fetchone()
        monthly_used, daily_used = int(row[0] or 0), int(row[1] or 0)
        request_limit = min(
            THEIRSTACK_API_MAX_REQUEST_CREDITS,
            THEIRSTACK_API_MAX_MONTHLY_CREDITS - monthly_used,
            THEIRSTACK_API_MAX_DAILY_CREDITS - daily_used,
        )
        if request_limit <= 0:
            conn.rollback()
            return None
        cursor = conn.execute(
            """INSERT INTO theirstack_api_usage_ledger(
                   created_at,period_start,requested_credits,charged_credits,
                   reserved_credits,status,provider_remaining,response_verified
               ) VALUES(?,?,?,NULL,?,'reserved',NULL,0)""",
            (iso(now()), period_start, request_limit, request_limit),
        )
        conn.commit()
        return int(cursor.lastrowid), request_limit


def _theirstack_api_finish_reservation(
    reservation_id: int,
    *,
    metering: dict[str, int] | None = None,
    uncertain: bool = False,
    successful: bool = False,
) -> None:
    if metering is not None:
        status = "complete"
        charged = int(metering["charged"])
        reserved = 0
        remaining: int | None = int(metering["remaining"])
        verified = 1
    elif uncertain:
        status, charged, reserved, remaining, verified = "unknown", None, THEIRSTACK_API_MAX_REQUEST_CREDITS, None, 0
    elif successful:
        status, charged, reserved, remaining, verified = "complete_unverified", None, None, None, 0
    else:
        status, charged, reserved, remaining, verified = "failed", 0, 0, None, 0
    with db_lock, connect_sqlite(DB_PATH) as conn:
        if uncertain:
            conn.execute(
                """UPDATE theirstack_api_usage_ledger
                   SET status=?,charged_credits=?,reserved_credits=requested_credits,
                       provider_remaining=?,response_verified=? WHERE id=?""",
                (status, charged, remaining, verified, reservation_id),
            )
        elif successful and metering is None:
            conn.execute(
                """UPDATE theirstack_api_usage_ledger
                   SET status=?,charged_credits=NULL,reserved_credits=requested_credits,
                       provider_remaining=NULL,response_verified=0 WHERE id=?""",
                (status, reservation_id),
            )
        else:
            conn.execute(
                """UPDATE theirstack_api_usage_ledger
                   SET status=?,charged_credits=?,reserved_credits=?,
                       provider_remaining=?,response_verified=? WHERE id=?""",
                (status, charged, reserved, remaining, verified, reservation_id),
            )
        conn.commit()


def _theirstack_api_pending_jobs() -> list[dict[str, Any]]:
    with connect_sqlite(DB_PATH) as conn:
        rows = conn.execute(
            """SELECT provider_job_id,payload_json FROM theirstack_api_job_queue
               WHERE status='pending' ORDER BY received_at LIMIT 50"""
        ).fetchall()
    normalized: list[dict[str, Any]] = []
    pending_ids: list[str] = []
    rejected_ids: list[str] = []
    for row in rows:
        provider_id = str(row[0])
        try:
            raw = json.loads(row[1])
        except (TypeError, json.JSONDecodeError):
            raw = None
        parsed = theirstack_api.normalize_provider_job(raw) if isinstance(raw, dict) else None
        if not parsed:
            rejected_ids.append(provider_id)
            continue
        normalized.append(normalize_job(
            "theirstack_api", parsed["source_job_id"], parsed["company"],
            parsed["title"], parsed["location"], parsed["url"],
            parsed["posted_at"], parsed["posted_precision"], parsed["description"],
            description_format="markdown", source_details=parsed["source_details"],
        ))
        pending_ids.append(provider_id)
    if rejected_ids:
        with db_lock, connect_sqlite(DB_PATH) as conn:
            conn.executemany(
                "UPDATE theirstack_api_job_queue SET status='rejected' WHERE provider_job_id=?",
                ((provider_id,) for provider_id in rejected_ids),
            )
            conn.commit()
    source_state.setdefault("theirstack_api", {})["pending_job_ids"] = pending_ids
    return normalized


def _theirstack_api_commit_pending_jobs() -> None:
    pending_ids = source_state.setdefault("theirstack_api", {}).pop("pending_job_ids", [])
    if not isinstance(pending_ids, list) or not pending_ids:
        return
    clean_ids = [str(value) for value in pending_ids if isinstance(value, (str, int)) and str(value).isdigit()]
    if not clean_ids:
        return
    with db_lock, connect_sqlite(DB_PATH) as conn:
        conn.executemany(
            "UPDATE theirstack_api_job_queue SET status='ingested' WHERE provider_job_id=? AND status='pending'",
            ((provider_id,) for provider_id in clean_ids),
        )
        conn.commit()


def _theirstack_api_known_ids() -> list[int]:
    with connect_sqlite(DB_PATH) as conn:
        job_rows = conn.execute(
            """SELECT source_job_id FROM jobs
               WHERE source IN ('theirstack_api','theirstack')
               ORDER BY discovered_at DESC LIMIT 500"""
        ).fetchall()
        queue_rows = conn.execute(
            "SELECT provider_job_id FROM theirstack_api_job_queue ORDER BY received_at DESC LIMIT 100"
        ).fetchall()
        webhook_rows = conn.execute(
            "SELECT provider_job_id FROM theirstack_webhook_events ORDER BY received_at DESC LIMIT 300"
        ).fetchall()
    ids: list[int] = []
    for row in (*job_rows, *queue_rows, *webhook_rows):
        value = str(row[0] or "")
        if value.isdigit():
            number = int(value)
            if number > 0 and number not in ids:
                ids.append(number)
    return ids[:800]


def _tracked_theirstack_api_request(method: str, endpoint: str, **kwargs):
    """Measure the request without logging its bearer token or payload."""
    started_monotonic = time.monotonic()
    try:
        response = requests.request(method, endpoint, **kwargs)
    except Exception:
        _record_source_request(
            "theirstack_api", status_code=None,
            duration_ms=(time.monotonic() - started_monotonic) * 1000,
            exception=True,
        )
        raise
    _record_source_request(
        "theirstack_api", status_code=getattr(response, "status_code", None),
        duration_ms=(time.monotonic() - started_monotonic) * 1000,
    )
    return response


def theirstack_api_collect(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Hourly, title-targeted TheirStack API poll under local credit hard caps."""
    if not theirstack_api.api_key_configured():
        raise RuntimeError("TheirStack API source enabled but THEIRSTACK_API_KEY is not configured")

    # Recover any response persisted by a previous interrupted source run before
    # spending more provider credits.
    pending_jobs = _theirstack_api_pending_jobs()
    if pending_jobs:
        return pending_jobs

    poll_started = dt.datetime.now(UTC)
    period_start = _theirstack_api_period_start(poll_started)
    today_start = poll_started.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    reservation = _theirstack_api_reserve(period_start, today_start)
    if reservation is None:
        log.info("theirstack_api: poll skipped; local daily or monthly credit cap reached")
        return []
    reservation_id, request_limit = reservation

    titles: list[str] = []
    seen_titles: set[str] = set()
    discovery_titles = config.get("discovery_job_titles") or config.get("target_roles", [])
    for value in discovery_titles:
        if not isinstance(value, str):
            continue
        title = re.sub(r"\s+", " ", value).strip()[:100]
        identity = title.casefold()
        if title and "," not in title and identity not in seen_titles:
            seen_titles.add(identity)
            titles.append(title)
        if len(titles) >= 40:
            break
    payload: dict[str, Any] = {
        "posted_at_max_age_days": 14,
        "discovered_at_max_age_days": 1,
        "url_domain_or": list(theirstack_api.PORTAL_SOURCE_DOMAINS),
        "limit": request_limit,
        "offset": 0,
        "include_total_results": False,
        "is_closed": False,
    }
    if titles:
        payload["job_title_or"] = titles
    known_ids = _theirstack_api_known_ids()
    if known_ids:
        payload["job_id_not"] = known_ids

    try:
        raw_jobs, metering = theirstack_api.search(
            payload, requester=_tracked_theirstack_api_request,
        )
    except theirstack_api.TheirStackApiError as exc:
        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
        uncertain = response is None or (status_code is not None and status_code >= 500) or status_code == 200
        _theirstack_api_finish_reservation(reservation_id, uncertain=uncertain)
        _record_source_page("theirstack_api", False)
        if status_code == 429:
            _set_source_rate_limit("theirstack_api", response, default_seconds=900, maximum_seconds=21_600)
        # Keep the sanitized provider exception intact so source-run telemetry
        # can record its HTTP status instead of flattening it into a RuntimeError.
        # The client exception never includes credentials or request contents.
        raise

    _theirstack_api_finish_reservation(reservation_id, metering=metering, successful=True)
    _record_source_page("theirstack_api", True)
    received_at = iso(now()) or ""
    if raw_jobs:
        with db_lock, connect_sqlite(DB_PATH) as conn:
            for item in raw_jobs:
                raw_id = item.get("id")
                if isinstance(raw_id, bool) or raw_id in (None, ""):
                    continue
                try:
                    provider_id = str(int(raw_id))
                except (TypeError, ValueError):
                    continue
                if int(provider_id) <= 0:
                    continue
                conn.execute(
                    """INSERT OR IGNORE INTO theirstack_api_job_queue(
                           provider_job_id,payload_json,discovered_at,received_at,status
                       ) VALUES(?,?,?,?, 'pending')""",
                    (provider_id, json.dumps(item, ensure_ascii=False, separators=(",", ":")),
                     _text_or_empty(item.get("discovered_at")), received_at),
                )
            conn.commit()
    return _theirstack_api_pending_jobs()


def _brightdata_period_start(at: dt.datetime | None = None) -> str:
    current = (at or dt.datetime.now(UTC)).astimezone(UTC)
    return current.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()


def _brightdata_reserve(now_iso: str, period_start: str, today_start: str) -> tuple[int, int] | None:
    with db_lock, connect_sqlite(DB_PATH) as conn:
        conn.execute("BEGIN IMMEDIATE")
        monthly, daily = conn.execute(
            """SELECT
                 COALESCE(SUM(CASE WHEN period_start=? THEN
                   CASE WHEN status IN ('reserved','running','unknown') THEN reserved_records ELSE COALESCE(charged_records,0) END
                   ELSE 0 END),0),
                 COALESCE(SUM(CASE WHEN created_at>=? THEN
                   CASE WHEN status IN ('reserved','running','unknown') THEN reserved_records ELSE COALESCE(charged_records,0) END
                   ELSE 0 END),0)
               FROM brightdata_linkedin_usage_ledger
               WHERE status IN ('reserved','running','unknown','complete')""",
            (period_start, today_start),
        ).fetchone()
        amount = min(
            BRIGHTDATA_MAX_REQUEST_RECORDS,
            BRIGHTDATA_MAX_MONTHLY_RECORDS - int(monthly or 0),
            BRIGHTDATA_MAX_DAILY_RECORDS - int(daily or 0),
        )
        if amount <= 0:
            conn.rollback()
            return None
        cursor = conn.execute(
            """INSERT INTO brightdata_linkedin_usage_ledger(
                   created_at,period_start,requested_records,reserved_records,status
               ) VALUES(?,?,?,?,'reserved')""",
            (now_iso, period_start, amount, amount),
        )
        conn.commit()
        return int(cursor.lastrowid), amount


def _brightdata_finish_reservation(
    ledger_id: int, *, status: str, charged_records: int | None = None,
    snapshot_id: str | None = None, completed_at: str | None = None,
) -> None:
    allowed = {"running", "unknown", "failed", "complete"}
    if status not in allowed:
        raise ValueError("Invalid Bright Data usage status.")
    with db_lock, connect_sqlite(DB_PATH) as conn:
        conn.execute(
            """UPDATE brightdata_linkedin_usage_ledger SET status=?,charged_records=?,
                   snapshot_id=COALESCE(?,snapshot_id),completed_at=? WHERE id=?""",
            (status, charged_records, snapshot_id, completed_at, ledger_id),
        )
        conn.commit()


def _brightdata_state_get(key: str, default: str = "0") -> str:
    with connect_sqlite(DB_PATH) as conn:
        row = conn.execute(
            "SELECT state_value FROM brightdata_linkedin_runtime WHERE state_key=?", (key,)
        ).fetchone()
    return str(row[0]) if row else default


def _brightdata_state_set(key: str, value: str) -> None:
    with db_lock, connect_sqlite(DB_PATH) as conn:
        conn.execute(
            """INSERT INTO brightdata_linkedin_runtime(state_key,state_value,updated_at)
               VALUES(?,?,?) ON CONFLICT(state_key) DO UPDATE SET
                 state_value=excluded.state_value,updated_at=excluded.updated_at""",
            (key, value, iso(now()) or ""),
        )
        conn.commit()


def _brightdata_request(method: str, endpoint: str, **kwargs):
    started = time.monotonic()
    try:
        response = requests.request(method, endpoint, **kwargs)
    except Exception:
        _record_source_request(
            "brightdata_linkedin", status_code=None,
            duration_ms=(time.monotonic() - started) * 1000, exception=True,
        )
        raise
    _record_source_request(
        "brightdata_linkedin", status_code=getattr(response, "status_code", None),
        duration_ms=(time.monotonic() - started) * 1000,
    )
    return response


def _brightdata_query_inputs(config: dict[str, Any], limit: int) -> tuple[list[dict[str, str]], int]:
    # Keep the existing provider budget spread over the balanced role families.
    roles = config.get("linkedin_queries")
    if not isinstance(roles, list) or not any(isinstance(role, str) and role.strip() for role in roles):
        roles = config.get("discovery_job_titles") or config.get("target_roles", [])
    locations = config.get("locations", [])
    country_codes = {
        "india": "IN", "canada": "CA", "united states": "US", "usa": "US",
        "united kingdom": "GB", "uk": "GB", "australia": "AU", "germany": "DE",
        "france": "FR", "singapore": "SG", "netherlands": "NL",
    }
    pairs: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for role in roles if isinstance(roles, list) else []:
        if not isinstance(role, str) or not role.strip():
            continue
        for raw_location in locations if isinstance(locations, list) else []:
            if not isinstance(raw_location, str) or not raw_location.strip():
                continue
            parts = [part.strip() for part in raw_location.split(",") if part.strip()]
            country = parts[-1] if parts else raw_location.strip()
            code = country_codes.get(country.casefold())
            location = parts[0] if len(parts) > 1 else parts[0]
            keyword = re.sub(r"\s+", " ", role).strip()[:100]
            if "remote" in raw_location.casefold():
                location = country
                keyword = f"remote {keyword}"[:120]
            identity = (location.casefold(), keyword.casefold())
            if identity in seen:
                continue
            seen.add(identity)
            item = {"location": location[:120], "keyword": keyword}
            if code:
                item["country"] = code
            pairs.append(item)
    if not pairs:
        return [], 0
    try:
        cursor = max(0, int(_brightdata_state_get("query_cursor"))) % len(pairs)
    except (TypeError, ValueError):
        cursor = 0
    count = min(limit, len(pairs))
    selected = [pairs[(cursor + offset) % len(pairs)] for offset in range(count)]
    return selected, (cursor + count) % len(pairs)


def _brightdata_pending_jobs() -> list[dict[str, Any]]:
    with connect_sqlite(DB_PATH) as conn:
        rows = conn.execute(
            """SELECT provider_job_id,payload_json FROM brightdata_linkedin_job_queue
               WHERE status='pending' ORDER BY received_at LIMIT 50"""
        ).fetchall()
    normalized: list[dict[str, Any]] = []
    pending_ids: list[str] = []
    rejected: list[str] = []
    for provider_id, payload in rows:
        try:
            raw = json.loads(payload)
        except (TypeError, json.JSONDecodeError):
            raw = None
        parsed = brightdata_linkedin.normalize_provider_job(raw) if isinstance(raw, dict) else None
        if not parsed:
            rejected.append(str(provider_id))
            continue
        normalized.append(normalize_job(
            "brightdata_linkedin", parsed["source_job_id"], parsed["company"],
            parsed["title"], parsed["location"], parsed["url"],
            parsed["posted_at"], parsed["posted_precision"], parsed["description"],
            description_format="plain", source_details=parsed["source_details"],
        ))
        pending_ids.append(str(provider_id))
    if rejected:
        with db_lock, connect_sqlite(DB_PATH) as conn:
            conn.executemany(
                "UPDATE brightdata_linkedin_job_queue SET status='rejected' WHERE provider_job_id=?",
                ((value,) for value in rejected),
            )
            conn.commit()
    source_state.setdefault("brightdata_linkedin", {})["pending_job_ids"] = pending_ids
    return normalized


def _brightdata_commit_pending_jobs() -> None:
    ids = source_state.setdefault("brightdata_linkedin", {}).pop("pending_job_ids", [])
    clean_ids = [str(value) for value in ids if str(value).isdigit()]
    if clean_ids:
        with db_lock, connect_sqlite(DB_PATH) as conn:
            conn.executemany(
                "UPDATE brightdata_linkedin_job_queue SET status='ingested' WHERE provider_job_id=? AND status='pending'",
                ((value,) for value in clean_ids),
            )
            conn.commit()


def brightdata_linkedin_collect(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Supplement LinkedIn discovery with one budgeted async Bright Data batch."""
    if not brightdata_linkedin.api_key_configured():
        raise RuntimeError("Bright Data LinkedIn source enabled but BRIGHTDATA_API_KEY is not configured")
    pending_jobs = _brightdata_pending_jobs()
    if pending_jobs:
        return pending_jobs

    with connect_sqlite(DB_PATH) as conn:
        running = conn.execute(
            """SELECT id,snapshot_id,reserved_records FROM brightdata_linkedin_usage_ledger
               WHERE status='running' AND snapshot_id IS NOT NULL ORDER BY id LIMIT 1"""
        ).fetchone()
    if running:
        ledger_id, snapshot_id, reserved = int(running[0]), str(running[1]), int(running[2])
        try:
            progress = brightdata_linkedin.snapshot_progress(snapshot_id, requester=_brightdata_request)
            if progress["status"] in {"starting", "running"}:
                return []
            if progress["status"] in {"failed", "canceled"}:
                _brightdata_finish_reservation(
                    ledger_id, status="failed", charged_records=0, completed_at=iso(now()) or "",
                )
                log.warning("brightdata_linkedin snapshot ended with status=%s", progress["status"])
                return []
            records = brightdata_linkedin.download_snapshot(
                snapshot_id, max_records=reserved, requester=_brightdata_request,
            )
        except brightdata_linkedin.BrightDataApiError as exc:
            response = getattr(exc, "response", None)
            status_code = getattr(response, "status_code", None)
            if status_code == 429:
                _set_source_rate_limit("brightdata_linkedin", response, default_seconds=900, maximum_seconds=21_600)
            elif status_code in {400, 401, 402, 403, 404}:
                _brightdata_finish_reservation(
                    ledger_id, status="failed", charged_records=0, completed_at=iso(now()) or "",
                )
            log.warning("brightdata_linkedin snapshot retrieval failed: %s", str(exc))
            return []
        received_at = iso(now()) or ""
        with db_lock, connect_sqlite(DB_PATH) as conn:
            for record in records:
                normalized = brightdata_linkedin.normalize_provider_job(record)
                if not normalized:
                    continue
                conn.execute(
                    """INSERT OR IGNORE INTO brightdata_linkedin_job_queue(
                           provider_job_id,payload_json,received_at,status
                       ) VALUES(?,?,?,'pending')""",
                    (normalized["source_job_id"], json.dumps(record, ensure_ascii=False, separators=(",", ":")), received_at),
                )
            conn.execute(
                "UPDATE brightdata_linkedin_usage_ledger SET status='complete',charged_records=?,completed_at=? WHERE id=?",
                (len(records), received_at, ledger_id),
            )
            conn.commit()
        _record_source_page("brightdata_linkedin", True)
        return _brightdata_pending_jobs()

    current = dt.datetime.now(UTC)
    now_iso = current.isoformat()
    with connect_sqlite(DB_PATH) as conn:
        last = conn.execute(
            """SELECT created_at FROM brightdata_linkedin_usage_ledger
               WHERE status IN ('running','unknown','complete')
               ORDER BY id DESC LIMIT 1"""
        ).fetchone()
    if last:
        try:
            last_at = dt.datetime.fromisoformat(str(last[0]).replace("Z", "+00:00"))
            if last_at.tzinfo is None:
                last_at = last_at.replace(tzinfo=UTC)
            configured_interval = config.get("poll_seconds", {}).get("brightdata_linkedin", 120)
            try:
                configured_interval = int(configured_interval)
            except (TypeError, ValueError):
                configured_interval = BRIGHTDATA_MIN_TRIGGER_INTERVAL_SECONDS
            minimum_interval = max(BRIGHTDATA_MIN_TRIGGER_INTERVAL_SECONDS, configured_interval)
            if (current - last_at.astimezone(UTC)).total_seconds() < minimum_interval:
                return []
        except ValueError:
            return []
    period_start = _brightdata_period_start(current)
    today_start = current.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    query_inputs, _ = _brightdata_query_inputs(config, BRIGHTDATA_MAX_REQUEST_RECORDS)
    if not query_inputs:
        log.info("brightdata_linkedin: no configured target role/location queries")
        return []
    reservation = _brightdata_reserve(now_iso, period_start, today_start)
    if reservation is None:
        log.info("brightdata_linkedin: poll skipped; local daily or monthly record cap reached")
        return []
    ledger_id, reserved_records = reservation
    query_inputs, next_cursor = _brightdata_query_inputs(config, reserved_records)
    try:
        snapshot_id = brightdata_linkedin.trigger_keyword_discovery(
            query_inputs, max_records=reserved_records, requester=_brightdata_request,
        )
    except brightdata_linkedin.BrightDataApiError as exc:
        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
        uncertain = (
            response is None or status_code is None or status_code >= 500 or status_code == 200
        )
        _brightdata_finish_reservation(
            ledger_id, status="unknown" if uncertain else "failed",
            charged_records=None if uncertain else 0,
            completed_at=None if uncertain else (iso(now()) or ""),
        )
        if status_code == 429:
            _set_source_rate_limit("brightdata_linkedin", response, default_seconds=900, maximum_seconds=21_600)
        _record_source_page("brightdata_linkedin", False)
        raise
    _brightdata_finish_reservation(ledger_id, status="running", snapshot_id=snapshot_id)
    _brightdata_state_set("query_cursor", str(next_cursor))
    _record_source_page("brightdata_linkedin", True)
    log.info("brightdata_linkedin: snapshot started; reserved_records=%s", reserved_records)
    return []


def _text_or_empty(value: Any) -> str:
    return value.strip()[:80] if isinstance(value, str) else ""


def recruitee_collect(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Fetch published offers from verified public Recruitee boards."""
    boards = config.get("recruitee_boards", [])
    jobs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    succeeded = 0
    for board in boards:
        name = board["board"]
        try:
            response = _tracked_source_get(
                "recruitee", recruitee.feed_url(name), headers={**UA, "Accept": "application/xml"},
                timeout=20, allow_redirects=False, stream=True,
            )
            offers = recruitee.read_offers(response)
        except Exception as exc:
            _record_source_board("recruitee", False)
            if getattr(getattr(exc, "response", None), "status_code", None) == 429:
                _set_source_rate_limit("recruitee", exc.response)
            log.warning("recruitee: board=%s failed error_type=%s", name, type(exc).__name__)
            continue
        succeeded += 1
        _record_source_board("recruitee", True)
        for offer in offers:
            item = recruitee.posting(offer, name)
            if item is None:
                continue
            source_id = f"recruitee-{name}-{item['id']}"
            if source_id in seen_ids:
                continue
            seen_ids.add(source_id)
            jobs.append(normalize_job(
                "recruitee", source_id, board["company"], item["title"], item["location"],
                item["url"], item["published_at"], item["precision"], item["description"],
                source_details={
                    "board_key": name, "board_registry_id": board.get("registry_id"),
                    "workplace_type": item["workplace"], "locations": item["locations"],
                },
            ))
    if not succeeded:
        raise RuntimeError("No Recruitee board could be fetched.")
    return jobs

def _hydrate_public_postings(board, postings, get) -> None:
    prefix = f"{board.source}:{board.key}:"
    with connect_sqlite(DB_PATH) as conn:
        existing = {
            row[0][len(prefix):]: row[1:]
            for row in conn.execute(
                """SELECT source_job_id, description, location, source_details_json
                   FROM jobs WHERE source=? AND source_job_id>=? AND source_job_id<?""",
                (board.source, prefix, prefix + "~"),
            )
        }

    pending = []
    for job in postings:
        description, location, details_json = existing.get(job.id, ("", "", "{}"))
        stored_details = json.loads(details_json or "{}")
        job.details = {**stored_details, **{
            key: value for key, value in job.details.items() if value or type(value) in {int, float}
        }}
        description_quality = assess_job_description(
            description or job.description,
            title=job.title,
            company=job.company,
            source_details=job.details,
        )
        if description and description_quality["status"] == "complete":
            job.description = description
            if not job.locations and location:
                job.locations = [location]
        else:
            # Old persisted card snippets should get a bounded detail-page
            # retry instead of becoming permanent just because they are nonempty.
            if description and len(description) > len(job.description or ""):
                job.description = description
            pending.append(job)

    pending.sort(key=lambda job: (job.id in existing, job.details.get("detail_attempted_at", "")))
    for job in pending[:public_job_boards.DETAILS_PER_POLL]:
        job.details["detail_attempted_at"] = iso(now())
        try:
            public_job_boards.hydrate(board, job, get)
        except (requests.RequestException, ValueError) as exc:
            log.info("public career detail: source=%s board=%s error_type=%s", board.source, board.key, type(exc).__name__)
            if getattr(getattr(exc, "response", None), "status_code", None) == 429:
                break

def public_job_board_collect(source: str, config: dict[str, Any]) -> list[dict[str, Any]]:
    jobs = []
    succeeded = 0

    def get(url, *, accept, session=None, form_data=None, json_body=None, **kwargs):
        options = {"headers": {**UA, "Accept": accept}, "timeout": 10, "allow_redirects": False, "stream": True}
        if form_data is not None or json_body is not None:
            response = _tracked_source_post(source, url, json_body=json_body, form_data=form_data, session=session, **options)
        else:
            response = _tracked_source_get(source, url, session=session, **options, **kwargs)
        if response.status_code == 429:
            _set_source_rate_limit(source, response)
        return response

    for entry in config.get(f"{source}_boards", []):
        board = public_job_boards.detect(entry.get("careers_url"))
        if not board or board.source != source:
            continue
        try:
            postings = public_job_boards.list_jobs(board, get)
            if source not in public_job_boards.BOARDS_WITH_DESCRIPTIONS:
                _hydrate_public_postings(board, postings, get)
        except Exception as exc:
            _record_source_board(source, False)
            log.warning("public career board: source=%s board=%s error_type=%s", source, board.key, type(exc).__name__)
            continue
        succeeded += 1
        _record_source_board(source, True)
        for posting in postings:
            source_id = f"{source}:{posting.id}" if source == "cutshort" else f"{source}:{board.key}:{posting.id}"
            jobs.append(normalize_job(
                source, source_id, posting.company or entry["company"], posting.title,
                " / ".join(posting.locations), posting.url, posting.published_at, posting.precision,
                posting.description, description_format=posting.description_format, source_details={
                    **posting.details,
                    "board_key": board.key, "board_registry_id": entry.get("registry_id"),
                },
            ))
    if not succeeded:
        raise RuntimeError(f"No {public_job_boards.LABELS[source]} public career board could be fetched.")
    return jobs

def himalayas_collect(config: dict[str, Any]) -> list[dict[str, Any]]:
    jobs = []
    with requests.Session() as session:
        def get(url, **kwargs):
            response = _tracked_source_get("himalayas", url, session=session, **kwargs)
            if response.status_code == 429:
                _set_source_rate_limit("himalayas", response)
            return response

        for page in range(1, 4):
            postings = himalayas_feed.search_india_page(session, page, get=get)
            if not postings:
                break
            for posting in postings:
                posted_at = (
                    dt.datetime.fromtimestamp(posting.updated_at, tz=UTC)
                    if posting.updated_at else None
                )
                jobs.append(normalize_job(
                    "himalayas", posting.guid, posting.company, posting.title,
                    "Remote, India", posting.application_url, posted_at,
                    "minute" if posted_at else "unknown", posting.description,
                    description_format="markdown",
                    source_details={
                        "expires_at": posting.expires_at,
                        "board": "himalayas",
                        "listing_url": posting.guid,
                    },
                ))
    return jobs


def remoteok_collect(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Read the attributed Remote OK public JSON feed with bounded response size."""
    jobs = []
    with requests.Session() as session:
        def get(url, *, headers, timeout, stream, **kwargs):
            response = _tracked_source_get(
                "remoteok", url, headers=headers, timeout=timeout,
                stream=stream, session=session,
            )
            if response.status_code == 429:
                _set_source_rate_limit("remoteok", response)
            return response

        postings = remoteok_feed.fetch_jobs(session, get=get)
    for posting in postings:
        region = str(posting.source_details.get("source_region") or "")
        eligible_location = public_job_boards.india_remote_location(
            posting.title, posting.description, region,
        )
        if not eligible_location:
            continue
        jobs.append(normalize_job(
            "remoteok", f"remoteok:{posting.job_id}", posting.company,
            posting.title, eligible_location, posting.url, posting.posted_at,
            posting.posted_precision, posting.description,
            description_format="html", source_details=posting.source_details,
        ))
    return jobs


COLLECTORS = {
    "linkedin": linkedin_collect,
    "naukri": lambda config: naukri_collect(),
    "instahyre": instahyre_collect,
    "greenhouse": greenhouse_collect,
    "ashby": ashby_collect,
    "lever": lever_collect,
    "workday": workday_collect,
    "smartrecruiters": smartrecruiters_collect,
    "workable": workable_collect,
    "keka": keka_collect,
    "darwinbox": darwinbox_collect,
    "recruitee": recruitee_collect,
    "hirebase": hirebase_collect,
    "himalayas": himalayas_collect,
}
for _public_source in public_job_boards.LABELS:
    COLLECTORS[_public_source] = lambda config, source=_public_source: public_job_board_collect(source, config)
SOURCE_NAMES = tuple(COLLECTORS)

COLLECTORS = {
    "linkedin": linkedin_collect,
    "naukri": lambda config: naukri_collect(),
    "instahyre": instahyre_collect,
    "greenhouse": greenhouse_collect,
    "ashby": ashby_collect,
    "lever": lever_collect,
    "workday": workday_collect,
    "smartrecruiters": smartrecruiters_collect,
    "workable": workable_collect,
    "keka": keka_collect,
    "darwinbox": darwinbox_collect,
    "recruitee": recruitee_collect,
    "hirebase": hirebase_collect,
    "theirstack_api": theirstack_api_collect,
    "brightdata_linkedin": brightdata_linkedin_collect,
    "himalayas": himalayas_collect,
    "remoteok": remoteok_collect,
}
for _public_source in public_job_boards.LABELS:
    COLLECTORS[_public_source] = lambda config, source=_public_source: public_job_board_collect(source, config)
SOURCE_NAMES = (*tuple(COLLECTORS), "theirstack")


def _legacy_notifications_enabled(
    config: dict[str, Any], credentials_available: bool
) -> bool:
    """Require both configured credentials and the explicit global feature switch."""
    return bool(credentials_available and config.get("notifications_enabled", True))


def run_source(
    source: str,
    config: dict[str, Any],
    scheduled_board: dict[str, Any] | None = None,
) -> None:
    if source_state.get(source, {}).get("running"):
        log.warning("%s: previous run still active; skipping this cycle", source)
        return

    started_at = now()
    started_monotonic = time.monotonic()
    run_id = uuid.uuid4().hex
    rate_limit_generation_at_start = (
        linkedin_rate_limit_generation if source == "linkedin" else None
    )
    runtime_at_start = source_state.setdefault(source, {})
    if source == "hirebase":
        runtime_at_start.pop("pending_watermarks", None)
    elif source == "theirstack_api":
        runtime_at_start.pop("pending_job_ids", None)
    elif source == "brightdata_linkedin":
        runtime_at_start.pop("pending_job_ids", None)
    elif source == "workday":
        runtime_at_start.pop("pending_board_states", None)
    runtime_at_start["running"] = True
    runtime_at_start["current_run_id"] = run_id
    jobs: list[dict[str, Any]] = []
    new_jobs = 0
    request_metrics: dict[str, Any] | None = None
    try:
        _begin_source_run_metrics(source)
        collector_started = time.monotonic()
        try:
            jobs = COLLECTORS[source](config)
        finally:
            _record_source_phase(
                source, "collector_duration_ms",
                (time.monotonic() - collector_started) * 1000,
            )

        # Gemini is deliberately shadow-only: store a separately validated
        # extraction for evaluation, but never modify matcher inputs or alerts.
        shadow_started = time.monotonic()
        try:
            # The extractor checks its feature flag and credentials before
            # consuming candidates. Keep the matching work lazy too.
            shadow_candidates = (
                job for job in jobs
                if title_allowed(job.get("title", ""), config)
                and location_allowed(
                    job_location_for_matching(job), config,
                    job_mode=_feed_work_mode(job.get("description", ""), _job_source_details(job), job.get("location", "")),
                )
                and (
                    match_details(job, config)["match"]
                    or phrase_hits(config.get("target_roles", []), job.get("title", ""))
                )
            )
            try:
                shadow_extract_jobs(
                    shadow_candidates,
                    DB_PATH,
                    experience_known=_experience_is_reliably_known_for_shadow,
                    configured_skills=config.get("skills", []),
                )
            except Exception as exc:
                # AI enrichment must fail open; source ingestion continues unchanged.
                log.warning(
                    "gemini shadow pass skipped source=%s error_type=%s",
                    source,
                    type(exc).__name__,
                )
        finally:
            _record_source_phase(
                source, "shadow_duration_ms",
                (time.monotonic() - shadow_started) * 1000,
            )

        upsert_started = time.monotonic()
        try:
            new_jobs = upsert_jobs(
                jobs,
                config,
                source_run_started_at=started_at,
            )
        finally:
            _record_source_phase(
                source, "upsert_duration_ms",
                (time.monotonic() - upsert_started) * 1000,
            )
        if source == "hirebase":
            _hirebase_commit_pending_watermarks()
        elif source == "theirstack_api":
            _theirstack_api_commit_pending_jobs()
        elif source == "brightdata_linkedin":
            _brightdata_commit_pending_jobs()
        elif source == "workday":
            _workday_commit_pending_board_states()
        board_baseline_suppressed = suppress_activated_board_inventory(source)
        if board_baseline_suppressed:
            log.info(
                "source=%s newly activated board baseline suppressed jobs=%s",
                source, board_baseline_suppressed,
            )
        baseline_suppressed = suppress_initial_source_snapshot_alerts(
            source,
            started_at,
        )
        if scheduled_board and scheduled_board.get("baseline_pending"):
            board_baseline_suppressed = suppress_initial_board_snapshot_alerts(
                source,
                str(scheduled_board.get("board_key") or ""),
            )
            if board_baseline_suppressed:
                log.info(
                    "source=%s board=%s initial inventory baseline suppressed jobs=%s",
                    source, scheduled_board.get("board_key"), board_baseline_suppressed,
                )
        if baseline_suppressed:
            log.info(
                "source=%s initial inventory baseline suppressed canonical_opportunities=%s",
                source,
                baseline_suppressed,
            )
        evaluation_started = time.monotonic()
        try:
            refresh_job_evaluations(config)
        finally:
            _record_source_phase(
                source, "evaluation_duration_ms",
                (time.monotonic() - evaluation_started) * 1000,
            )

        notification_started = time.monotonic()
        try:
            refresh_notification_decisions(config)

            # Deliver immediately after a discovery cycle queues eligible jobs.
            # The background worker remains as a fallback/retry path.
            try:
                from v2.telegram import credentials_available, deliver_queued_notifications

                if _legacy_notifications_enabled(config, credentials_available()):
                    delivered = deliver_queued_notifications(50, config)
                    if delivered:
                        log.info("telegram: delivered=%s source=%s", delivered, source)
            except Exception:
                log.exception("telegram immediate delivery failed source=%s", source)
        finally:
            _record_source_phase(
                source, "notification_duration_ms",
                (time.monotonic() - notification_started) * 1000,
            )

        request_metrics = _finish_source_run_metrics(source)
        finished = now()
        duration_seconds = max(0.0, time.monotonic() - started_monotonic)
        cooldown_remaining = (
            _linkedin_cooldown_remaining() if source == "linkedin"
            else _source_cooldown_remaining(source) if source in PUBLIC_ATS_RATE_LIMIT_SOURCES
            else 0.0
        )
        metrics = request_metrics or {}
        rate_limit_seen = (
            (source == "linkedin" and linkedin_rate_limit_generation != rate_limit_generation_at_start)
            or (source in PUBLIC_ATS_RATE_LIMIT_SOURCES and bool(metrics.get("http_429", 0)))
        )
        partial_page_failure = (
            metrics.get("pages_failed", 0) > 0
            and metrics.get("pages_succeeded", 0) > 0
        )
        partial_board_failure = (
            metrics.get("boards_failed", 0) > 0
            and metrics.get("boards_succeeded", 0) > 0
        )
        total_page_failure = (
            metrics.get("pages_failed", 0) > 0
            and metrics.get("pages_succeeded", 0) == 0
        )
        total_board_failure = (
            metrics.get("boards_failed", 0) > 0
            and metrics.get("boards_succeeded", 0) == 0
        )
        partial_failure = partial_page_failure or partial_board_failure
        total_failure = total_page_failure or total_board_failure
        outcome = (
            "partial_rate_limited" if jobs and rate_limit_seen
            else "rate_limited" if rate_limit_seen
            else "partial_failed" if partial_failure
            else "failed" if total_failure
            else "success"
        )
        if rate_limit_seen:
            error = "HTTP 429"
            error_type = "HTTPError"
        elif partial_failure:
            error = "Some source pages or boards failed"
            error_type = "PartialSourceError"
        elif total_failure:
            error = "Source pages or boards failed"
            error_type = "SourceError"
        else:
            error = None
            error_type = None
        current_runtime = source_state.get(source, {})
        retry_after_seconds = (
            current_runtime.get("rate_limit_retry_after_seconds")
            if rate_limit_seen else None
        )
        http_status = 429 if rate_limit_seen else None
        cooldown_seconds = (
            int(
                current_runtime.get("rate_limit_cooldown_seconds")
                or max(0.0, cooldown_remaining)
            )
            if rate_limit_seen else None
        )
        record_run(
            source, started_at, finished, len(jobs), new_jobs, error,
            run_id=run_id,
            outcome=outcome,
            duration_seconds=duration_seconds,
            error_type=error_type,
            http_status=http_status,
            retry_after_seconds=retry_after_seconds,
            cooldown_seconds=cooldown_seconds,
            rate_limit_detected_at=(
                current_runtime.get("rate_limit_detected_at")
                if rate_limit_seen else None
            ),
            request_metrics=request_metrics,
        )
        runtime = dict(source_state.get(source, {}))
        runtime.update({
            "running": False,
            "current_run_id": None,
            "run_id": run_id,
            "last_run": iso(finished),
            "last_run_outcome": outcome,
            "last_run_duration_seconds": round(duration_seconds, 3),
            "jobs_seen": len(jobs),
            "new_jobs": new_jobs,
            "error": error,
            "http_status": http_status,
            "retry_after_seconds": retry_after_seconds,
            "cooldown_seconds": cooldown_seconds,
            "request_metrics": request_metrics,
        })
        if outcome == "success":
            runtime["last_success"] = iso(finished)
        if cooldown_remaining > 0:
            runtime["rate_limited_until"] = iso(
                now() + dt.timedelta(seconds=cooldown_remaining)
            )
            runtime["rate_limit_cooldown_seconds"] = int(
                runtime.get("rate_limit_cooldown_seconds")
                or cooldown_seconds
                or cooldown_remaining
            )
        elif not rate_limit_seen:
            runtime.pop("rate_limited_until", None)
            runtime.pop("rate_limited_until_monotonic", None)
            runtime.pop("rate_limit_cooldown_seconds", None)
            runtime.pop("rate_limit_retry_after_seconds", None)
            runtime.pop("rate_limit_detected_at", None)
        source_state[source] = runtime
        log.info(
            "%s: seen=%s new=%s outcome=%s run_id=%s",
            source, len(jobs), new_jobs, outcome, run_id,
        )
    except Exception as exc:
        if request_metrics is None:
            request_metrics = _finish_source_run_metrics(source)
        finished = now()
        duration_seconds = max(0.0, time.monotonic() - started_monotonic)
        metadata = _source_run_error_metadata(exc)
        cooldown_remaining = (
            _linkedin_cooldown_remaining() if source == "linkedin"
            else _source_cooldown_remaining(source) if source in PUBLIC_ATS_RATE_LIMIT_SOURCES
            else 0.0
        )
        if source == "linkedin" and cooldown_remaining > 0:
            metadata["rate_limited"] = True
        if source in PUBLIC_ATS_RATE_LIMIT_SOURCES and cooldown_remaining > 0:
            metadata.update({
                "rate_limited": True,
                "http_status": 429,
                "error": "HTTP 429",
                "error_type": "HTTPError",
                "retry_after_seconds": source_state.get(source, {}).get(
                    "rate_limit_retry_after_seconds"
                ),
            })
        if metadata["rate_limited"]:
            outcome = "rate_limited"
        else:
            outcome = "failed"
        retry_after_seconds = metadata["retry_after_seconds"]
        if retry_after_seconds is None and source == "linkedin":
            retry_after_seconds = source_state.get(source, {}).get(
                "rate_limit_retry_after_seconds"
            )
        cooldown_seconds = None
        if cooldown_remaining > 0:
            cooldown_seconds = int(
                source_state.get(source, {}).get("rate_limit_cooldown_seconds")
                or cooldown_remaining
            )
        record_run(
            source, started_at, finished, len(jobs), new_jobs, metadata["error"],
            run_id=run_id,
            outcome=outcome,
            duration_seconds=duration_seconds,
            error_type=metadata["error_type"],
            http_status=metadata["http_status"],
            retry_after_seconds=retry_after_seconds,
            cooldown_seconds=cooldown_seconds,
            rate_limit_detected_at=(
                source_state.get(source, {}).get("rate_limit_detected_at")
                if (source == "linkedin" or source in PUBLIC_ATS_RATE_LIMIT_SOURCES) and metadata["rate_limited"] else None
            ),
            request_metrics=request_metrics,
        )
        runtime = dict(source_state.get(source, {}))
        runtime.update({
            "running": False,
            "current_run_id": None,
            "run_id": run_id,
            "last_run": iso(finished),
            "last_run_outcome": outcome,
            "last_run_duration_seconds": round(duration_seconds, 3),
            "last_success": runtime.get("last_success"),
            "jobs_seen": len(jobs),
            "new_jobs": new_jobs,
            "error": metadata["error"],
            "http_status": metadata["http_status"],
            "retry_after_seconds": retry_after_seconds,
            "cooldown_seconds": cooldown_seconds,
            "request_metrics": request_metrics,
        })
        if cooldown_remaining > 0:
            runtime["rate_limited_until"] = iso(
                now() + dt.timedelta(seconds=cooldown_remaining)
            )
            runtime["rate_limit_cooldown_seconds"] = cooldown_seconds
        source_state[source] = runtime
        log.error(
            "%s collector failed run_id=%s outcome=%s error_type=%s",
            source, run_id, outcome, metadata["error_type"],
        )
    finally:
        # A failed telemetry write can escape the error handler. Release the
        # provider marker so the scheduler can claim its next due board.
        runtime = source_state.get(source, {})
        if runtime.get("current_run_id") == run_id:
            runtime["running"] = False
            runtime["current_run_id"] = None


async def notification_worker() -> None:
    while not stop_event.is_set():
        try:
            from v2.telegram import (
                credentials_available,
                deliver_queued_notifications,
                recover_stale_claims,
            )

            legacy_notifications_enabled = _legacy_notifications_enabled(
                get_config(), credentials_available()
            )
            # If the member linked the same Telegram chat as the active legacy
            # recipient, the global ledger is the single delivery owner.
            legacy_chat_id = (
                os.getenv("JOB_RADAR_TELEGRAM_CHAT_ID")
                if legacy_notifications_enabled else None
            )
            if legacy_notifications_enabled:
                await asyncio.to_thread(recover_stale_claims)
                delivered = await asyncio.to_thread(deliver_queued_notifications, 10)
                if delivered:
                    log.info("telegram: delivered=%s", delivered)
        except Exception:
            log.exception("legacy Telegram worker failed")

        # Member delivery is independent of the legacy admin chat ID.
        try:
            user_delivered = await asyncio.to_thread(
                user_notifications.dispatch,
                DB_PATH,
                20,
                MATCHER_RULES_VERSION,
                legacy_chat_id,
            )
            if user_delivered:
                log.info("telegram: per-user delivered=%s", user_delivered)
        except Exception:
            log.exception("per-user Telegram worker failed")

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=15)
        except asyncio.TimeoutError:
            pass


async def _run_scheduled_board(
    claim: dict[str, Any],
    config: dict[str, Any],
) -> None:
    """Run exactly one allowlisted employer board and persist its scheduler result."""
    source = str(claim["source"])
    previous_run_id = source_state.get(source, {}).get("run_id")
    scoped_config = dict(config)
    scoped_config[str(claim["config_key"])] = [dict(claim["board_config"])]
    scoped_config.setdefault("source_enabled", {})[source] = True
    scheduled_metadata = {
        "board_key": claim["board_key"],
        "baseline_pending": bool(claim.get("baseline_pending")),
    }
    try:
        await asyncio.to_thread(run_source, source, scoped_config, scheduled_metadata)
        runtime = dict(source_state.get(source, {}))
        current_run_id = runtime.get("run_id")
        if not current_run_id or current_run_id == previous_run_id:
            # run_source skipped because another manual/source execution already
            # owned this provider. Release the claim; the due time is unchanged.
            board_scheduler.release_claim(str(DB_PATH), claim)
            return
        outcome = str(runtime.get("last_run_outcome") or "failed")
        error_type = None
        if outcome in {"rate_limited", "partial_rate_limited"}:
            error_type = "HTTPError"
        elif outcome in {"failed", "partial_failed"}:
            error_type = "CollectorError"
        result = board_scheduler.finish_poll(
            str(DB_PATH),
            claim,
            outcome=outcome,
            jobs_seen=int(runtime.get("jobs_seen") or 0),
            jobs_new=int(runtime.get("new_jobs") or 0),
            duration_seconds=runtime.get("last_run_duration_seconds"),
            error_type=error_type,
            cooldown_seconds=runtime.get("cooldown_seconds"),
        )
        log.info(
            "board scheduler: source=%s board=%s host=%s outcome=%s next_due_at=%s failures=%s",
            source, claim["board_key"], claim["host_key"], outcome,
            result["next_due_at"], result["consecutive_failures"],
        )
    except Exception:
        log.exception(
            "board scheduler task failed source=%s board=%s",
            source, claim.get("board_key"),
        )
        try:
            board_scheduler.finish_poll(
                str(DB_PATH), claim, outcome="failed", error_type="SchedulerTaskError",
            )
        except Exception:
            log.exception("unable to persist board scheduler failure")
            board_scheduler.release_claim(str(DB_PATH), claim)


async def scheduler() -> None:
    """Run global sources on their source cadence and ATS boards on durable due times."""
    next_run = {name: 0.0 for name in COLLECTORS}
    active_board_tasks: dict[str, asyncio.Task] = {}
    config_signature: str | None = None
    while not stop_event.is_set():
        config = get_config()
        current = time.monotonic()
        intervals = config.get("poll_seconds", {})
        enabled = config.get("source_enabled", {})

        # Keep the legacy provider-level scheduler for marketplaces/global
        # collectors. Employer ATS providers are exclusively scheduled below.
        for name in COLLECTORS:
            if name in board_scheduler.BOARD_CONFIG_KEYS:
                continue
            if not enabled.get(name, True):
                continue
            if name == "linkedin" and _linkedin_cooldown_remaining() > 0:
                continue
            if name in PUBLIC_ATS_RATE_LIMIT_SOURCES and _source_cooldown_remaining(name) > 0:
                continue
            if source_state.get(name, {}).get("running"):
                continue
            interval = max(60, int(intervals.get(name, 600)))
            if name == "linkedin":
                # The previous policy scanned two targets per 180s. Poll one
                # target per half-interval to smooth traffic without increasing
                # the steady-state request budget. Preserve slower configured
                # cadences and the existing 180s minimum source budget.
                interval = linkedin_target_scan_interval(interval)
            if current >= next_run[name]:
                next_run[name] = current + interval
                asyncio.create_task(asyncio.to_thread(run_source, name, config))

        # A signature change syncs the persistent schedule. Ordinary loops do
        # not rewrite due times or reset board history.
        board_config_view = {
            "source_enabled": config.get("source_enabled", {}),
            "poll_seconds": config.get("poll_seconds", {}),
            "paused_boards": config.get("paused_boards", []),
            **{
                key: config.get(key, [])
                for key in board_scheduler.BOARD_CONFIG_KEYS.values()
            },
        }
        signature = json.dumps(board_config_view, sort_keys=True, separators=(",", ":"))
        if signature != config_signature:
            configured_count = await asyncio.to_thread(
                board_scheduler.sync_config, str(DB_PATH), config
            )
            config_signature = signature
            log.info(
                "board scheduler: synchronized configured boards=%s",
                configured_count,
            )

        # One poll per provider at a time (source_state is provider-scoped), one
        # active board per host (SQLite host lease), and a conservative global
        # cap across different hosts. A failing board backs off independently.
        excluded_board_sources = set(active_board_tasks)
        excluded_board_sources.update(
            source for source in board_scheduler.BOARD_CONFIG_KEYS
            if source_state.get(source, {}).get("running")
        )
        # Board cooldowns are host-scoped in ats_board_host_poll_state. Do not
        # let an unrelated tenant on another host inherit a provider-wide 429.
        # Legacy provider cooldowns remain in source telemetry for diagnostics.
        while len(active_board_tasks) < board_scheduler.BOARD_SCHEDULER_MAX_CONCURRENT_HOSTS:
            claim = await asyncio.to_thread(
                board_scheduler.claim_due_board,
                str(DB_PATH),
                excluded_board_sources,
            )
            if claim is None:
                break
            source = str(claim["source"])
            task = asyncio.create_task(_run_scheduled_board(claim, config))
            active_board_tasks[source] = task
            excluded_board_sources.add(source)

            def _remove_finished(done: asyncio.Task, source_name: str = source) -> None:
                if active_board_tasks.get(source_name) is done:
                    active_board_tasks.pop(source_name, None)

            task.add_done_callback(_remove_finished)

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=2)
        except asyncio.TimeoutError:
            pass

    # Let already claimed polls finish and persist their outcomes before shutdown.
    if active_board_tasks:
        await asyncio.gather(*list(active_board_tasks.values()), return_exceptions=True)


async def global_ats_discovery_worker() -> None:
    try:
        initial_delay = max(0, int(os.getenv("JOB_BEEPER_GLOBAL_ATS_DISCOVERY_INITIAL_DELAY_SECONDS", "0")))
        interval = max(
            global_ats_discovery.COMMONCRAWL_MIN_INTERVAL_SECONDS,
            int(os.getenv("JOB_BEEPER_GLOBAL_ATS_DISCOVERY_INTERVAL_SECONDS", "120")),
        )
    except ValueError:
        initial_delay, interval = 0, 120
    if initial_delay:
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=initial_delay)
            return
        except asyncio.TimeoutError:
            pass
    while not stop_event.is_set():
        try:
            result = await asyncio.to_thread(run_commoncrawl_candidate_discovery)
            log.info(
                "Global ATS discovery cycle outcome=%s provider=%s candidates=%s auto_added=%s",
                result.get("outcome"), result.get("provider"),
                result.get("candidate_count", 0), result.get("auto_added", 0),
            )
        except Exception as exc:
            log.warning("Global ATS discovery cycle failed error_type=%s", type(exc).__name__)

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass


async def hiring_posts_worker() -> None:
    while not stop_event.is_set():
        interval = hiring_posts.POLL_SECONDS
        try:
            count = await asyncio.to_thread(
                hiring_posts.scan, DB_PATH, ingest_hiring_post_leads
            )
            log.info("Hiring posts scan accepted leads=%s", count)
        except Exception as exc:
            response = getattr(exc, "response", None)
            if response is not None and response.status_code == 429:
                interval = max(interval, _retry_after_seconds(response) or 0)
            log.warning("Hiring posts scan failed error_type=%s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass


def ingest_hiring_post_leads(posts: list[dict[str, Any]]) -> dict[int, int]:
    """Send HN hiring posts through the shared scoring and notification pipeline."""
    config = get_config()
    jobs = []
    for post in posts:
        post_id = int(post["id"])
        post_url = f"https://news.ycombinator.com/item?id={post_id}"
        apply_url = str(post.get("apply_url") or "")
        low = post.get("experience_min_years")
        high = post.get("experience_max_years")
        listing_experience = ""
        if low is not None and high is not None:
            listing_experience = f"{low:g}-{high:g} years"
        elif low is not None:
            listing_experience = f"{low:g}+ years"
        elif high is not None:
            listing_experience = f"Up to {high:g} years"
        source_details = {
            "job_board": "hackernews",
            "listing_url": post_url,
            "apply_url": apply_url,
            "key_skills": post.get("skills") or [],
            "listing_experience": listing_experience,
            "experience_min_years": low,
            "experience_max_years": high,
            "workplace_type": post.get("work_mode") or "",
            "employment_type": post.get("employment_type") or "",
            "salary": post.get("salary") or "",
            "seniority": post.get("seniority") or "",
        }
        jobs.append(normalize_job(
            "hackernews",
            f"hn-{post_id}",
            str(post.get("company") or ""),
            str(post.get("title") or ""),
            str(post.get("location") or "India"),
            post_url,
            parse_relative(post.get("posted_at")),
            "minute",
            str(post.get("description") or ""),
            description_format="markdown",
            source_details=source_details,
        ))

    if not jobs:
        return {}
    upsert_jobs(jobs, config)
    refresh_notification_decisions(config)

    source_ids = [f"hn-{int(post['id'])}" for post in posts]
    by_source_id = {}
    with db_lock, connect_sqlite(DB_PATH) as conn:
        for start in range(0, len(source_ids), 500):
            batch = source_ids[start:start + 500]
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"SELECT source_job_id,id FROM jobs WHERE source='hackernews' "
                f"AND source_job_id IN ({placeholders})",
                batch,
            ).fetchall()
            by_source_id.update(
                (str(source_id), int(job_id)) for source_id, job_id in rows
            )
    return {
        int(post["id"]): by_source_id[f"hn-{int(post['id'])}"]
        for post in posts if f"hn-{int(post['id'])}" in by_source_id
    }


def _refresh_startup_evaluations(config: dict[str, Any]) -> None:
    for name, refresh in (
        ("job", lambda: refresh_job_evaluations(config)),
        ("notification", lambda: refresh_notification_decisions(config)),
        ("member", refresh_configured_user_evaluations),
    ):
        try:
            changed = refresh()
            log.info("startup %s evaluation refresh complete changed=%s", name, changed)
        except Exception:
            log.exception("startup %s evaluation refresh failed", name)


@app.on_event("startup")
async def startup() -> None:
    configure_posthog_log_exporter()
    init_db()
    # Load the static GeoNames index before serving feed requests; its first lazy
    # build otherwise adds several seconds to the first response in each process.
    _place_index()
    app.state.job_search_index_task = asyncio.create_task(_build_job_search_fts_index_background())
    profile_taxonomy.init_schema(DB_PATH, _JOB_ROLE_CATEGORIES, resume_parser.SKILLS)
    try:
        profile_taxonomy.location_catalog_json(DB_PATH)
    except Exception:
        log.warning("Location catalog warmup failed; the first feed request will build it", exc_info=True)
    restore_linkedin_rate_limit_state()
    restore_workday_rate_limit_state()
    restore_source_rate_limit_state("smartrecruiters")
    restore_source_rate_limit_state("workable")
    restore_source_rate_limit_state("recruitee")
    restore_source_rate_limit_state("keka")
    restore_source_rate_limit_state("darwinbox")
    restore_source_rate_limit_state("hirebase")
    restore_source_rate_limit_state("theirstack_api")
    restore_source_rate_limit_state("brightdata_linkedin")
    ensure_runtime_config()
    config = get_config()
    # The inventory can be large. Keep API startup fast and refresh cached
    # scores in the background while feed queries continue using stored rows.
    app.state.startup_evaluations_task = asyncio.create_task(
        asyncio.to_thread(_refresh_startup_evaluations, config)
    )
    app.state.scheduler_task = asyncio.create_task(scheduler())
    app.state.notification_worker_task = asyncio.create_task(notification_worker())
    app.state.google_alerts_gmail_worker_task = asyncio.create_task(
        google_alerts_gmail_worker()
    )
    if os.getenv("JOB_BEEPER_ENABLE_GLOBAL_ATS_DISCOVERY", "").strip().lower() == "true":
        app.state.global_ats_discovery_task = asyncio.create_task(global_ats_discovery_worker())
    if config.get("hiring_posts_enabled") is True:
        app.state.hiring_posts_task = asyncio.create_task(hiring_posts_worker())


@app.on_event("shutdown")
async def shutdown() -> None:
    stop_event.set()
    for task_name in (
        "scheduler_task", "notification_worker_task",
        "google_alerts_gmail_worker_task", "global_ats_discovery_task", "hiring_posts_task",
    ):
        task = getattr(app.state, task_name, None)
        if task:
            await task
    if posthog_client is not None:
        try:
            posthog_client.flush(timeout_seconds=5)
        except Exception:
            log.warning("PostHog flush failed during shutdown", exc_info=True)
    shutdown_posthog_log_exporter()


SESSION_COOKIE_NAME = "job_beeper_session"
CSRF_COOKIE_NAME = "job_beeper_csrf"
CSRF_HEADER_NAME = "X-CSRF-Token"
GOOGLE_STATE_COOKIE_NAME = "job_beeper_google_state"
GOOGLE_ALERTS_GMAIL_STATE_COOKIE_NAME = "job_beeper_google_alerts_state"


class AuthLoginRequest(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(min_length=1, max_length=1024)


class AuthSignupRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    email: str = Field(max_length=254)
    password: str = Field(min_length=12, max_length=1024)


class PasswordResetRequest(BaseModel):
    email: str = Field(max_length=254)


class PasswordResetConfirm(BaseModel):
    token: str = Field(min_length=20, max_length=256)
    password: str = Field(min_length=12, max_length=1024)


class GoogleAlertsGmailConsentRequest(BaseModel):
    accepted: bool
    disclosure_version: str = Field(min_length=1, max_length=64)


def _is_localhost_ssh_tunnel(request: Request | None) -> bool:
    if request is None or (request.url.hostname or "").casefold() != "localhost":
        return False
    if request.url.scheme.lower() != "http":
        return False
    client_host = (getattr(request.client, "host", "") or "").casefold()
    # Docker SNATs host traffic sent to this Compose service's loopback-only
    # published port through the bridge gateway (172.18.0.1 in production).
    # Trust that gateway only for a localhost HTTP Host and without proxy
    # headers; the app port must remain bound to 127.0.0.1 on the host.
    if client_host not in {"127.0.0.1", "::1", "localhost", "172.18.0.1"}:
        return False
    headers = getattr(request, "headers", {})
    return not any(
        headers.get(name)
        for name in ("x-forwarded-for", "x-forwarded-proto", "x-forwarded-host", "forwarded")
    )


def _auth_cookie_secure(request: Request | None = None) -> bool:
    # Only plain-HTTP requests arriving directly over the SSH loopback tunnel
    # may omit Secure. Public/proxied requests retain the normal Secure flag.
    if _is_localhost_ssh_tunnel(request):
        return False
    value = os.getenv("JOB_BEEPER_COOKIE_SECURE", "true").strip().lower()
    return value not in {"0", "false", "no", "off"}


def _expected_login_origin(request: Request):
    local_tunnel = _is_localhost_ssh_tunnel(request)
    configured_origin = os.getenv("JOB_BEEPER_PUBLIC_ORIGIN", "").strip()
    expected = urlsplit(str(request.base_url) if local_tunnel else (configured_origin or str(request.base_url)))
    if (
        expected.scheme.lower() not in {"http", "https"}
        or not expected.netloc
        or expected.path not in {"", "/"}
        or expected.query
        or expected.fragment
    ):
        raise HTTPException(status_code=500, detail="Authentication public origin is misconfigured.")
    return expected


def _issue_user_session(request: Request, response: Response, user: dict[str, Any]) -> None:
    previous_session = request.cookies.get(SESSION_COOKIE_NAME, "")
    session_token, csrf_token, _ = auth.create_session(
        DB_PATH,
        int(user["id"]),
        previous_session_token=previous_session,
        login_email=str(user["email"]),
    )
    cookie_options = {
        "path": "/",
        "secure": _auth_cookie_secure(request),
        "samesite": "lax",
        "max_age": auth.SESSION_TTL_SECONDS,
    }
    response.set_cookie(
        key=SESSION_COOKIE_NAME, value=session_token, httponly=True, **cookie_options
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME, value=csrf_token, httponly=False, **cookie_options
    )


def _validate_auth_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if not origin:
        return
    supplied = urlsplit(origin)
    expected = _expected_login_origin(request)
    if (
        supplied.scheme.lower() != expected.scheme.lower()
        or supplied.netloc.lower() != expected.netloc.lower()
        or supplied.path not in {"", "/"}
        or supplied.query
        or supplied.fragment
    ):
        raise HTTPException(status_code=403, detail="Cross-origin authentication is not allowed.")


def _better_auth_enabled() -> bool:
    return os.getenv("JOB_BEEPER_AUTH_BACKEND", "").strip().casefold() == "better-auth"


def _better_auth_upstream(
    request: Request,
    path: str,
    *,
    method: str = "POST",
    payload: dict[str, Any] | None = None,
    raw_body: bytes | None = None,
    query_string: str = "",
):
    if not _better_auth_enabled():
        raise HTTPException(status_code=404, detail="Better Auth is disabled.")
    port = int(os.getenv("JOB_BEEPER_BETTER_AUTH_PORT", "8002"))
    url = f"http://127.0.0.1:{port}/api/auth/better/{path.lstrip('/')}"
    headers = {
        "host": request.headers.get("host", "127.0.0.1:8001"),
        "x-forwarded-host": request.headers.get("host", "127.0.0.1:8001"),
        "x-forwarded-proto": request.url.scheme,
        "x-forwarded-for": request.client.host if request.client else "127.0.0.1",
    }
    for name in ("origin", "cookie", "content-type", "user-agent"):
        value = request.headers.get(name)
        if value:
            headers[name] = value
    try:
        return requests.request(
            method.upper(),
            url,
            params=query_string,
            headers=headers,
            json=payload if raw_body is None and payload is not None else None,
            data=raw_body,
            timeout=(1.0, 8.0),
            allow_redirects=False,
        )
    except requests.RequestException:
        log.warning("Better Auth bridge unavailable path=%s", path)
        raise HTTPException(status_code=503, detail="Authentication service temporarily unavailable.") from None


def _better_auth_response(
    upstream,
    request: Request,
    *,
    body: dict[str, Any] | None = None,
    add_csrf: bool = False,
    status_code: int | None = None,
) -> Response:
    content = json.dumps(body, separators=(",", ":")).encode("utf-8") if body is not None else upstream.content
    response = Response(
        content=content,
        status_code=upstream.status_code if status_code is None else status_code,
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )
    for header in ("retry-after", "www-authenticate"):
        value = upstream.headers.get(header)
        if value:
            response.headers[header] = value
    raw_headers = getattr(upstream.raw, "headers", None)
    cookies = raw_headers.getlist("Set-Cookie") if raw_headers is not None else []
    for cookie in cookies:
        response.raw_headers.append((b"set-cookie", cookie.encode("latin-1")))
    if add_csrf:
        csrf_token = secrets.token_urlsafe(32)
        response.set_cookie(
            key=CSRF_COOKIE_NAME,
            value=csrf_token,
            httponly=False,
            path="/",
            secure=_auth_cookie_secure(request),
            samesite="lax",
        )
    return response


def _better_auth_payload(upstream) -> dict[str, Any]:
    try:
        payload = upstream.json()
    except ValueError:
        payload = {}
    return payload if isinstance(payload, dict) else {}


def _better_auth_login_response(request: Request, upstream, *, expected_role: str, email: str):
    payload = _better_auth_payload(upstream)
    if upstream.status_code >= 400:
        if upstream.status_code == 429:
            detail = "Too many sign-in attempts. Try again later."
        else:
            detail = "Invalid email or password."
        return _better_auth_response(
            upstream, request, body={"detail": detail}
        )
    if payload.get("twoFactorRedirect"):
        client_ip = request.client.host if request.client else "unknown"
        auth.record_login_attempt(DB_PATH, email, client_ip, success=True)
        return _better_auth_response(
            upstream,
            request,
            body={
                "two_factor_required": True,
                "methods": payload.get("twoFactorMethods", ["totp"]),
            },
        )
    identity = payload.get("user") or {}
    email = identity.get("email")
    identity_id = identity.get("id")
    if not isinstance(email, str) or not isinstance(identity_id, str):
        return _better_auth_response(
            upstream,
            request,
            status_code=502,
            body={"detail": "Authentication response was invalid."},
        )
    try:
        user, _created = auth.resolve_better_auth_user(
            DB_PATH,
            email=email,
            better_auth_user_id=identity_id,
            display_name=str(identity.get("name") or ""),
        )
    except ValueError:
        return _better_auth_response(upstream, request, body={"detail": "Invalid email or password."})
    if user["role"] != expected_role:
        # Don't forward the newly issued cookie to the wrong sign-in surface.
        return JSONResponse(status_code=401, content={"detail": "Invalid email or password."})
    client_ip = request.client.host if request.client else "unknown"
    auth.record_login_attempt(DB_PATH, email, client_ip, success=True)
    with DB_LOCK, connect_sqlite(DB_PATH) as conn:
        conn.execute("UPDATE users SET last_login_at=? WHERE id=?", (auth._utc_iso(), int(user["id"])))
    if user["role"] == "user":
        try:
            return _better_auth_response(
                upstream,
                request,
                body={"user": user, "onboarding": candidate_profile.onboarding_state(DB_PATH, int(user["id"]))},
                add_csrf=True,
            )
        except Exception:
            log.warning("Could not include onboarding state in Better Auth login response", exc_info=True)
    return _better_auth_response(upstream, request, body={"user": user}, add_csrf=True)


@app.api_route(
    "/api/auth/better/{path:path}",
    methods=["GET", "POST"],
    include_in_schema=False,
)
async def better_auth_plugin_proxy(path: str, request: Request):
    """Expose only Better Auth session and 2FA endpoints through the same origin."""
    method = request.method.upper()
    normalized_path = path.strip("/")
    allowed = {
        ("GET", "get-session"),
        ("POST", "two-factor/enable"),
        ("POST", "two-factor/disable"),
        ("POST", "two-factor/verify-totp"),
        ("POST", "two-factor/verify-backup-code"),
    }
    if not _better_auth_enabled() or (method, normalized_path) not in allowed:
        raise HTTPException(status_code=404, detail="Authentication endpoint not found.")

    if method == "POST":
        _validate_auth_origin(request)
        has_session_cookie = bool(
            request.cookies.get("better-auth.session_token")
            or request.cookies.get("__Secure-better-auth.session_token")
        )
        if has_session_cookie:
            get_current_user(request)
            cookie_token = request.cookies.get(CSRF_COOKIE_NAME, "")
            header_token = request.headers.get(CSRF_HEADER_NAME, "")
            if not cookie_token or not header_token or not secrets.compare_digest(cookie_token, header_token):
                raise HTTPException(status_code=403, detail="CSRF validation failed.")

    raw_body = await request.body() if method == "POST" else None
    upstream = await asyncio.to_thread(
        _better_auth_upstream,
        request,
        normalized_path,
        method=method,
        raw_body=raw_body,
        query_string=request.url.query,
    )
    add_csrf = method == "POST" and normalized_path in {
        "two-factor/verify-totp",
        "two-factor/verify-backup-code",
    } and upstream.status_code < 400
    return _better_auth_response(upstream, request, add_csrf=add_csrf)


def get_current_user(request: Request) -> dict[str, Any]:
    authorization = request.headers.get("authorization", "")
    if authorization:
        scheme, _, token = authorization.partition(" ")
        if scheme.casefold() != "bearer" or not token.strip():
            raise HTTPException(status_code=401, detail="Authentication required.")
        try:
            claims = clerk_auth.verify_session_token(token.strip())
            email = claims.get("email")
            verified = claims.get("email_verified") is True or claims.get("email_verified") == "true"
            subject = claims.get("sub")
            if not isinstance(email, str) or not isinstance(subject, str):
                raise ValueError("Required identity claims are missing.")
            user = auth.get_clerk_user(
                DB_PATH, subject=subject, email=email, email_verified=verified
            )
            if user is None:
                user, created = auth.resolve_clerk_user(
                    DB_PATH, subject=subject, email=email, email_verified=verified
                )
                if created:
                    display_name = " ".join(
                        str(claims.get(name) or "").strip()
                        for name in ("first_name", "last_name")
                    ).strip()
                    candidate_profile.ensure_profile(
                        DB_PATH, user["id"], display_name=display_name, required=True
                    )
                    user_preferences.ensure_user_preferences(DB_PATH, user["id"])
        except Exception as exc:
            if isinstance(exc, HTTPException):
                raise
            log.info("Clerk session rejected (%s)", type(exc).__name__)
            raise HTTPException(status_code=401, detail="Authentication required.") from None
        request.state.auth_method = "clerk"
        request.state.current_user = user
        return user

    better_auth_cookie = request.cookies.get("better-auth.session_token") or request.cookies.get(
        "__Secure-better-auth.session_token"
    )
    if _better_auth_enabled() and better_auth_cookie:
        session = _better_auth_upstream(request, "get-session", method="GET")
        if session.status_code >= 500:
            raise HTTPException(status_code=503, detail="Authentication service temporarily unavailable.")
        payload = _better_auth_payload(session)
        identity = payload.get("user") if session.status_code == 200 else None
        if not isinstance(identity, dict) or not isinstance(identity.get("email"), str) or not isinstance(identity.get("id"), str):
            raise HTTPException(status_code=401, detail="Authentication required.")
        try:
            user, created = auth.resolve_better_auth_user(
                DB_PATH,
                email=identity["email"],
                better_auth_user_id=identity["id"],
                display_name=str(identity.get("name") or ""),
            )
        except ValueError:
            raise HTTPException(status_code=401, detail="Authentication required.") from None
        if created:
            with _posthog_user_context(user):
                _capture_posthog_event("user_signed_up")
        request.state.auth_method = "better_auth"
        request.state.current_user = user
        return user

    session_token = request.cookies.get(SESSION_COOKIE_NAME)
    user = auth.get_session_user(DB_PATH, session_token or "")
    if user is None:
        raise HTTPException(status_code=401, detail="Authentication required.")
    request.state.current_user = user
    return user


@contextmanager
def _posthog_user_context(user: dict[str, Any]):
    """Bind the authenticated account to every PostHog call in this request."""
    if posthog_client is None:
        yield
        return

    distinct_id = str(user["id"])
    try:
        context = posthog_client.new_context()
        context.__enter__()
    except Exception:
        log.warning("PostHog context unavailable")
        yield
        return
    try:
        try:
            posthog_client.identify_context(distinct_id)
            posthog_client.set(
                distinct_id=distinct_id,
                properties={"role": user["role"]},
            )
        except Exception:
            log.warning("PostHog user identification failed", exc_info=True)
        yield
    finally:
        try:
            context.__exit__(None, None, None)
        except Exception:
            log.warning("PostHog context cleanup failed")


def require_authenticated(
    request: Request,
    user: dict[str, Any] = Depends(get_current_user),
):
    auth_method = getattr(request.state, "auth_method", "")
    if request.method not in {"GET", "HEAD", "OPTIONS"} and auth_method != "clerk":
        session_token = request.cookies.get(SESSION_COOKIE_NAME, "")
        cookie_token = request.cookies.get(CSRF_COOKIE_NAME, "")
        header_token = request.headers.get(CSRF_HEADER_NAME, "")
        csrf_ok = bool(
            cookie_token
            and header_token
            and secrets.compare_digest(cookie_token, header_token)
            and (
                auth_method == "better_auth"
                or auth.validate_csrf(DB_PATH, session_token, header_token)
            )
        )
        if not csrf_ok:
            raise HTTPException(status_code=403, detail="CSRF validation failed.")
        if auth_method == "better_auth":
            _validate_auth_origin(request)
    onboarding_read_paths = {
        ("GET", "/api/profile-taxonomy/options"),
        ("POST", "/api/profile-taxonomy/requests"),
        ("POST", "/api/profile-taxonomy/suggested-roles"),
    }
    allowed_during_setup = request.url.path in {"/api/auth/me", "/api/auth/logout"} or (
        request.method, request.url.path
    ) in onboarding_read_paths
    if user.get("role") != "admin" and not allowed_during_setup:
        setup = candidate_profile.onboarding_state(DB_PATH, int(user["id"]))
        if setup["required"] and not request.url.path.startswith("/api/onboarding"):
            raise HTTPException(status_code=428, detail="Complete your profile setup before using the job workspace.")
    with _posthog_user_context(user):
        yield user


def _enforce_member_action_limit(
    user: dict[str, Any],
    action: str,
    *,
    limit: int,
    window_seconds: int = 3600,
    detail: str,
) -> None:
    if auth.consume_user_action(DB_PATH, int(user["id"]), action, limit, window_seconds):
        return
    retry_after = max(1, int(window_seconds - (time.time() % window_seconds)))
    raise HTTPException(
        status_code=429,
        detail=detail,
        headers={"Retry-After": str(retry_after)},
    )


def require_admin(
    request: Request,
    user: dict[str, Any] = Depends(require_authenticated),
) -> dict[str, Any]:
    if getattr(request.state, "auth_method", "") == "clerk":
        raise HTTPException(
            status_code=401,
            detail={"code": "admin_login_required", "login_url": "/admin/login"},
        )
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Administrator access required.")
    return user


@app.post("/api/auth/login")
def auth_login(
    payload: AuthLoginRequest,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
):
    # Prevent login CSRF: browser form/fetch submissions carry Origin. Non-browser
    # clients may omit it, but a supplied origin must match this same-origin API.
    _validate_auth_origin(request)

    client_ip = request.client.host if request.client else "unknown"
    email = payload.email.strip().lower()
    try:
        if auth.begin_login_attempt(DB_PATH, email, client_ip):
            raise HTTPException(status_code=429, detail="Too many login attempts. Try again later.")
    except ValueError:
        pass

    if _better_auth_enabled():
        upstream = _better_auth_upstream(
            request,
            "sign-in/email",
            payload={"email": email, "password": payload.password},
        )
        if upstream.status_code >= 400:
            auth.record_login_attempt(DB_PATH, email, client_ip, success=False)
            return _better_auth_response(
                upstream,
                request,
                body={"detail": "Too many login attempts. Try again later." if upstream.status_code == 429 else "Invalid email or password."},
            )
        return _better_auth_login_response(request, upstream, expected_role="user", email=email)

    user = auth.verify_user(DB_PATH, email, payload.password)
    if user is None or user["role"] == "admin":
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    with _posthog_user_context(user):
        _capture_posthog_event(
            "user_logged_in", properties={"authentication_method": "password"}
        )

        # A successful login replaces any browser session cookie already presented.
        _issue_user_session(request, response, user)
        result = {"user": user}
        if user["role"] == "user":
            # Let the browser enter the workspace without a second serial
            # request just to decide whether first-run setup is still needed.
            try:
                result["onboarding"] = candidate_profile.onboarding_state(DB_PATH, int(user["id"]))
            except Exception:
                log.warning("Could not include onboarding state in login response", exc_info=True)
        background_tasks.add_task(
            auth.rehash_user_password, DB_PATH, int(user["id"]), payload.password
        )
        return result


@app.post("/api/admin/auth/login")
def admin_auth_login(
    payload: AuthLoginRequest,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
):
    """Authenticate local admin credentials; Clerk remains the member sign-in."""
    _validate_auth_origin(request)
    client_ip = request.client.host if request.client else "unknown"
    email = payload.email.strip().lower()
    try:
        if auth.begin_login_attempt(DB_PATH, email, client_ip):
            raise HTTPException(status_code=429, detail="Too many sign-in attempts. Try again later.")
    except ValueError:
        pass

    if _better_auth_enabled():
        upstream = _better_auth_upstream(
            request,
            "sign-in/email",
            payload={"email": email, "password": payload.password},
        )
        if upstream.status_code >= 400:
            auth.record_login_attempt(DB_PATH, email, client_ip, success=False)
            return _better_auth_response(
                upstream,
                request,
                body={"detail": "Too many sign-in attempts. Try again later." if upstream.status_code == 429 else "Invalid email or password."},
            )
        return _better_auth_login_response(request, upstream, expected_role="admin", email=email)

    user = auth.verify_user(DB_PATH, email, payload.password)
    if user is None or user["role"] != "admin":
        raise HTTPException(status_code=401, detail="Invalid email or password.")

    _issue_user_session(request, response, user)
    _capture_posthog_event(
        "user_logged_in", properties={"authentication_method": "admin_password"}
    )
    background_tasks.add_task(
        auth.rehash_user_password, DB_PATH, int(user["id"]), payload.password
    )
    return {"user": user}


@app.post("/api/auth/signup", status_code=201)
def auth_signup(payload: AuthSignupRequest, request: Request, response: Response):
    """Create a member account and issue a session for the required first-run setup."""
    _validate_auth_origin(request)
    client_ip = request.client.host if request.client else "unknown"
    if not candidate_profile.allow_signup_attempt(DB_PATH, client_ip):
        raise HTTPException(status_code=429, detail="Too many account creation attempts. Try again later.")
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Enter your name.")
    if _better_auth_enabled():
        upstream = _better_auth_upstream(
            request,
            "sign-up/email",
            payload={"name": name, "email": payload.email.strip().lower(), "password": payload.password},
        )
        if upstream.status_code >= 400:
            result = _better_auth_payload(upstream)
            duplicate = "already" in str(result.get("message", "")).casefold()
            detail = (
                "An account with this email already exists. Sign in or reset your password."
                if duplicate else str(result.get("message") or "Enter a valid email and password.")
            )
            return _better_auth_response(
                upstream, request,
                body={"detail": detail},
                status_code=409 if duplicate else upstream.status_code,
            )
        identity = _better_auth_payload(upstream).get("user") or {}
        if not isinstance(identity.get("id"), str) or not isinstance(identity.get("email"), str):
            return JSONResponse(status_code=502, content={"detail": "Authentication response was invalid."})
        try:
            user, _created = auth.resolve_better_auth_user(
                DB_PATH,
                email=identity["email"],
                better_auth_user_id=identity["id"],
                display_name=name,
            )
        except ValueError:
            return JSONResponse(status_code=409, content={"detail": "An account with this email already exists."})
        with _posthog_user_context(user):
            _capture_posthog_event("user_signed_up")
        return _better_auth_response(
            upstream,
            request,
            body={"user": user, "onboarding_required": True},
            add_csrf=True,
            status_code=201,
        )
    try:
        user = auth.create_user(DB_PATH, payload.email, payload.password, role="user")
    except ValueError as exc:
        if "already exists" in str(exc).lower():
            raise HTTPException(
                status_code=409,
                detail="An account with this email already exists. Sign in or reset your password.",
            ) from None
        raise HTTPException(status_code=422, detail="Enter a valid email and password.") from None
    with _posthog_user_context(user):
        candidate_profile.ensure_profile(DB_PATH, user["id"], display_name=name, required=True)
        user_preferences.ensure_user_preferences(DB_PATH, user["id"])
        _capture_posthog_event("user_signed_up")
        _issue_user_session(request, response, user)
        return {"user": user, "onboarding_required": True}


@app.post("/api/auth/password-reset/request", status_code=202)
def auth_password_reset_request(payload: PasswordResetRequest, request: Request):
    _validate_auth_origin(request)
    better_auth_email_configured = bool(
        os.getenv("JOB_BEEPER_SMTP_HOST", "").strip()
        and os.getenv("JOB_BEEPER_SMTP_FROM", "").strip()
    )
    if _better_auth_enabled():
        email_configured = better_auth_email_configured
    else:
        email_configured = auth.password_reset_email_configured()
    if not email_configured:
        raise HTTPException(
            status_code=503,
            detail="Password reset email is not configured. Contact the administrator.",
        )
    client_ip = request.client.host if request.client else "unknown"
    if not auth.allow_password_reset_request(DB_PATH, payload.email, client_ip):
        return {"message": "If the account exists, a reset link will be sent shortly."}
    if _better_auth_enabled():
        expected = _expected_login_origin(request)
        upstream = _better_auth_upstream(
            request,
            "request-password-reset",
            payload={
                "email": payload.email.strip().lower(),
                "redirectTo": f"{expected.scheme}://{expected.netloc}/dashboard/",
            },
        )
        if upstream.status_code >= 400:
            log.warning("Better Auth reset request failed status=%s", upstream.status_code)
            raise HTTPException(status_code=503, detail="The reset email could not be sent. Please try again later.")
        return {"message": "If the account exists, a reset link will be sent shortly."}
    issued = auth.create_password_reset_token(DB_PATH, payload.email)
    if issued is not None:
        recipient, token = issued
        expected = _expected_login_origin(request)
        origin = f"{expected.scheme}://{expected.netloc}"
        reset_url = f"{origin}/dashboard/#reset-password={token}"
        try:
            auth.send_password_reset_email(recipient, reset_url)
        except Exception as exc:
            auth.discard_password_reset_token(DB_PATH, token)
            log.error("password reset email delivery failed error_type=%s", type(exc).__name__)
            raise HTTPException(
                status_code=503,
                detail="The reset email could not be sent. Please try again later.",
            ) from None
    return {"message": "If the account exists, a reset link will be sent shortly."}


@app.post("/api/auth/password-reset/confirm")
def auth_password_reset_confirm(payload: PasswordResetConfirm, request: Request):
    _validate_auth_origin(request)
    if _better_auth_enabled():
        try:
            auth._validate_password(payload.password)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        upstream = _better_auth_upstream(
            request,
            "reset-password",
            payload={"token": payload.token, "newPassword": payload.password},
        )
        if upstream.status_code >= 400:
            return _better_auth_response(
                upstream,
                request,
                body={"detail": "This reset link is invalid or expired. Request a new one."},
            )
        return {"message": "Password updated. Sign in with your new password."}
    try:
        completed = auth.complete_password_reset(DB_PATH, payload.token, payload.password)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if not completed:
        raise HTTPException(status_code=400, detail="This reset link is invalid or expired. Request a new one.")
    return {"message": "Password updated. Sign in with your new password."}


@app.get("/api/auth/google/status")
def google_auth_status():
    try:
        configured = google_oauth.load_config() is not None
    except ValueError:
        configured = False
    return {"enabled": configured}


@app.get("/api/auth/google/start")
def google_auth_start():
    try:
        config = google_oauth.load_config()
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if config is None:
        raise HTTPException(status_code=503, detail="Google sign-in is not configured.")
    authorization_url = google_oauth.create_authorization_url(DB_PATH, config)
    state = parse_qs(urlsplit(authorization_url).query).get("state", [""])[0]
    response = RedirectResponse(authorization_url, status_code=302)
    response.set_cookie(
        key=GOOGLE_STATE_COOKIE_NAME,
        value=state,
        httponly=True,
        secure=_auth_cookie_secure(),
        samesite="lax",
        max_age=google_oauth.STATE_TTL_SECONDS,
        path="/api/auth/google",
    )
    return response


@app.get("/api/auth/google/callback")
def google_auth_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
):
    failure_url = "/dashboard/?google_auth=failed"

    def finish_redirect(url: str):
        redirect = RedirectResponse(url, status_code=303)
        redirect.delete_cookie(
            key=GOOGLE_STATE_COOKIE_NAME,
            httponly=True,
            secure=_auth_cookie_secure(),
            samesite="lax",
            path="/api/auth/google",
        )
        return redirect

    # Validate and consume the one-time state before interpreting either a
    # successful authorization or Google's cancellation/error response.
    browser_state = request.cookies.get(GOOGLE_STATE_COOKIE_NAME, "")
    if not browser_state or not state or not secrets.compare_digest(browser_state, state):
        return finish_redirect(failure_url)
    state_data = google_oauth.consume_authorization_state(DB_PATH, state)
    if state_data is None:
        return finish_redirect(failure_url)
    if error:
        return finish_redirect("/dashboard/?google_auth=cancelled")

    try:
        config = google_oauth.load_config()
    except ValueError:
        return finish_redirect(failure_url)
    if config is None:
        return finish_redirect(failure_url)

    expected_nonce, code_verifier = state_data
    try:
        identity = google_oauth.exchange_code_for_identity(code, code_verifier, config)
        if not google_oauth.validate_nonce(identity["claims"], expected_nonce):
            raise ValueError("Google identity nonce validation failed.")
        with connect_sqlite(DB_PATH) as conn:
            known_google_identity = conn.execute(
                "SELECT 1 FROM google_oauth_identities WHERE subject=?", (identity["subject"],)
            ).fetchone()
            known_email = conn.execute(
                "SELECT 1 FROM users WHERE email_normalized=?", (identity["email"].strip().lower(),)
            ).fetchone()
        is_new_member = known_google_identity is None and known_email is None
        user = auth.create_or_link_google_user(
            DB_PATH, identity["email"], identity["subject"]
        )
        with _posthog_user_context(user):
            candidate_profile.ensure_profile(
                DB_PATH, user["id"], display_name=str(identity["claims"].get("name") or ""),
                required=is_new_member,
            )
            user_preferences.ensure_user_preferences(DB_PATH, user["id"])
            _capture_posthog_event(
                "user_logged_in", properties={"authentication_method": "google"}
            )
            response = finish_redirect("/dashboard/")
            _issue_user_session(request, response, user)
            return response
    except Exception as exc:
        log.warning("Google sign-in failed error_type=%s", type(exc).__name__)
        return finish_redirect(failure_url)


def _require_telegram_account_access(user: dict[str, Any]) -> int:
    """Allow members and an explicitly designated owner or pilot administrator."""
    user_id = int(user["id"])
    if user.get("role") != "admin":
        return user_id
    if os.getenv("JOB_BEEPER_TELEGRAM_PILOT_ADMIN_ID", "").strip() == str(user_id):
        return user_id
    try:
        config = google_alerts_gmail.load_config()
    except google_alerts_gmail.GoogleAlertsGmailError:
        config = None
    if config is None or user_id != int(config.owner_user_id):
        raise HTTPException(
            status_code=403,
            detail="Telegram linking for administrators requires a configured pilot or personal Gmail owner account.",
        )
    return user_id


def _google_alerts_gmail_config(
    *,
    require_live_access: bool = True,
) -> google_alerts_gmail.GmailIntegrationConfig:
    try:
        config = google_alerts_gmail.load_config()
    except google_alerts_gmail.GoogleAlertsGmailError:
        raise HTTPException(
            status_code=503,
            detail="Personal Gmail integration configuration is incomplete.",
        ) from None
    if config is None:
        raise HTTPException(
            status_code=503,
            detail="Personal Gmail integration is not configured.",
        )
    if require_live_access and not config.live_access_enabled:
        raise HTTPException(
            status_code=503,
            detail="Personal Gmail access is disabled pending owner setup and the restricted-data policy gate.",
        )
    return config


@app.post("/api/integrations/google-alerts/gmail/consent")
def google_alerts_gmail_record_consent(
    payload: GoogleAlertsGmailConsentRequest,
    user: dict[str, Any] = Depends(require_admin),
):
    config = _google_alerts_gmail_config()
    if int(user["id"]) != config.owner_user_id:
        raise HTTPException(status_code=404, detail="Integration not found.")
    try:
        google_alerts_gmail.record_data_use_consent(
            DB_PATH,
            int(user["id"]),
            config,
            accepted=payload.accepted,
            disclosure_version=payload.disclosure_version,
        )
    except google_alerts_gmail.GoogleAlertsGmailError:
        raise HTTPException(
            status_code=400,
            detail="The current Gmail data-use disclosure must be accepted before connecting.",
        ) from None
    return {
        "consented": True,
        "disclosure_version": google_alerts_gmail.DATA_USE_DISCLOSURE_VERSION,
    }


@app.get("/api/integrations/google-alerts/gmail/status")
def google_alerts_gmail_status(
    user: dict[str, Any] = Depends(require_admin),
):
    try:
        config = google_alerts_gmail.load_config()
    except google_alerts_gmail.GoogleAlertsGmailError:
        return {"configured": False, "enabled": False, "connected": False}
    if config is None or int(user["id"]) != config.owner_user_id:
        return {"configured": config is not None, "enabled": False, "connected": False}
    return {
        "configured": True,
        "enabled": bool(config.live_access_enabled),
        "sync_mode": config.sync_mode,
        "poll_interval_seconds": config.poll_interval_seconds,
        "connected": google_alerts_gmail.has_credentials(DB_PATH),
        "sync": google_alerts_gmail.sync_state(DB_PATH),
        "notifications": {
            "settings": user_notifications.get_settings(DB_PATH, int(user["id"])),
            "historical_delivery": user_notifications.gmail_historical_delivery_summary(
                DB_PATH, int(user["id"])
            ),
        },
    }


@app.post("/api/integrations/google-alerts/gmail/notifications/pause")
def google_alerts_gmail_notifications_pause(
    user: dict[str, Any] = Depends(require_admin),
):
    config = _google_alerts_gmail_config(require_live_access=False)
    if int(user["id"]) != config.owner_user_id:
        raise HTTPException(status_code=404, detail="Integration not found.")
    settings = user_notifications.set_gmail_backfill_paused(
        DB_PATH, int(user["id"]), True
    )
    return {"notifications": settings}


@app.post("/api/integrations/google-alerts/gmail/notifications/resume")
def google_alerts_gmail_notifications_resume(
    user: dict[str, Any] = Depends(require_admin),
):
    config = _google_alerts_gmail_config(require_live_access=False)
    if int(user["id"]) != config.owner_user_id:
        raise HTTPException(status_code=404, detail="Integration not found.")
    settings = user_notifications.set_gmail_backfill_paused(
        DB_PATH, int(user["id"]), False
    )
    return {"notifications": settings}


@app.post("/api/integrations/google-alerts/gmail/notifications/retry")
def google_alerts_gmail_notifications_retry(
    user: dict[str, Any] = Depends(require_admin),
):
    config = _google_alerts_gmail_config(require_live_access=False)
    if int(user["id"]) != config.owner_user_id:
        raise HTTPException(status_code=404, detail="Integration not found.")
    retried = user_notifications.retry_gmail_historical_notifications(
        DB_PATH, int(user["id"])
    )
    return {
        "requeued": retried,
        "historical_delivery": user_notifications.gmail_historical_delivery_summary(
            DB_PATH, int(user["id"])
        ),
    }


@app.get("/api/integrations/google-alerts/gmail/connect")
def google_alerts_gmail_connect(
    request: Request,
    user: dict[str, Any] = Depends(require_admin),
):
    config = _google_alerts_gmail_config()
    if int(user["id"]) != config.owner_user_id:
        raise HTTPException(status_code=404, detail="Integration not found.")
    if not google_alerts_gmail.consume_data_use_consent(
        DB_PATH, int(user["id"]), config
    ):
        raise HTTPException(
            status_code=403,
            detail="Review and accept the current Gmail data-use disclosure in Account before connecting.",
        )
    authorization_url = google_alerts_gmail.create_authorization_url(
        DB_PATH, int(user["id"]), config
    )
    state = parse_qs(urlsplit(authorization_url).query).get("state", [""])[0]
    response = RedirectResponse(authorization_url, status_code=302)
    response.set_cookie(
        key=GOOGLE_ALERTS_GMAIL_STATE_COOKIE_NAME,
        value=state,
        httponly=True,
        secure=_auth_cookie_secure(request),
        samesite="lax",
        max_age=google_alerts_gmail.STATE_TTL_SECONDS,
        path=google_alerts_gmail.CALLBACK_PATH,
    )
    return response


@app.get(google_alerts_gmail.CALLBACK_PATH)
def google_alerts_gmail_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
    user: dict[str, Any] = Depends(require_admin),
):
    config = _google_alerts_gmail_config()
    failure_url = "/dashboard/?gmail_connect=failed"

    def finish_redirect(url: str):
        response = RedirectResponse(url, status_code=303)
        response.delete_cookie(
            key=GOOGLE_ALERTS_GMAIL_STATE_COOKIE_NAME,
            httponly=True,
            secure=_auth_cookie_secure(request),
            samesite="lax",
            path=google_alerts_gmail.CALLBACK_PATH,
        )
        return response

    if int(user["id"]) != config.owner_user_id:
        return finish_redirect(failure_url)
    browser_state = request.cookies.get(GOOGLE_ALERTS_GMAIL_STATE_COOKIE_NAME, "")
    if (
        not browser_state
        or not state
        or not secrets.compare_digest(browser_state, state)
    ):
        return finish_redirect(failure_url)
    state_data = google_alerts_gmail.consume_authorization_state(DB_PATH, state)
    if state_data is None or int(state_data[0]) != int(user["id"]):
        return finish_redirect(failure_url)
    if error:
        return finish_redirect("/dashboard/?gmail_connect=cancelled")

    try:
        token_data = google_alerts_gmail.exchange_authorization_code(
            code, state_data[1], config
        )
        client = google_alerts_gmail.GmailApiClient(token_data["access_token"])
        profile = client.get_profile()
        if profile["email_address"] != config.owner_email:
            raise google_alerts_gmail.GoogleAlertsGmailError("gmail_account_not_owner")
        # Require the user-created label before retaining a refresh token.
        client.resolve_alert_label_id()
        google_alerts_gmail.save_credentials(
            DB_PATH,
            int(user["id"]),
            profile["email_address"],
            token_data["refresh_token"],
            token_data["scopes"],
            config,
        )
    except google_alerts_gmail.GoogleAlertsGmailError as exc:
        log.warning("Personal Gmail connection rejected error_code=%s", exc.code)
        return finish_redirect(failure_url)
    except Exception as exc:
        log.warning(
            "Personal Gmail connection failed error_type=%s", type(exc).__name__
        )
        return finish_redirect(failure_url)

    return finish_redirect("/dashboard/?gmail_connect=connected")


@app.post("/api/integrations/google-alerts/gmail/disconnect")
def google_alerts_gmail_disconnect(
    user: dict[str, Any] = Depends(require_admin),
):
    config = _google_alerts_gmail_config(require_live_access=False)
    if int(user["id"]) != config.owner_user_id:
        raise HTTPException(status_code=404, detail="Integration not found.")
    google_alerts_gmail.disconnect(DB_PATH, config)
    return {"disconnected": True}


def require_google_alerts_pubsub(request: Request):
    config = _google_alerts_gmail_config()
    if (
        config.sync_mode != "push"
        or not config.push_audience
        or not config.push_service_account_email
        or not config.pubsub_subscription
    ):
        raise HTTPException(status_code=404, detail="Push synchronization is not configured.")
    authorization = request.headers.get("authorization", "")
    if not google_alerts_gmail.verify_pubsub_oidc_token(
        authorization,
        audience=config.push_audience,
        expected_service_account_email=config.push_service_account_email,
    ):
        raise HTTPException(status_code=401, detail="Unauthenticated push.")
    return config


@app.post("/api/integrations/google-alerts/gmail/pubsub")
async def google_alerts_gmail_pubsub_push(
    request: Request,
    config: google_alerts_gmail.GmailIntegrationConfig = Depends(require_google_alerts_pubsub),
):
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > google_alerts_gmail.MAX_PUSH_BODY_BYTES:
                raise HTTPException(status_code=413, detail="Push payload too large.")
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid push payload.") from None
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > google_alerts_gmail.MAX_PUSH_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Push payload too large.")
    try:
        event = google_alerts_gmail.decode_pubsub_push(bytes(body))
        google_alerts_gmail.store_pubsub_push(
            DB_PATH,
            subscription=event["subscription"],
            expected_subscription=config.pubsub_subscription,
            pubsub_message_id=event["pubsub_message_id"],
            history_id=event["history_id"],
            email_address=event["email_address"],
        )
    except google_alerts_gmail.GoogleAlertsGmailError as exc:
        status = 403 if exc.code in {
            "gmail_pubsub_subscription_mismatch",
            "gmail_pubsub_mailbox_mismatch",
        } else 400
        raise HTTPException(status_code=status, detail="Invalid push event.") from None
    return Response(status_code=204)


@app.get("/api/auth/me")
def auth_me(user: dict[str, Any] = Depends(require_authenticated)):
    return {"user": user}


@app.get("/api/auth/clerk/config")
def clerk_config():
    key = clerk_auth.publishable_key()
    return {
        "enabled": bool(key),
        "publishable_key": key,
        "frontend_api": clerk_auth.frontend_api() if key else "",
    }


@app.post("/api/auth/logout")
def auth_logout(
    request: Request,
    response: Response,
    user: dict[str, Any] = Depends(require_authenticated),
):
    if getattr(request.state, "auth_method", "") == "clerk":
        return {"status": "logged_out"}
    if getattr(request.state, "auth_method", "") == "better_auth":
        upstream = _better_auth_upstream(request, "sign-out", payload={})
        result = _better_auth_response(upstream, request, body={"status": "logged_out"})
        result.delete_cookie(
            key=CSRF_COOKIE_NAME,
            path="/",
            secure=_auth_cookie_secure(request),
            samesite="lax",
        )
        return result
    session_token = request.cookies.get(SESSION_COOKIE_NAME, "")
    cookie_token = request.cookies.get(CSRF_COOKIE_NAME, "")
    header_token = request.headers.get(CSRF_HEADER_NAME, "")
    if (
        not cookie_token
        or not header_token
        or not secrets.compare_digest(cookie_token, header_token)
        or not auth.validate_csrf(DB_PATH, session_token, header_token)
    ):
        raise HTTPException(status_code=403, detail="CSRF validation failed.")
    auth.revoke_session(DB_PATH, session_token)
    cookie_options = {
        "path": "/",
        "secure": _auth_cookie_secure(request),
        "samesite": "lax",
    }
    response.delete_cookie(key=SESSION_COOKIE_NAME, httponly=True, **cookie_options)
    response.delete_cookie(key=CSRF_COOKIE_NAME, httponly=False, **cookie_options)
    return {"status": "logged_out"}


@app.get("/health")
def health():
    # Public liveness endpoint: keep internal paths and operational diagnostics private.
    return {
        "status": "ok",
        "version": app.version,
        "uptime_seconds": int(time.monotonic() - started),
    }



@app.get("/api/preferences")
def read_user_preferences(
    user: dict[str, Any] = Depends(require_authenticated),
    background_tasks: BackgroundTasks = None,
):
    if user["role"] == "admin":
        user_preferences.migrate_first_admin_preferences(DB_PATH, get_config())
    preferences = user_preferences.get_user_preferences(DB_PATH, user["id"])
    if preferences["onboarding_complete"]:
        schedule_user_job_evaluation_initialization(
            background_tasks, int(user["id"]), preferences
        )
    return {"preferences": preferences}


def _parse_resume_with_taxonomy(filename: str, content: bytes) -> dict[str, Any]:
    """Use enabled shared catalog labels while preserving parser behavior on DB errors."""
    enabled_skills = profile_taxonomy.list_enabled_labels(DB_PATH, "skill")
    enabled_roles = profile_taxonomy.list_enabled_labels(DB_PATH, "role")
    result = resume_parser.parse_resume(
        filename, content, extra_skills=enabled_skills, extra_roles=enabled_roles
    )
    role_labels = {label.casefold() for label in enabled_roles}
    suggestions = result.get("suggestions", {})
    suggestions["target_roles"] = [
        label for label in suggestions.get("target_roles", [])
        if isinstance(label, str) and label.casefold() in role_labels
    ][:10]
    # Skills explicitly listed in a resume may be absent from the admin catalog.
    # Keep those reviewable suggestions; the save flow accepts bounded free-form skills.
    suggestions["skills"] = [
        label for label in suggestions.get("skills", []) if isinstance(label, str)
    ][:100]
    return result


@app.post("/api/preferences/resume")
async def parse_user_resume(
    file: UploadFile = File(...),
    user: dict[str, Any] = Depends(require_authenticated),
):
    """Parse an optional resume into suggestions; never persist the uploaded file or preferences."""
    if user["role"] == "admin":
        raise HTTPException(status_code=403, detail="Resume-assisted preferences are for member accounts.")
    _enforce_member_action_limit(user, "profile_import", limit=20, detail="You've reached the hourly profile import limit. Please try again later.")
    filename = file.filename or "resume"
    suffix = Path(filename).suffix.lower()
    allowed_types = {
        ".pdf": {"application/pdf", "application/octet-stream"},
        ".docx": {
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/octet-stream",
        },
    }
    if suffix not in allowed_types or (file.content_type and file.content_type.lower() not in allowed_types[suffix]):
        await file.close()
        raise HTTPException(status_code=422, detail="File extension and content type must match a PDF or DOCX resume.")
    try:
        # Read at most one byte beyond the hard limit, rather than trusting Content-Length.
        content = await file.read(resume_parser.MAX_RESUME_BYTES + 1)
        result = await asyncio.to_thread(_parse_resume_with_taxonomy, filename, content)
    except resume_parser.ResumeParseError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        await file.close()
    # Deliberately return only bounded suggestions. No file, path, raw text, or DB write.
    return result


@app.post("/api/preferences/linkedin")
async def parse_preferences_linkedin(
    file: UploadFile = File(...),
    user: dict[str, Any] = Depends(require_authenticated),
):
    """Return matching suggestions for review without storing the export."""
    from v2 import linkedin_profile_parser

    if user["role"] != "user":
        await file.close()
        raise HTTPException(status_code=403, detail="LinkedIn import is for member accounts.")
    filename = file.filename or ""
    if Path(filename).suffix.lower() != ".zip":
        await file.close()
        raise HTTPException(status_code=422, detail="Upload a LinkedIn export ZIP.")
    try:
        content = await file.read(linkedin_profile_parser.MAX_UPLOAD_BYTES + 1)
        enabled_skills = profile_taxonomy.list_enabled_labels(DB_PATH, "skill")
        enabled_roles = profile_taxonomy.list_enabled_labels(DB_PATH, "role")
        result = await asyncio.to_thread(
            linkedin_profile_parser.parse_linkedin_export, filename, content,
            extra_skills=enabled_skills, extra_roles=enabled_roles,
        )
    except linkedin_profile_parser.LinkedInProfileParseError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        await file.close()
    # The Preferences flow only applies matching fields, not identity or profile data.
    suggestions = result.get("suggestions", {})
    allowed_roles = {label.casefold() for label in enabled_roles}
    return {"suggestions": {
        "target_roles": [item for item in suggestions.get("target_roles", []) if item.casefold() in allowed_roles],
        # Skills.csv entries are explicitly user-provided, even when the shared
        # catalog has not yet been expanded to include them.
        "skills": [item for item in suggestions.get("skills", []) if isinstance(item, str)][:100],
    }}


@app.get("/api/onboarding")
def read_onboarding_state(user: dict[str, Any] = Depends(require_authenticated)):
    if user["role"] == "admin":
        return {"required": False, "complete": True, "profile": {}}
    state = candidate_profile.onboarding_state(DB_PATH, int(user["id"]))
    return state


@app.get("/api/onboarding/phone-countries")
def read_onboarding_phone_countries(user: dict[str, Any] = Depends(require_authenticated)):
    """Return country calling-code metadata for the authenticated signup flow."""
    del user
    return phone_numbers.phone_country_options()


@app.post("/api/onboarding/validate-phone")
def validate_onboarding_phone(
    payload: dict[str, Any],
    user: dict[str, Any] = Depends(require_authenticated),
):
    """Validate a draft phone without storing or echoing the supplied number."""
    del user
    if set(payload) != {"region", "number"}:
        raise HTTPException(status_code=422, detail="Provide a country region and phone number.")
    region, number = payload.get("region"), payload.get("number")
    if not isinstance(region, str) or not isinstance(number, str):
        raise HTTPException(status_code=422, detail="Provide a country region and phone number.")
    return phone_numbers.validate_phone_number(region, number)


@app.post("/api/onboarding/skip")
def skip_user_onboarding(user: dict[str, Any] = Depends(require_authenticated)):
    if user["role"] != "user":
        raise HTTPException(status_code=403, detail="Only member accounts can skip profile setup.")
    candidate_profile.skip_onboarding(DB_PATH, int(user["id"]))
    _capture_posthog_event("user_onboarding_skipped")
    return candidate_profile.onboarding_state(DB_PATH, int(user["id"]))


@app.post("/api/onboarding/resume")
async def parse_onboarding_resume(
    file: UploadFile = File(...),
    user: dict[str, Any] = Depends(require_authenticated),
):
    if user["role"] != "user" or not candidate_profile.onboarding_state(DB_PATH, user["id"])["required"]:
        raise HTTPException(status_code=409, detail="This account is not awaiting profile setup.")
    _enforce_member_action_limit(
        user, "profile_import", limit=20,
        detail="You've reached the hourly profile import limit. Please try again later.",
    )
    filename = file.filename or "resume"
    suffix = Path(filename).suffix.lower()
    allowed_types = {
        ".pdf": {"application/pdf", "application/octet-stream"},
        ".docx": {
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/octet-stream",
        },
    }
    if suffix not in allowed_types or (file.content_type and file.content_type.lower() not in allowed_types[suffix]):
        await file.close()
        raise HTTPException(status_code=422, detail="Upload a PDF or DOCX resume.")
    try:
        content = await file.read(resume_parser.MAX_RESUME_BYTES + 1)
        result = await asyncio.to_thread(_parse_resume_with_taxonomy, filename, content)
    except resume_parser.ResumeParseError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        await file.close()
    candidate_profile.mark_resume_processed(DB_PATH, int(user["id"]))
    return result


@app.get("/api/profile-taxonomy/options")
def read_profile_taxonomy_options(
    kind: str,
    q: str = "",
    parent_id: str | None = None,
    limit: int = 30,
    user: dict[str, Any] = Depends(require_authenticated),
):
    del user
    try:
        return {"items": profile_taxonomy.list_options(DB_PATH, kind, q, parent_id, limit)}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/profile-taxonomy/requests")
def submit_profile_taxonomy_request(
    payload: dict[str, Any],
    user: dict[str, Any] = Depends(require_authenticated),
):
    if user.get("role") != "user":
        raise HTTPException(status_code=403, detail="Only member accounts can submit catalog suggestions.")
    _enforce_member_action_limit(
        user, "taxonomy_suggestion", limit=30,
        detail="You've reached the hourly suggestion limit. Please try again later.",
    )
    kind, label = payload.get("kind"), payload.get("label")
    if not isinstance(kind, str) or not isinstance(label, str):
        raise HTTPException(status_code=422, detail="Provide a catalog kind and suggested value.")
    try:
        return {"request": profile_taxonomy.submit_request(DB_PATH, int(user["id"]), kind, label)}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/profile-taxonomy/suggested-roles")
def suggest_profile_roles_from_skills(
    payload: dict[str, Any],
    user: dict[str, Any] = Depends(require_authenticated),
):
    skills = payload.get("skills")
    if not isinstance(skills, list) or len(skills) > 100 or any(not isinstance(skill, str) for skill in skills):
        raise HTTPException(status_code=422, detail="Provide up to 100 selected skills.")
    return {
        "suggestions": profile_taxonomy.suggest_role_categories_from_skills(DB_PATH, skills),
    }


@app.get("/api/profile-taxonomy/role-title-phrases")
def read_member_role_title_phrases(
    category: str,
    user: dict[str, Any] = Depends(require_authenticated),
):
    if user.get("role") != "user":
        raise HTTPException(status_code=403, detail="This title guide is for member accounts.")
    data = profile_taxonomy.list_role_title_phrases(DB_PATH, category, int(user["id"]))
    if not data:
        raise HTTPException(status_code=404, detail="Job category not found.")
    data["automatic_examples"] = _recent_role_title_examples(data["category"]["label"])
    return data


def _recent_role_title_examples(category: str, limit: int = 12) -> list[str]:
    """Show recent public job titles that the same classifier assigns here."""
    try:
        categories = _supported_feed_role_categories()
        role_signal_context = profile_taxonomy.list_enabled_role_category_signal_context(DB_PATH)
        role_category_patterns = _feed_role_category_context(
            categories, None, role_signal_context["signals"], role_signal_context["overrides"],
        )
        with connect_sqlite(DB_PATH) as conn:
            rows = conn.execute("""
                SELECT title,description,source_details_json
                FROM jobs
                WHERE source_owner_user_id IS NULL AND trim(title)!=''
                ORDER BY last_seen_at DESC
                LIMIT 1200
            """).fetchall()
    except sqlite3.Error:
        return []

    examples: list[str] = []
    seen: set[str] = set()
    for title, description, source_details in rows:
        labels = _feed_role_categories_for_context(
            str(title or ""), str(description or ""), source_details, role_category_patterns,
        )
        key = str(title or "").strip().casefold()
        if key and key not in seen and any(_role_category_matches(label, [category]) for label in labels):
            seen.add(key)
            examples.append(str(title).strip())
            if len(examples) >= max(1, min(limit, 20)):
                break
    return examples


@app.post("/api/profile-taxonomy/role-title-suggestions")
def submit_member_role_title_suggestion(
    payload: dict[str, Any],
    background_tasks: BackgroundTasks,
    user: dict[str, Any] = Depends(require_authenticated),
):
    if user.get("role") != "user":
        raise HTTPException(status_code=403, detail="Only members can suggest personal title phrases.")
    _enforce_member_action_limit(user, "taxonomy_suggestion", limit=30, detail="You've reached the hourly suggestion limit. Please try again later.")
    if set(payload) != {"category", "title"} or not all(isinstance(payload[key], str) for key in payload):
        raise HTTPException(status_code=422, detail="Provide a selected category and job title phrase.")
    category = payload["category"]
    data = profile_taxonomy.list_role_title_phrases(DB_PATH, category, int(user["id"]))
    if not data:
        raise HTTPException(status_code=422, detail="Choose an enabled job category.")
    try:
        suggestion = profile_taxonomy.submit_role_title_suggestion(
            DB_PATH, int(user["id"]), data["category"]["id"], payload["title"]
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not suggestion.get("already_global"):
        preferences = user_preferences.get_user_preferences(DB_PATH, int(user["id"]))
        background_tasks.add_task(refresh_user_job_evaluations, int(user["id"]), preferences)
    return {"suggestion": suggestion, "active_for_you": True}




@app.get("/api/admin/profile-taxonomy/requests", dependencies=[Depends(require_admin)])
def read_profile_taxonomy_requests(status: str = "pending", limit: int = 100):
    try:
        return {"requests": profile_taxonomy.list_requests(DB_PATH, status, limit)}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/admin/profile-taxonomy/requests/{request_id}/review", dependencies=[Depends(require_admin)])
def review_profile_taxonomy_request(
    request_id: str,
    payload: dict[str, Any],
    user: dict[str, Any] = Depends(require_admin),
):
    if set(payload) - {"action", "parent_id"} or payload.get("action") not in {"approve", "reject"}:
        raise HTTPException(status_code=422, detail="Choose approve or reject, and optionally a location parent.")
    parent_id = payload.get("parent_id")
    if parent_id is not None and not isinstance(parent_id, str):
        raise HTTPException(status_code=422, detail="parent_id must be a catalog item ID.")
    try:
        result = profile_taxonomy.review_request(
            DB_PATH, request_id, int(user["id"]),
            approve=payload["action"] == "approve", parent_id=parent_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not result:
        raise HTTPException(status_code=404, detail="Catalog suggestion not found.")
    return {"request": result}


@app.get("/api/admin/profile-taxonomy/items", dependencies=[Depends(require_admin)])
def read_admin_profile_taxonomy_items(
    kind: str,
    q: str = "",
    parent_id: str | None = None,
    limit: int = 50,
):
    try:
        return {"items": profile_taxonomy.list_admin_items(DB_PATH, kind, q, parent_id, limit)}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/admin/profile-taxonomy/items", dependencies=[Depends(require_admin)])
def create_admin_profile_taxonomy_item(payload: dict[str, Any]):
    if not isinstance(payload.get("kind"), str) or not isinstance(payload.get("label"), str):
        raise HTTPException(status_code=422, detail="Provide a catalog kind and text label.")
    if payload.get("parent_id") is not None and not isinstance(payload.get("parent_id"), str):
        raise HTTPException(status_code=422, detail="parent_id must be a catalog item ID.")
    try:
        return {"item": profile_taxonomy.add_item(
            DB_PATH, payload["kind"], payload["label"], payload.get("parent_id")
        )}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.patch("/api/admin/profile-taxonomy/items/{item_id}", dependencies=[Depends(require_admin)])
def update_admin_profile_taxonomy_item(item_id: str, payload: dict[str, Any]):
    if set(payload) - {"label", "enabled"} or not payload:
        raise HTTPException(status_code=422, detail="Provide a label and/or enabled state.")
    if "label" in payload and not isinstance(payload["label"], str):
        raise HTTPException(status_code=422, detail="label must be text.")
    if "enabled" in payload and not isinstance(payload["enabled"], bool):
        raise HTTPException(status_code=422, detail="enabled must be true or false.")
    try:
        item = profile_taxonomy.update_item(
            DB_PATH, item_id, label=payload.get("label"), enabled=payload.get("enabled")
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not item:
        raise HTTPException(status_code=404, detail="Taxonomy item not found.")
    return {"item": item}


@app.get("/api/admin/profile-taxonomy/role-title-mappings", dependencies=[Depends(require_admin)])
def read_admin_role_title_mappings():
    return profile_taxonomy.list_role_title_mappings(DB_PATH)


@app.post("/api/admin/profile-taxonomy/role-title-mappings", dependencies=[Depends(require_admin)])
def create_admin_role_title_mapping(payload: dict[str, Any], background_tasks: BackgroundTasks):
    if set(payload) != {"category_id", "title"} or not all(isinstance(payload[key], str) for key in payload):
        raise HTTPException(status_code=422, detail="Provide a category ID and job title phrase.")
    try:
        mapping = profile_taxonomy.add_role_title_mapping(DB_PATH, payload["category_id"], payload["title"])
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    background_tasks.add_task(refresh_configured_user_evaluations)
    return {"mapping": mapping}


@app.delete("/api/admin/profile-taxonomy/role-title-mappings/{mapping_id}", dependencies=[Depends(require_admin)])
def delete_admin_role_title_mapping(mapping_id: str, background_tasks: BackgroundTasks):
    if not profile_taxonomy.delete_role_title_mapping(DB_PATH, mapping_id):
        raise HTTPException(status_code=404, detail="Title mapping not found.")
    background_tasks.add_task(refresh_configured_user_evaluations)
    return {"deleted": True}


@app.get("/api/admin/profile-taxonomy/role-signals", dependencies=[Depends(require_admin)])
def read_admin_role_category_signals():
    data = profile_taxonomy.list_role_category_signals(DB_PATH)
    overridden = {
        item["label"].casefold() for item in data["categories"] if item["configured"]
    }
    data["legacy_category_children"] = {
        label: [
            category for category in _JOB_ROLE_CATEGORIES
            if category.casefold() in {child.casefold() for child in children}
        ]
        for label, children in _LEGACY_ROLE_CATEGORY_CHILDREN.items()
    }
    data["classifier_fallbacks"] = {
        "title_patterns": [
            {"category": category, "pattern": pattern, "active": category.casefold() not in overridden}
            for category, pattern in _ROLE_TITLE_RULES
        ],
        "description_evidence": [
            {"category": category, "weight": weight, "pattern": pattern,
             "active": category.casefold() not in overridden}
            for category, evidence in _ROLE_DESCRIPTION_EVIDENCE.items()
            for weight, pattern in evidence
        ],
        "category_name_matching": [
            {"category": category, "active": category.casefold() not in overridden}
            for category in _JOB_ROLE_CATEGORIES
            if category.casefold() != "other" and category.casefold() not in _LEGACY_JOB_ROLE_CATEGORIES
        ],
        "generic_engineering_fallback": {
            "pattern": r"\b(engineer|engineering)\b",
            "active": "engineering (unspecified)" not in overridden,
        },
    }
    return data


@app.post("/api/admin/profile-taxonomy/role-signals", dependencies=[Depends(require_admin)])
def create_admin_role_category_signal(
    payload: dict[str, Any],
    background_tasks: BackgroundTasks,
):
    if set(payload) != {"category_id", "kind", "value"} or any(
        not isinstance(payload[key], str) for key in payload
    ):
        raise HTTPException(status_code=422, detail="Provide a category, criterion type, and value.")
    try:
        signal = profile_taxonomy.add_role_category_signal(
            DB_PATH, payload["category_id"], payload["kind"], payload["value"],
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    background_tasks.add_task(refresh_configured_user_evaluations)
    return {"signal": signal}


@app.delete("/api/admin/profile-taxonomy/role-signals/{signal_id}", dependencies=[Depends(require_admin)])
def delete_admin_role_category_signal(signal_id: str, background_tasks: BackgroundTasks):
    if not profile_taxonomy.delete_role_category_signal(DB_PATH, signal_id):
        raise HTTPException(status_code=404, detail="Role criterion not found.")
    background_tasks.add_task(refresh_configured_user_evaluations)
    return {"deleted": True}


@app.delete("/api/admin/profile-taxonomy/role-signals/category/{category_id}", dependencies=[Depends(require_admin)])
def restore_admin_role_category_defaults(category_id: str, background_tasks: BackgroundTasks):
    if not profile_taxonomy.restore_role_category_defaults(DB_PATH, category_id):
        raise HTTPException(status_code=404, detail="Job category not found.")
    background_tasks.add_task(refresh_configured_user_evaluations)
    return {"restored": True}


@app.get("/api/admin/profile-taxonomy/role-title-suggestions", dependencies=[Depends(require_admin)])
def read_admin_role_title_suggestions(limit: int = 100):
    return {"suggestions": profile_taxonomy.list_role_title_suggestions(DB_PATH, limit)}


@app.post("/api/admin/profile-taxonomy/role-title-suggestions/{suggestion_id}/review", dependencies=[Depends(require_admin)])
def review_admin_role_title_suggestion(
    suggestion_id: str,
    payload: dict[str, Any],
    background_tasks: BackgroundTasks,
    user: dict[str, Any] = Depends(require_admin),
):
    if set(payload) != {"action"} or payload.get("action") not in {"approve", "reject"}:
        raise HTTPException(status_code=422, detail="Choose approve or reject.")
    try:
        result = profile_taxonomy.review_role_title_suggestion(
            DB_PATH, suggestion_id, int(user["id"]), approve=payload["action"] == "approve"
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not result:
        raise HTTPException(status_code=404, detail="Title suggestion not found.")
    if payload["action"] == "approve":
        background_tasks.add_task(refresh_configured_user_evaluations)
    return {"suggestion": result}




@app.post("/api/onboarding/linkedin")
async def parse_onboarding_linkedin(
    file: UploadFile = File(...),
    user: dict[str, Any] = Depends(require_authenticated),
):
    if user["role"] != "user" or not candidate_profile.onboarding_state(DB_PATH, user["id"])["required"]:
        raise HTTPException(status_code=409, detail="This account is not awaiting profile setup.")
    from v2 import linkedin_profile_parser
    filename = file.filename or "profile.csv"
    suffix = Path(filename).suffix.lower()
    if suffix != ".zip":
        await file.close()
        raise HTTPException(status_code=422, detail="Upload the full LinkedIn export ZIP.")
    try:
        content = await file.read(linkedin_profile_parser.MAX_UPLOAD_BYTES + 1)
        enabled_skills = profile_taxonomy.list_enabled_labels(DB_PATH, "skill")
        enabled_roles = profile_taxonomy.list_enabled_labels(DB_PATH, "role")
        result = await asyncio.to_thread(
            linkedin_profile_parser.parse_linkedin_export,
            filename,
            content,
            extra_skills=enabled_skills,
            extra_roles=enabled_roles,
        )
    except linkedin_profile_parser.LinkedInProfileParseError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        await file.close()
    return result


@app.get("/api/career-profile/evidence")
def read_career_profile_evidence(user: dict[str, Any] = Depends(require_authenticated)):
    try:
        return {"items": career_evidence.list_for_user(DB_PATH, int(user["id"]))}
    except career_evidence.CareerEvidenceKeyError:
        raise HTTPException(status_code=503, detail="Private career evidence storage is not configured.") from None


@app.delete("/api/career-profile/evidence")
def delete_career_profile_evidence(user: dict[str, Any] = Depends(require_authenticated)):
    deleted = career_evidence.clear_for_user(DB_PATH, int(user["id"]))
    return {"deleted": deleted}


@app.post("/api/career-profile/import/{source}")
async def parse_career_profile_source(
    source: str,
    file: UploadFile = File(...),
    user: dict[str, Any] = Depends(require_authenticated),
):
    from v2 import linkedin_profile_parser

    if source not in career_evidence.SOURCES:
        await file.close()
        raise HTTPException(status_code=404, detail="Choose a resume or LinkedIn export.")
    _enforce_member_action_limit(
        user, "profile_import", limit=20,
        detail="You've reached the hourly profile import limit. Please try again later.",
    )
    filename = file.filename or ("resume.pdf" if source == "resume" else "profile.zip")
    try:
        if source == "resume":
            suffix = Path(filename).suffix.lower()
            if suffix not in resume_parser.SUPPORTED_EXTENSIONS:
                raise HTTPException(status_code=422, detail="Upload a PDF or DOCX resume.")
            content = await file.read(resume_parser.MAX_RESUME_BYTES + 1)
            result = await asyncio.to_thread(_parse_resume_with_taxonomy, filename, content)
        else:
            if Path(filename).suffix.lower() != ".zip":
                raise HTTPException(status_code=422, detail="Upload the full LinkedIn export ZIP.")
            content = await file.read(linkedin_profile_parser.MAX_UPLOAD_BYTES + 1)
            result = await asyncio.to_thread(
                linkedin_profile_parser.parse_linkedin_export,
                filename,
                content,
                extra_skills=profile_taxonomy.list_enabled_labels(DB_PATH, "skill"),
                extra_roles=profile_taxonomy.list_enabled_labels(DB_PATH, "role"),
            )
    except resume_parser.ResumeParseError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except linkedin_profile_parser.LinkedInProfileParseError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        await file.close()
    return {"career_evidence": result.get("career_evidence", [])}


@app.put("/api/career-profile/evidence/{source}")
def save_career_profile_evidence(
    source: str,
    payload: dict[str, Any],
    user: dict[str, Any] = Depends(require_authenticated),
):
    if source not in career_evidence.SOURCES:
        raise HTTPException(status_code=404, detail="Choose a resume or LinkedIn source.")
    if set(payload) != {"confirmed", "items"} or payload.get("confirmed") is not True:
        raise HTTPException(status_code=422, detail="Review and confirm the career evidence before saving it.")
    try:
        saved = career_evidence.replace_source(DB_PATH, int(user["id"]), source, payload.get("items"))
        items = career_evidence.list_for_user(DB_PATH, int(user["id"]))
    except career_evidence.CareerEvidenceKeyError:
        raise HTTPException(status_code=503, detail="Private career evidence storage is not configured.") from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"saved": saved, "items": items}


@app.post("/api/onboarding/complete")
def complete_user_onboarding(
    payload: dict[str, Any],
    background_tasks: BackgroundTasks,
    user: dict[str, Any] = Depends(require_authenticated),
):
    if user["role"] != "user" or not candidate_profile.onboarding_state(DB_PATH, user["id"])["required"]:
        raise HTTPException(status_code=409, detail="This account is not awaiting profile setup.")
    allowed = {
        "name", "phone", "phone_region", "target_roles", "skills", "locations", "candidate_experience_years",
        "work_modes", "work_mode_locations", "remote_only", "certifications", "education", "positions", "projects",
        "linkedin_profile_imported", "resume_reviewed", "remote_worldwide",
        "hybrid_includes_onsite_locations", "hybrid_excluded_onsite_locations",
        "career_evidence_consent", "career_evidence",
    }
    if set(payload) - allowed:
        raise HTTPException(status_code=422, detail="The profile contains unsupported fields.")
    if payload.get("resume_reviewed") is not True:
        raise HTTPException(status_code=422, detail="Review and confirm your resume details before continuing.")
    evidence_consent = payload.get("career_evidence_consent", False)
    if not isinstance(evidence_consent, bool):
        raise HTTPException(status_code=422, detail="career_evidence_consent must be true or false.")
    try:
        evidence_items = career_evidence.normalize_sources(
            payload.get("career_evidence", {}) if evidence_consent else {}
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if evidence_items:
        try:
            career_evidence.ensure_encryption_configured()
        except career_evidence.CareerEvidenceKeyError:
            raise HTTPException(status_code=503, detail="Private career evidence storage is not configured.") from None
    if not candidate_profile.resume_is_recently_processed(DB_PATH, user["id"]):
        raise HTTPException(status_code=422, detail="Upload and parse your resume before continuing.")
    name = payload.get("name")
    phone = payload.get("phone") or ""
    phone_region = payload.get("phone_region", "")
    roles = payload.get("target_roles")
    skills = payload.get("skills", [])
    locations = payload.get("locations", [])
    mode_locations = payload.get("work_mode_locations")
    modes = payload.get("work_modes")
    remote_worldwide = payload.get("remote_worldwide")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
        raise HTTPException(status_code=422, detail="Enter your name.")
    if not isinstance(phone, str) or len(phone) > 40:
        raise HTTPException(status_code=422, detail="Phone must be at most 40 characters.")
    if not isinstance(phone_region, str):
        raise HTTPException(status_code=422, detail="Choose a valid country code.")
    if phone.strip():
        phone_result = phone_numbers.validate_phone_number(phone_region, phone)
        if not phone_result["valid"]:
            raise HTTPException(status_code=422, detail=phone_result["message"])
        phone = str(phone_result["e164"] or "")
    if not isinstance(roles, list) or not roles:
        raise HTTPException(status_code=422, detail="Add at least one target role.")
    if not isinstance(modes, list) or not modes or set(modes) - {"Remote", "Hybrid", "On-site"}:
        raise HTTPException(status_code=422, detail="Choose one or more valid work modes.")
    if not isinstance(remote_worldwide, bool):
        raise HTTPException(status_code=422, detail="remote_worldwide must be true or false.")
    if remote_worldwide and "Remote" not in modes:
        raise HTTPException(status_code=422, detail="Worldwide Remote requires Remote as a selected work mode.")
    remote_only = modes == ["Remote"]
    if not isinstance(locations, list):
        raise HTTPException(status_code=422, detail="locations must be a list of selected locations.")
    has_explicit_mode_locations = mode_locations is not None
    if mode_locations is not None:
        if not isinstance(mode_locations, dict):
            raise HTTPException(status_code=422, detail="Choose a location scope for each selected work mode.")
        canonical_mode_locations: dict[str, list[str]] = {"Remote": [], "Hybrid": [], "On-site": []}
        for raw_mode, values in mode_locations.items():
            canonical_mode = {
                "remote": "Remote", "hybrid": "Hybrid", "onsite": "On-site", "on-site": "On-site",
            }.get(str(raw_mode).strip().casefold())
            if canonical_mode is None or not isinstance(values, list) or len(values) > 100:
                raise HTTPException(status_code=422, detail="Work-mode locations contain an invalid mode or list.")
            if any(not isinstance(value, str) or not value.strip() or len(value.strip()) > 120 for value in values):
                raise HTTPException(status_code=422, detail=f"Choose valid locations for {canonical_mode} jobs.")
            cleaned = list(dict.fromkeys(value.strip() for value in values))
            if any(value.casefold() == "anywhere in the world" for value in cleaned):
                if len(cleaned) != 1:
                    raise HTTPException(status_code=422, detail=f"Choose either Anywhere in the World or specific {canonical_mode} locations.")
                cleaned = ["Anywhere in the World"]
            canonical_mode_locations[canonical_mode] = cleaned
        for mode in modes:
            if not canonical_mode_locations[mode]:
                raise HTTPException(status_code=422, detail=f"Choose locations or Anywhere in the World for {mode} jobs.")
        mode_locations = canonical_mode_locations
        remote_worldwide = "Remote" in modes and mode_locations["Remote"] == ["Anywhere in the World"]
        locations = list(dict.fromkeys(
            location
            for mode in modes
            for location in mode_locations[mode]
            if location.casefold() != "anywhere in the world"
        ))
    if not has_explicit_mode_locations and any(mode != "Remote" for mode in modes) and not locations:
        raise HTTPException(status_code=422, detail="Choose a location or Anywhere in the World for Hybrid or On-site work.")
    hybrid_includes_onsite = payload.get("hybrid_includes_onsite_locations", False)
    hybrid_excluded_onsite = payload.get("hybrid_excluded_onsite_locations", [])
    if not isinstance(hybrid_includes_onsite, bool):
        raise HTTPException(status_code=422, detail="hybrid_includes_onsite_locations must be true or false.")
    if not isinstance(hybrid_excluded_onsite, list) or len(hybrid_excluded_onsite) > 100 or any(
        not isinstance(value, str) or not value.strip() or len(value.strip()) > 120 for value in hybrid_excluded_onsite
    ):
        raise HTTPException(status_code=422, detail="Choose valid locations excluded from Hybrid.")
    if hybrid_includes_onsite:
        if not {"On-site", "Hybrid"}.issubset(modes):
            raise HTTPException(status_code=422, detail="Including On-site locations in Hybrid requires both work modes.")
        effective_mode_locations = mode_locations or {mode: locations for mode in modes}
        onsite_values = {value.casefold() for value in effective_mode_locations.get("On-site", [])}
        hybrid_values = {value.casefold() for value in effective_mode_locations.get("Hybrid", [])}
        if not onsite_values.intersection(hybrid_values) and not (
            onsite_values and "anywhere in the world" in hybrid_values
        ):
            raise HTTPException(status_code=422, detail="Keep at least one On-site location selected in Hybrid or turn off location sharing.")
        excluded_values = {value.strip().casefold() for value in hybrid_excluded_onsite}
        if not excluded_values.issubset(onsite_values) or excluded_values.intersection(hybrid_values):
            raise HTTPException(status_code=422, detail="Hybrid exclusions must be On-site locations removed from Hybrid.")
    else:
        hybrid_excluded_onsite = []
    if not isinstance(payload.get("remote_only"), bool) or payload["remote_only"] != remote_only:
        raise HTTPException(status_code=422, detail="Remote-only must match the selected work modes.")
    experience = payload.get("candidate_experience_years")
    if isinstance(experience, str) and not experience.strip():
        raise HTTPException(status_code=422, detail="Enter your total experience in years, or enter 0 if you have none.")
    if experience is None:
        raise HTTPException(status_code=422, detail="Enter your total experience in years, or enter 0 if you have none.")
    if experience is not None:
        if isinstance(experience, bool):
            raise HTTPException(status_code=422, detail="Enter your experience in years.")
        try:
            experience = float(experience)
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="Enter your experience in years.") from None
        if not 0 <= experience <= 70:
            raise HTTPException(status_code=422, detail="Experience must be between 0 and 70 years.")
    for field, value in (("target_roles", roles), ("skills", skills), ("locations", locations)):
        if not isinstance(value, list) or len(value) > 100 or any(not isinstance(item, str) or not item.strip() or len(item.strip()) > 120 for item in value):
            raise HTTPException(status_code=422, detail=f"{field} must be a list of at most 100 short text values.")
    profile_fields = ("certifications",)
    profile_data: dict[str, Any] = {"linkedin_profile_imported": bool(payload.get("linkedin_profile_imported", False))}
    for field in profile_fields:
        value = payload.get(field, [])
        if not isinstance(value, list) or len(value) > 100:
            raise HTTPException(status_code=422, detail=f"{field} must be a list of at most 100 items.")
        profile_data[field] = value
    try:
        encoded_profile = json.dumps(profile_data, ensure_ascii=False)
        if len(encoded_profile.encode("utf-8")) > 64_000:
            raise ValueError("Profile details exceed the supported size.")
        saved_preferences = user_preferences.save_user_preferences(
            DB_PATH, int(user["id"]), {
                "target_roles": roles,
                "skills": skills,
                "locations": locations,
                **({"work_mode_locations": mode_locations} if mode_locations is not None else {}),
                "candidate_experience_years": experience,
                "remote_only": remote_only,
                "remote_worldwide": remote_worldwide,
                "work_modes": modes,
                "hybrid_includes_onsite_locations": hybrid_includes_onsite,
                "hybrid_excluded_onsite_locations": hybrid_excluded_onsite,
            },
        )
        candidate_profile.complete_onboarding(
            DB_PATH, int(user["id"]), display_name=name.strip(), phone=phone.strip(), profile=profile_data,
            career_evidence_items=evidence_items,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    schedule_user_job_evaluation_initialization(
        background_tasks, int(user["id"]), saved_preferences
    )
    _capture_posthog_event(
        "user_onboarding_completed",
        properties={
            "work_mode_count": len(modes),
            "target_role_count": len(roles),
            "skills_count": len(skills),
            "linkedin_profile_imported": bool(payload.get("linkedin_profile_imported", False)),
        },
    )
    return {"complete": True, "preferences": saved_preferences}


@app.get("/api/notifications/settings")
def read_user_notification_settings(user: dict[str, Any] = Depends(require_authenticated)):
    user_id = _require_telegram_account_access(user)
    settings = user_notifications.get_settings(DB_PATH, user_id)
    connection = telegram_linking.get_connection(DB_PATH, user_id)
    return {"settings": settings, "telegram_connected": bool(connection)}


@app.put("/api/notifications/settings")
def update_user_notification_settings(payload: dict[str, Any], user: dict[str, Any] = Depends(require_authenticated)):
    user_id = _require_telegram_account_access(user)
    if set(payload) != {"enabled"} or not isinstance(payload.get("enabled"), bool):
        raise HTTPException(status_code=422, detail="Provide only an enabled boolean.")
    if payload["enabled"] and not telegram_linking.get_connection(DB_PATH, user_id):
        raise HTTPException(status_code=409, detail="Connect a private Telegram chat before enabling notifications.")
    try:
        settings = user_notifications.set_enabled(DB_PATH, user_id, payload["enabled"])
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _capture_posthog_event(
        "notification_settings_updated", properties={"enabled": payload["enabled"]}
    )
    return {"settings": settings}


@app.get("/api/telegram/status")
def telegram_connection_status(user: dict[str, Any] = Depends(require_authenticated)):
    user_id = _require_telegram_account_access(user)
    username = os.getenv("JOB_BEEPER_TELEGRAM_BOT_USERNAME", "").strip().lstrip("@")
    configured = bool(
        username
        and re.fullmatch(r"[A-Za-z0-9_]{5,32}", username)
        and os.getenv("JOB_RADAR_TELEGRAM_BOT_TOKEN")
        and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", os.getenv("JOB_BEEPER_TELEGRAM_WEBHOOK_SECRET", ""))
    )
    connection = telegram_linking.get_connection(DB_PATH, user_id)
    return {"configured": configured, "bot_username": username if configured else None,
            "connection": connection or {"connected": False}}


@app.post("/api/telegram/link")
def create_telegram_link(user: dict[str, Any] = Depends(require_authenticated)):
    user_id = _require_telegram_account_access(user)
    username = os.getenv("JOB_BEEPER_TELEGRAM_BOT_USERNAME", "").strip().lstrip("@")
    configured = bool(
        username
        and re.fullmatch(r"[A-Za-z0-9_]{5,32}", username)
        and os.getenv("JOB_RADAR_TELEGRAM_BOT_TOKEN")
        and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", os.getenv("JOB_BEEPER_TELEGRAM_WEBHOOK_SECRET", ""))
    )
    if not configured:
        raise HTTPException(status_code=503, detail="Telegram linking is not configured yet.")
    token, expires_at = telegram_linking.create_link_token(DB_PATH, user_id)
    _capture_posthog_event("telegram_link_requested")
    return {"url": f"https://t.me/{username}?start={token}", "expires_in_seconds": telegram_linking.TOKEN_TTL_SECONDS,
            "expires_at": expires_at}


@app.delete("/api/telegram/link")
def disconnect_telegram_account(user: dict[str, Any] = Depends(require_authenticated)):
    user_id = _require_telegram_account_access(user)
    disconnected = telegram_linking.disconnect(DB_PATH, user_id)
    return {"connected": False, "disconnected": disconnected}


@app.post("/api/telegram/webhook")
async def telegram_link_webhook(request: Request, background_tasks: BackgroundTasks):
    expected_secret = os.getenv("JOB_BEEPER_TELEGRAM_WEBHOOK_SECRET", "")
    supplied_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not expected_secret or not supplied_secret or not secrets.compare_digest(expected_secret, supplied_secret):
        raise HTTPException(status_code=403, detail="Webhook authentication failed.")
    if not os.getenv("JOB_RADAR_TELEGRAM_BOT_TOKEN"):
        raise HTTPException(status_code=503, detail="Telegram bot is not configured.")
    if request.headers.get("content-length", "").isdigit() and int(request.headers["content-length"]) > 65536:
        raise HTTPException(status_code=413, detail="Telegram update is too large.")
    try:
        raw_update = await request.body()
        if len(raw_update) > 65536:
            raise HTTPException(status_code=413, detail="Telegram update is too large.")
        update = json.loads(raw_update)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid Telegram update.") from None
    if not isinstance(update, dict):
        raise HTTPException(status_code=400, detail="Invalid Telegram update.")
    message = update.get("message")
    if not isinstance(message, dict):
        return {"ok": True}
    chat = message.get("chat")
    text = message.get("text")
    if not isinstance(chat, dict) or not isinstance(text, str):
        return {"ok": True}
    chat_id = str(chat.get("id", ""))
    chat_type = str(chat.get("type", ""))
    match = re.fullmatch(r"/start(?:@\w+)?\s+([A-Za-z0-9_-]{20,128})", text.strip())
    if match is None:
        return {"ok": True}
    try:
        linked_user_id = telegram_linking.consume_link_token(
            DB_PATH, match.group(1), chat_id, chat_type
        )
    except ValueError:
        log.warning("Telegram link attempt rejected: chat is already linked to another account")
        return {"ok": True}
    if linked_user_id is not None:
        background_tasks.add_task(
            _send_telegram_link_confirmation,
            os.getenv("JOB_RADAR_TELEGRAM_BOT_TOKEN", ""), chat_id,
        )
    return {"ok": True}


THEIRSTACK_WEBHOOK_MAX_BYTES = 1_048_576


def _theirstack_job_url(value: Any) -> str | None:
    """Accept a public HTTPS application URL without ever fetching it here."""
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 2048:
        return None
    candidate = value.strip()
    try:
        parsed = urlsplit(candidate)
        host = (parsed.hostname or "").lower().rstrip(".")
        if (
            parsed.scheme.lower() != "https"
            or not host
            or parsed.port not in (None, 443)
            or parsed.username is not None
            or parsed.password is not None
            or host == "localhost"
            or host.endswith((".localhost", ".local"))
        ):
            return None
        try:
            if not ipaddress.ip_address(host).is_global:
                return None
        except ValueError:
            pass
        return candidate
    except ValueError:
        return None


def _theirstack_text(value: Any, limit: int = 500) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _theirstack_job_location(job: dict[str, Any]) -> str:
    locations = job.get("locations")
    labels: list[str] = []
    if isinstance(locations, list):
        for location in locations[:20]:
            if isinstance(location, str):
                label = location.strip()
            elif isinstance(location, dict):
                label = _theirstack_text(location.get("display_name"), 300)
                if not label:
                    parts = [
                        _theirstack_text(location.get(key), 100)
                        for key in ("name", "state", "admin1_name", "country_name")
                    ]
                    label = ", ".join(dict.fromkeys(part for part in parts if part))
            else:
                continue
            if label and label not in labels:
                labels.append(label)
    if labels:
        return "; ".join(labels)[:1500]
    fallback = (
        _theirstack_text(job.get("long_location"), 1500)
        or _theirstack_text(job.get("location"), 1500)
    )
    return fallback or ("Remote" if job.get("remote") is True else "")


def _normalize_theirstack_webhook_job(event: dict[str, Any]) -> dict[str, Any]:
    payload = event.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("TheirStack job event payload is missing.")
    raw_job_id = payload.get("id")
    if isinstance(raw_job_id, bool) or raw_job_id in (None, ""):
        raise ValueError("TheirStack job ID is missing.")
    source_job_id = str(raw_job_id).strip()
    if not source_job_id or len(source_job_id) > 120:
        raise ValueError("TheirStack job ID is invalid.")

    title = _theirstack_text(payload.get("job_title") or payload.get("normalized_title"), 300)
    company_object = payload.get("company_object")
    company_object = company_object if isinstance(company_object, dict) else {}
    company = ""
    for key in ("name", "name_clean", "display_name", "company_name"):
        company = _theirstack_text(company_object.get(key), 240)
        if company:
            break
    company = company or _theirstack_text(payload.get("company"), 240)
    if not title or not company:
        raise ValueError("TheirStack job title or company is missing.")

    posting_url = (
        _theirstack_job_url(payload.get("final_url"))
        or _theirstack_job_url(payload.get("url"))
    )
    if not posting_url:
        raise ValueError("TheirStack job has no valid public HTTPS posting URL.")

    description = _theirstack_text(payload.get("description"), 600_000)
    posted_raw = payload.get("date_posted") or payload.get("created_at")
    posted_at = parse_relative(posted_raw) if posted_raw not in (None, "") else None
    posted_precision = "date" if posted_at else "unknown"
    technologies = payload.get("technology_slugs")
    keywords = payload.get("keyword_slugs")
    statuses = payload.get("employment_statuses")
    details = {
        "provider": "theirstack",
        "provider_job_id": source_job_id,
        "provider_event_id": str(event.get("id")),
        "provider_discovered_at": _theirstack_text(payload.get("discovered_at"), 80) or None,
        "provider_source_url": _theirstack_job_url(payload.get("source_url")),
        "provider_final_url": _theirstack_job_url(payload.get("final_url")),
        "company_domain": _theirstack_text(payload.get("company_domain"), 253) or None,
        "seniority": _theirstack_text(payload.get("seniority"), 80) or None,
        "remote": payload.get("remote") if isinstance(payload.get("remote"), bool) else None,
        "hybrid": payload.get("hybrid") if isinstance(payload.get("hybrid"), bool) else None,
        "workplace_type": (
            "remote" if payload.get("remote") is True
            else "hybrid" if payload.get("hybrid") is True
            else None
        ),
        "telecommuting": payload.get("remote") is True,
        "easy_apply": payload.get("easy_apply") if isinstance(payload.get("easy_apply"), bool) else None,
        "employment_statuses": [
            _theirstack_text(value, 40)
            for value in statuses[:10]
            if isinstance(value, str) and value.strip()
        ] if isinstance(statuses, list) else [],
        "technology_slugs": [
            _theirstack_text(value, 80)
            for value in technologies[:100]
            if isinstance(value, str) and value.strip()
        ] if isinstance(technologies, list) else [],
        "keyword_slugs": [
            _theirstack_text(value, 80)
            for value in keywords[:100]
            if isinstance(value, str) and value.strip()
        ] if isinstance(keywords, list) else [],
        "salary_currency": _theirstack_text(payload.get("salary_currency"), 12) or None,
        "salary_period": _theirstack_text(payload.get("salary_period"), 20) or None,
        "min_salary": payload.get("min_salary") if isinstance(payload.get("min_salary"), (int, float)) else None,
        "max_salary": payload.get("max_salary") if isinstance(payload.get("max_salary"), (int, float)) else None,
    }
    return normalize_job(
        "theirstack",
        source_job_id,
        company,
        title,
        _theirstack_job_location(payload),
        posting_url,
        posted_at,
        posted_precision,
        description,
        description_format="markdown",
        source_details=details,
    )


def _process_theirstack_webhook_event(event: dict[str, Any]) -> dict[str, Any]:
    event_id = str(event["id"])
    job = _normalize_theirstack_webhook_job(event)
    provider_job_id = str(job["source_job_id"])
    with theirstack_webhook_lock:
        with db_lock, connect_sqlite(DB_PATH) as conn:
            prior = conn.execute(
                "SELECT 1 FROM theirstack_webhook_events WHERE event_id=?",
                (event_id,),
            ).fetchone()
        if prior:
            return {"ok": True, "duplicate": True, "new_jobs": 0}

        started_at = now()
        started_monotonic = time.monotonic()
        run_id = uuid.uuid4().hex
        source_state.setdefault("theirstack", {})["running"] = True
        try:
            config = get_config()
            new_jobs = upsert_jobs([job], config, source_run_started_at=started_at)
            refresh_job_evaluations(config)
            refresh_notification_decisions(config)
            try:
                from v2.telegram import credentials_available, deliver_queued_notifications

                if _legacy_notifications_enabled(config, credentials_available()):
                    deliver_queued_notifications(50)
            except Exception:
                log.exception("theirstack: immediate notification delivery failed")

            finished = now()
            duration = max(0.0, time.monotonic() - started_monotonic)
            record_run(
                "theirstack", started_at, finished, 1, new_jobs,
                run_id=run_id, outcome="success", duration_seconds=duration,
            )
            with db_lock, connect_sqlite(DB_PATH) as conn:
                conn.execute(
                    """INSERT INTO theirstack_webhook_events(
                           event_id, provider_job_id, received_at, processed_at
                       ) VALUES(?,?,?,?)""",
                    (event_id, provider_job_id, iso(started_at), iso(finished)),
                )
                conn.execute(
                    "DELETE FROM theirstack_webhook_events WHERE processed_at < ?",
                    (iso(now() - dt.timedelta(days=90)),),
                )
                conn.commit()
            source_state["theirstack"].update({
                "running": False,
                "run_id": run_id,
                "last_run": iso(finished),
                "last_success": iso(finished),
                "last_run_outcome": "success",
                "last_run_duration_seconds": round(duration, 3),
                "jobs_seen": 1,
                "new_jobs": new_jobs,
                "error": None,
            })
            log.info(
                "theirstack: webhook event processed job_id=%s new=%s run_id=%s",
                provider_job_id, new_jobs, run_id,
            )
            return {"ok": True, "duplicate": False, "jobs_seen": 1, "new_jobs": new_jobs}
        except Exception as exc:
            finished = now()
            try:
                record_run(
                    "theirstack", started_at, finished, 1, 0,
                    "Webhook ingestion failed", run_id=run_id, outcome="failed",
                    duration_seconds=max(0.0, time.monotonic() - started_monotonic),
                    error_type=type(exc).__name__,
                )
            except Exception:
                log.exception("theirstack: failed to record webhook ingestion error")
            source_state["theirstack"].update({
                "running": False,
                "run_id": run_id,
                "last_run": iso(finished),
                "last_run_outcome": "failed",
                "error": type(exc).__name__,
            })
            raise


@app.post("/api/webhooks/theirstack")
async def theirstack_job_webhook(request: Request):
    config = get_config()
    if not config.get("source_enabled", {}).get("theirstack", False):
        raise HTTPException(status_code=503, detail="TheirStack webhook ingestion is disabled.")
    secret = os.getenv("THEIRSTACK_WEBHOOK_SECRET", "")
    if len(secret) < 16:
        raise HTTPException(status_code=503, detail="TheirStack webhook signing is not configured.")
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(status_code=415, detail="Webhook must use application/json.")
    content_length = request.headers.get("content-length", "")
    if content_length.isdigit() and int(content_length) > THEIRSTACK_WEBHOOK_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Webhook payload is too large.")
    raw_chunks = bytearray()
    async for chunk in request.stream():
        if len(raw_chunks) + len(chunk) > THEIRSTACK_WEBHOOK_MAX_BYTES:
            raise HTTPException(status_code=413, detail="Webhook payload is too large.")
        raw_chunks.extend(chunk)
    raw_body = bytes(raw_chunks)
    supplied_signature = request.headers.get("X-TheirStack-Signature-256", "")
    expected_signature = "sha256=" + hmac.new(
        secret.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    if not supplied_signature or not hmac.compare_digest(expected_signature, supplied_signature):
        raise HTTPException(status_code=403, detail="Webhook signature verification failed.")
    try:
        event = json.loads(raw_body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=400, detail="Webhook payload is not valid JSON.") from None
    if not isinstance(event, dict):
        raise HTTPException(status_code=400, detail="Webhook event must be a JSON object.")
    if event.get("type") != "job.new":
        return {"ok": True, "ignored": True}
    event_id = event.get("id")
    if isinstance(event_id, bool) or not isinstance(event_id, int) or event_id < 1:
        raise HTTPException(status_code=422, detail="TheirStack event ID must be a positive integer.")
    try:
        return await asyncio.to_thread(_process_theirstack_webhook_event, event)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except Exception:
        log.exception("theirstack: signed webhook event failed processing event_id=%s", event_id)
        raise HTTPException(status_code=500, detail="Webhook event processing failed; retry delivery.") from None


def _send_telegram_link_confirmation(bot_token: str, chat_id: str) -> None:
    try:
        requests.post(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            json={"chat_id": chat_id, "text": "Your Telegram account is now connected to Job Beeper. You can return to the dashboard."},
            timeout=10,
        ).raise_for_status()
    except requests.RequestException:
        log.warning("Could not send Telegram account-link confirmation")


@app.put("/api/preferences")
def update_user_preferences(
    payload: dict[str, Any],
    background_tasks: BackgroundTasks,
    user: dict[str, Any] = Depends(require_authenticated),
):
    if user["role"] == "admin":
        raise HTTPException(
            status_code=403,
            detail="Administrator candidate preferences are managed through /api/config.",
        )
    try:
        saved = user_preferences.save_user_preferences(DB_PATH, user["id"], payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    background_tasks.add_task(refresh_user_job_evaluations, user["id"], saved)
    _capture_posthog_event("user_preferences_updated")
    return {"preferences": saved}


@app.get("/api/config", dependencies=[Depends(require_admin)])
def read_config():
    return {
        "config": get_config(),
        "runtime_path": str(RUNTIME_CONFIG_PATH),
        "config_update_protected": True,
    }


@app.put("/api/config", dependencies=[Depends(require_admin)])
def update_config(
    payload: dict[str, Any],
    background_tasks: BackgroundTasks,
):
    previous = get_config()
    saved = save_config(payload)
    admin_preferences_changed = user_preferences.sync_first_admin_preferences(DB_PATH, saved)
    matching_preferences_changed = (
        user_preferences.preferences_fingerprint(previous, MATCHER_RULES_VERSION)
        != user_preferences.preferences_fingerprint(saved, MATCHER_RULES_VERSION)
    )
    # Admin candidate-profile edits must refresh that same first-admin
    # evaluation set. Otherwise saved preferences advance while existing job
    # evaluations retain the old fingerprint and are not eligible for alerts.
    if admin_preferences_changed and matching_preferences_changed:
        with connect_sqlite(DB_PATH) as conn:
            admin = conn.execute(
                "SELECT id FROM users WHERE role='admin' AND status='active' ORDER BY id LIMIT 1"
            ).fetchone()
        if admin is not None:
            admin_id = int(admin[0])
            admin_preferences = user_preferences.get_user_preferences(DB_PATH, admin_id)
            background_tasks.add_task(
                refresh_user_job_evaluations, admin_id, admin_preferences
            )
    return {"config": saved, "runtime_path": str(RUNTIME_CONFIG_PATH)}


@app.get("/api/latency-summary", dependencies=[Depends(require_admin)])
def latency_summary(hours: int = 24):
    hours = max(1, min(hours, 168))
    cutoff = iso(now() - dt.timedelta(hours=hours))

    source_placeholders = ",".join("?" for _ in SOURCE_NAMES)
    with connect_sqlite(DB_PATH) as conn:
        rows = conn.execute(f"""
            SELECT source, discovery_latency_seconds
            FROM jobs
            WHERE discovered_at >= ?
              AND discovery_latency_seconds IS NOT NULL
              AND discovery_latency_seconds >= 0
              AND source IN ({source_placeholders})
            ORDER BY source, discovery_latency_seconds ASC
        """, (cutoff, *SOURCE_NAMES)).fetchall()

    by_source: dict[str, list[int]] = {}
    for source, latency in rows:
        by_source.setdefault(source, []).append(int(latency))

    def percentile(values: list[int], p: float) -> int | None:
        if not values:
            return None
        index = min(len(values) - 1, max(0, round((len(values) - 1) * p)))
        return values[index]

    summary = {}
    for source in SOURCE_NAMES:
        values = by_source.get(source, [])
        under_60 = sum(1 for value in values if value <= 60)
        under_120 = sum(1 for value in values if value <= 120)
        under_300 = sum(1 for value in values if value <= 300)
        summary[source] = {
            "samples": len(values),
            "p50_seconds": percentile(values, 0.50),
            "p90_seconds": percentile(values, 0.90),
            "max_seconds": max(values) if values else None,
            "under_60_seconds": under_60,
            "under_120_seconds": under_120,
            "under_300_seconds": under_300,
        }

    return {"hours": hours, "sources": summary}


GLOBAL_DISCOVERY_METHODS = frozenset({
    "commoncrawl_cdx", "commoncrawl_url_index", "sitemap", "career_link",
    "licensed_seed", "manual", "company_watch_manifest", "search_engine_serp",
})
GLOBAL_DISCOVERY_PROVIDERS = frozenset({
    "workday", "keka", "darwinbox", "greenhouse", "ashby", "lever",
    "smartrecruiters", "workable", "recruitee", *public_job_boards.LABELS,
})


def _normalise_global_ats_candidate_url(value: Any) -> dict[str, str]:
    """Canonicalise a public Workday/Keka/Darwinbox capture to its board root."""
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 2048:
        raise ValueError("A public ATS candidate URL of at most 2,048 characters is required.")
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Candidate URL is malformed.") from exc
    if (
        parsed.scheme.lower() != "https" or not parsed.hostname
        or parsed.username is not None or parsed.password is not None
        or port not in (None, 443) or parsed.query or parsed.fragment
    ):
        raise ValueError("Candidate URL must be HTTPS without credentials, a custom port, query or fragment.")
    host = parsed.hostname.lower().rstrip(".")
    segments = [segment for segment in parsed.path.split("/") if segment]
    public_board = public_job_boards.detect(value)
    if public_board:
        return {
            "provider": public_board.source, "board_key": public_board.key,
            "board_url": public_board.url, "candidate_host": public_board.host,
        }

    if re.fullmatch(r"[a-z0-9-]{1,80}\.wd[0-9]{1,3}\.myworkdayjobs\.com", host):
        if segments and re.fullmatch(r"[a-z]{2}-[A-Z]{2}", segments[0]):
            segments = segments[1:]
        if not segments or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", segments[0]):
            raise ValueError("Workday URL does not contain a valid public career site.")
        root_url = f"https://{host}/{segments[0]}"
        detected = board_discovery.detect_ats_board(root_url)
        if not detected or detected.get("provider") != "workday":
            raise ValueError("Workday career site could not be resolved.")
        parsed_board = _parse_workday_board_url(root_url)
        if not parsed_board:
            raise ValueError("Workday career site URL is not supported.")
        return {
            "provider": "workday", "board_key": f"{parsed_board['tenant']}:{parsed_board['site']}",
            "board_url": parsed_board["url"], "candidate_host": host,
        }

    if host.endswith(".keka.com"):
        if not segments or segments[0].casefold() != "careers" or len(segments) > 2:
            if not segments or segments[0].casefold() != "careers":
                raise ValueError("Keka candidate URL must be under /careers.")
            portal = segments[1].casefold() if len(segments) > 1 else "default"
            root_path = "/careers" if portal == "default" else f"/careers/{portal}"
        else:
            root_path = "/" + "/".join(segments)
        root_url = f"https://{host}{root_path}"
        detected = board_discovery.detect_ats_board(root_url)
        if not detected or detected.get("provider") != "keka":
            raise ValueError("Keka career portal URL is not supported.")
        return {
            "provider": "keka", "board_key": str(detected["board_key"]),
            "board_url": str(detected["board_url"]), "candidate_host": host,
        }

    detected = board_discovery.detect_ats_board(value.strip())
    if detected and detected.get("provider") in {
        "greenhouse", "ashby", "lever", "smartrecruiters", "workable", "recruitee"
    }:
        provider = str(detected["provider"])
        board_key = str(detected["board_key"])
        if provider == "recruitee":
            root_path = ""
        elif provider == "greenhouse":
            root_path = "/" + urlsplit(value.strip()).path.strip("/").split("/")[0]
        else:
            root_path = "/" + board_key
        root_url = f"https://{host}{root_path}"
        return {
            "provider": provider, "board_key": board_key,
            "board_url": root_url, "candidate_host": host,
        }

    if host.endswith(".darwinbox.in"):
        match = re.match(
            r"^/ms/candidatev2/(?P<company_id>[A-Za-z0-9_-]{1,100})/careers(?:/|$)",
            parsed.path, re.I,
        )
        host_match = re.fullmatch(r"[a-z0-9-]{1,80}\.darwinbox\.in", host)
        if not match or not host_match:
            raise ValueError("Darwinbox candidate URL must use a public candidate careers path.")
        company_id = match.group("company_id")
        root_url = f"https://{host}/ms/candidatev2/{company_id}/careers"
        detected = board_discovery.detect_ats_board(root_url)
        if not detected or detected.get("provider") != "darwinbox":
            raise ValueError("Darwinbox candidate careers URL is not supported.")
        return {
            "provider": "darwinbox", "board_key": str(detected["board_key"]),
            "board_url": root_url, "candidate_host": host,
        }

    raise ValueError(
        "Only supported public Workday, Keka, Darwinbox, Greenhouse, Ashby, "
        "Lever, SmartRecruiters and Workable candidate URLs are accepted."
    )


def _normalise_global_capture_time(value: Any) -> str | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str) or len(value.strip()) > 40:
        raise ValueError("source_captured_at must be an ISO timestamp or Common Crawl 14-digit timestamp.")
    raw = value.strip()
    try:
        if re.fullmatch(r"[0-9]{14}", raw):
            parsed = dt.datetime.strptime(raw, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        else:
            parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            parsed = parsed.astimezone(UTC)
    except ValueError as exc:
        raise ValueError("source_captured_at is not a valid ISO or Common Crawl timestamp.") from exc
    if parsed > now() + dt.timedelta(days=1):
        raise ValueError("source_captured_at cannot be in the future.")
    return parsed.isoformat()


@app.post("/api/discovery/global-candidates/import", dependencies=[Depends(require_admin)])
def import_global_ats_candidates(payload: dict[str, Any]):
    """Store unmatched public ATS URLs for review; never create employer records."""
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not 1 <= len(candidates) <= 200:
        raise HTTPException(status_code=422, detail="candidates must contain between 1 and 200 items.")
    timestamp = iso(now()) or ""
    inserted = updated = preserved_terminal = skipped = 0
    already_registered = 0
    errors: list[dict[str, Any]] = []
    with DB_LOCK, connect_sqlite(DB_PATH) as conn:
        for index, item in enumerate(candidates):
            try:
                if not isinstance(item, dict):
                    raise ValueError("candidate must be an object")
                board = _normalise_global_ats_candidate_url(item.get("board_url") or item.get("url"))
                method = str(item.get("discovery_method") or "").strip().lower()
                if method not in GLOBAL_DISCOVERY_METHODS:
                    raise ValueError("discovery_method is not supported")
                raw_reference = item.get("source_reference")
                if not isinstance(raw_reference, str):
                    raise ValueError("source_reference must be a string")
                source_reference = raw_reference.strip()
                if not source_reference or len(source_reference) > 2048:
                    raise ValueError("source_reference is required and must be at most 2,048 characters")
                captured_at = _normalise_global_capture_time(item.get("source_captured_at"))
                existing = conn.execute(
                    """SELECT id,review_status FROM ats_global_discovery_candidates
                       WHERE provider=? AND candidate_host=? AND board_key=?""",
                    (board["provider"], board["candidate_host"], board["board_key"]),
                ).fetchone()
                known_directory_board = conn.execute(
                    """SELECT 1 FROM ats_board_registry
                       WHERE provider=? AND lower(board_key)=lower(?)
                         AND directory_last_crawled IS NOT NULL LIMIT 1""",
                    (board["provider"], board["board_key"]),
                ).fetchone()
                if known_directory_board and not (existing and existing[1] in {"linked", "rejected"}):
                    already_registered += 1
                    continue
                conn.execute(
                    """INSERT INTO ats_global_discovery_candidates(
                           provider,board_key,board_url,candidate_host,discovery_method,
                           source_reference,source_captured_at,first_discovered_at,last_seen_at,
                           confidence,review_status,created_at,updated_at
                       ) VALUES(?,?,?,?,?,?,?,?,?,'low','discovered',?,?)
                       ON CONFLICT(provider,candidate_host,board_key) DO UPDATE SET
                           board_url=excluded.board_url,
                           candidate_host=excluded.candidate_host,
                           discovery_method=CASE
                               WHEN ats_global_discovery_candidates.source_captured_at IS NULL
                                 OR (excluded.source_captured_at IS NOT NULL AND excluded.source_captured_at >= ats_global_discovery_candidates.source_captured_at)
                               THEN excluded.discovery_method ELSE ats_global_discovery_candidates.discovery_method END,
                           source_reference=CASE
                               WHEN ats_global_discovery_candidates.source_captured_at IS NULL
                                 OR (excluded.source_captured_at IS NOT NULL AND excluded.source_captured_at >= ats_global_discovery_candidates.source_captured_at)
                               THEN excluded.source_reference ELSE ats_global_discovery_candidates.source_reference END,
                           source_captured_at=CASE
                               WHEN ats_global_discovery_candidates.source_captured_at IS NULL
                                 OR (excluded.source_captured_at IS NOT NULL AND excluded.source_captured_at >= ats_global_discovery_candidates.source_captured_at)
                               THEN excluded.source_captured_at ELSE ats_global_discovery_candidates.source_captured_at END,
                           last_seen_at=excluded.last_seen_at,
                           review_status=CASE WHEN ats_global_discovery_candidates.review_status IN ('linked','rejected')
                                              THEN ats_global_discovery_candidates.review_status ELSE 'discovered' END,
                           updated_at=CASE WHEN ats_global_discovery_candidates.last_error_type IS NULL
                                           THEN excluded.updated_at
                                           ELSE ats_global_discovery_candidates.updated_at END""",
                    (
                        board["provider"], board["board_key"], board["board_url"], board["candidate_host"],
                        method, source_reference, captured_at, timestamp, timestamp, timestamp, timestamp,
                    ),
                )
                if existing is None:
                    inserted += 1
                elif existing[1] in {"linked", "rejected"}:
                    preserved_terminal += 1
                else:
                    updated += 1
            except ValueError as exc:
                skipped += 1
                errors.append({"index": index, "reason": str(exc)[:200]})
        conn.commit()
    return {
        "received": len(candidates), "inserted": inserted, "updated": updated,
        "preserved_terminal": preserved_terminal, "already_registered": already_registered,
        "skipped": skipped, "errors": errors,
        "company_records_created": 0, "boards_linked": 0, "verified": 0, "activated": 0,
    }


AUTO_ADD_GLOBAL_ATS_PROVIDERS = {
    "greenhouse": ("greenhouse_boards", 50),
    "ashby": ("ashby_boards", 20),
    "lever": ("lever_boards", LEVER_MAX_BOARDS),
    "workday": ("workday_boards", WORKDAY_MAX_BOARDS),
    "smartrecruiters": ("smartrecruiters_boards", SMARTRECRUITERS_MAX_BOARDS),
    "workable": ("workable_boards", WORKABLE_MAX_BOARDS),
    "keka": ("keka_boards", KEKA_MAX_BOARDS),
    "darwinbox": ("darwinbox_boards", DARWINBOX_MAX_BOARDS),
    "recruitee": ("recruitee_boards", recruitee.MAX_BOARDS),
    "avature": ("avature_boards", public_job_boards.MAX_BOARDS),
    "bamboohr": ("bamboohr_boards", public_job_boards.MAX_BOARDS),
    "breezy": ("breezy_boards", public_job_boards.MAX_BOARDS),
    "freshteam": ("freshteam_boards", public_job_boards.MAX_BOARDS),
}
GLOBAL_ATS_AUTO_ADD_RETRY_SECONDS = 6 * 60 * 60


def auto_add_verified_global_ats_candidates(limit: int = 2) -> dict[str, int]:
    """Probe a small batch of discovered and LastRound public ATS boards."""
    limit = max(0, min(int(limit), 2))
    if not limit:
        return {"attempted": 0, "added": 0, "failed": 0}

    provider_placeholders = ",".join("?" for _ in AUTO_ADD_GLOBAL_ATS_PROVIDERS)
    providers = tuple(AUTO_ADD_GLOBAL_ATS_PROVIDERS)
    retry_before = iso(now() - dt.timedelta(seconds=GLOBAL_ATS_AUTO_ADD_RETRY_SECONDS))
    with connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        discovered_candidates = conn.execute(
            f"""SELECT g.id,g.provider,g.board_key,g.board_url,g.candidate_host,
                       'global' AS candidate_source,NULL AS company_name
               FROM ats_global_discovery_candidates g
               WHERE g.review_status='discovered'
                 AND (g.last_error_type IS NULL OR (
                     g.last_error_type<>'ExistingBoardRejected' AND g.updated_at<=?
                 ))
                 AND g.provider IN ({provider_placeholders})
                 AND NOT EXISTS (
                     SELECT 1 FROM ats_board_registry b
                     WHERE b.provider=g.provider AND lower(b.board_key)=lower(g.board_key)
                       AND b.directory_last_crawled IS NOT NULL
                 )
               ORDER BY g.last_seen_at DESC,g.id DESC LIMIT 100""",
            (retry_before, *providers),
        ).fetchall()
        directory_candidates = conn.execute(
            f"""SELECT b.id,b.provider,b.board_key,b.board_url,NULL AS candidate_host,
                      'directory' AS candidate_source,c.company_name
               FROM ats_board_registry b
               JOIN employer_companies c ON c.id=b.company_id
               WHERE b.review_status='discovered'
                 AND (b.last_error_type IS NULL OR (
                     b.last_error_type<>'ExistingBoardRejected' AND b.updated_at<=?
                 ))
                 AND b.directory_last_crawled IS NOT NULL
                 AND b.provider IN ({provider_placeholders})
               ORDER BY b.directory_last_crawled DESC,b.last_seen_at DESC,b.id DESC LIMIT 100""",
            (retry_before, *providers),
        ).fetchall()
        candidates = []
        for index in range(max(len(discovered_candidates), len(directory_candidates))):
            if index < len(discovered_candidates):
                candidates.append(discovered_candidates[index])
            if index < len(directory_candidates):
                candidates.append(directory_candidates[index])

    attempted = added = failed = 0
    for row in candidates:
        if attempted >= limit:
            break
        candidate = dict(row)
        provider = str(candidate["provider"])
        config_key, max_boards = AUTO_ADD_GLOBAL_ATS_PROVIDERS[provider]
        board_url = str(candidate["board_url"])
        candidate_source = str(candidate["candidate_source"])
        detected = board_discovery.detect_ats_board(board_url)
        if not detected or detected.get("provider") != provider:
            continue

        initial_config = get_config()
        entries = list(initial_config.get(config_key) or [])

        def same_board(item: Any) -> bool:
            if not isinstance(item, dict):
                return False
            if provider == "workday":
                parsed = _parse_workday_board_url(item.get("url"))
                return bool(parsed and f"{parsed['tenant']}:{parsed['site']}".casefold() == str(candidate["board_key"]).casefold())
            key = str(candidate["board_key"]).casefold()
            if provider == "greenhouse":
                return str(item.get("token") or "").strip().casefold() == key
            if provider in {"ashby", "recruitee"}:
                return str(item.get("board") or "").strip().casefold() == key
            if provider == "lever":
                instance = "eu" if ".eu." in (urlsplit(board_url).hostname or "") else "global"
                return (
                    str(item.get("site") or "").strip().casefold() == key
                    and str(item.get("instance") or "global").strip().casefold() == instance
                )
            if provider == "smartrecruiters":
                value = item.get("company_identifier") or item.get("identifier")
                return isinstance(value, str) and value.strip().casefold() == key
            if provider == "workable":
                value = item.get("account") or item.get("subdomain")
                return isinstance(value, str) and value.strip().casefold() == key
            if provider in {"keka", "darwinbox"}:
                value = item.get("careers_url") or item.get("url")
                existing = board_discovery.detect_ats_board(value) if isinstance(value, str) else None
                return bool(existing and existing.get("provider") == provider and existing.get("board_key", "").casefold() == key)
            if provider in public_job_boards.LABELS:
                existing = public_job_boards.detect(item.get("careers_url"))
                return bool(existing and existing.source == provider and existing.key.casefold() == key)
            return False

        configured_entry = next((item for item in entries if same_board(item)), None)
        if configured_entry is None and len(entries) >= max_boards:
            continue

        attempted += 1
        try:
            probe = board_discovery.probe_public_board(candidate)
            if probe.get("verified") is not True:
                raise ValueError("public_board_probe_not_verified")
        except Exception as exc:
            with DB_LOCK, connect_sqlite(DB_PATH) as conn:
                table = "ats_board_registry" if candidate_source == "directory" else "ats_global_discovery_candidates"
                conn.execute(
                    f"UPDATE {table} SET last_error_type=?,updated_at=? WHERE id=? AND review_status='discovered'",
                    (type(exc).__name__[:80], iso(now()), int(candidate["id"])),
                )
                conn.commit()
            failed += 1
            log.info("Global ATS board probe failed provider=%s error_type=%s", provider, type(exc).__name__)
            continue

        key = str(candidate["board_key"])
        label = str(detected.get("tenant") or key.split(":", 1)[0]) if provider == "workday" else key
        company = str(candidate.get("company_name") or "").strip()
        if not company:
            company = re.sub(r"(?<=[a-z])(?=[A-Z])|[-_]+", " ", label).strip().title() or provider.title()
        if provider == "workday":
            registry_entry = {"url": board_url, "company": company}
        elif provider == "greenhouse":
            registry_entry = {"token": key, "company": company}
        elif provider in {"ashby", "recruitee"}:
            registry_entry = {"board": key, "company": company}
        elif provider == "lever":
            registry_entry = {
                "site": key, "company": company,
                "instance": "eu" if ".eu." in (urlsplit(board_url).hostname or "") else "global",
            }
        elif provider == "smartrecruiters":
            registry_entry = {"company_identifier": key, "company": company}
        elif provider == "workable":
            registry_entry = {"account": key, "company": company}
        else:
            registry_entry = {"careers_url": board_url, "company": company}
        timestamp = iso(now()) or ""

        # Serialize with dashboard saves so an automatic board addition cannot
        # overwrite a newer admin preference/configuration update.
        with config_lock:
            config = get_config()
            entries = list(config.get(config_key) or [])
            configured_entry = next((item for item in entries if same_board(item)), None)
            if configured_entry is None and len(entries) >= max_boards:
                continue
            if configured_entry is None:
                entries.append(registry_entry)
                configured_entry = registry_entry
            config[config_key] = entries
            config.setdefault("source_enabled", {})[provider] = True
            try:
                validate_config(_merge_config(_default_config(), config))
            except HTTPException as exc:
                with DB_LOCK, connect_sqlite(DB_PATH) as conn:
                    table = "ats_board_registry" if candidate_source == "directory" else "ats_global_discovery_candidates"
                    conn.execute(
                        f"UPDATE {table} SET last_error_type=?,updated_at=? WHERE id=? AND review_status='discovered'",
                        (f"Config{exc.status_code}", timestamp, int(candidate["id"])),
                    )
                    conn.commit()
                failed += 1
                continue

            try:
                with DB_LOCK, connect_sqlite(DB_PATH) as conn:
                    conn.row_factory = sqlite3.Row
                    conn.execute("BEGIN IMMEDIATE")
                    if candidate_source == "directory":
                        current = conn.execute(
                            "SELECT review_status FROM ats_board_registry WHERE id=? AND directory_last_crawled IS NOT NULL",
                            (int(candidate["id"]),),
                        ).fetchone()
                    else:
                        current = conn.execute(
                            "SELECT review_status FROM ats_global_discovery_candidates WHERE id=?",
                            (int(candidate["id"]),),
                        ).fetchone()
                    if not current or current["review_status"] != "discovered":
                        conn.rollback()
                        continue

                    board = conn.execute(
                        """SELECT b.id,b.company_id,b.review_status,c.company_name
                           FROM ats_board_registry b JOIN employer_companies c ON c.id=b.company_id
                           WHERE b.provider=? AND (b.board_url=? OR lower(b.board_key)=lower(?))
                           ORDER BY CASE b.review_status WHEN 'active' THEN 0 ELSE 1 END,b.id LIMIT 1""",
                        (provider, board_url, key),
                    ).fetchone()
                    if board and board["review_status"] == "rejected":
                        table = "ats_board_registry" if candidate_source == "directory" else "ats_global_discovery_candidates"
                        conn.execute(
                            f"UPDATE {table} SET last_error_type='ExistingBoardRejected',updated_at=? WHERE id=?",
                            (timestamp, int(candidate["id"])),
                        )
                        conn.commit()
                        failed += 1
                        continue

                    if board:
                        board_id = int(board["id"])
                        company_id = int(board["company_id"])
                        company = str(board["company_name"])
                        conn.execute(
                            """UPDATE ats_board_registry SET review_status='active',confidence='high',
                                      baseline_pending=CASE WHEN review_status='active' THEN baseline_pending ELSE 1 END,
                                      last_verified_at=?,last_seen_at=?,last_error_type=NULL,updated_at=? WHERE id=?""",
                            (timestamp, timestamp, timestamp, board_id),
                        )
                    else:
                        domain = f"ats-auto:{provider}:{key.casefold()}"
                        conn.execute(
                            """INSERT OR IGNORE INTO employer_companies(
                                   company_name,domain,website_url,careers_url,country,discovery_status,
                                   pages_checked,last_discovered_at,error_count,created_at,updated_at
                               ) VALUES(?,?,?,?,NULL,'auto_discovered',0,?,0,?,?)""",
                            (company, domain, board_url, board_url, timestamp, timestamp, timestamp),
                        )
                        company_id = int(conn.execute(
                            "SELECT id FROM employer_companies WHERE domain=?", (domain,),
                        ).fetchone()[0])
                        cursor = conn.execute(
                            """INSERT INTO ats_board_registry(
                                   company_id,provider,board_key,board_url,discovered_from,confidence,
                                   collector_source,collector_available,review_status,last_verified_at,
                                   last_seen_at,baseline_pending,created_at,updated_at
                               ) VALUES(?,?,?,?,?,'high',?,1,'active',?,?,1,?,?)""",
                            (company_id, provider, key, board_url, board_url, provider,
                             timestamp, timestamp, timestamp, timestamp),
                        )
                        board_id = int(cursor.lastrowid)

                    configured_entry["company"] = company
                    configured_entry["registry_id"] = board_id
                    saved = save_config(config)
                    if candidate_source == "global":
                        conn.execute(
                            """UPDATE ats_global_discovery_candidates
                               SET confidence='high',review_status='linked',linked_company_id=?,linked_board_registry_id=?,
                                   last_error_type=NULL,updated_at=? WHERE id=?""",
                            (company_id, board_id, timestamp, int(candidate["id"])),
                        )
                    conn.commit()
            except Exception as exc:
                if candidate_source == "directory":
                    with DB_LOCK, connect_sqlite(DB_PATH) as conn:
                        conn.execute(
                            "UPDATE ats_board_registry SET last_error_type=?,updated_at=? WHERE id=? AND review_status='discovered'",
                            (type(exc).__name__[:80], timestamp, int(candidate["id"])),
                        )
                        conn.commit()
                failed += 1
                log.warning("Global ATS auto-add failed provider=%s error_type=%s", provider, type(exc).__name__)
                continue

        try:
            board_scheduler.sync_config(str(DB_PATH), saved)
        except Exception as exc:
            log.warning("Global ATS schedule sync deferred provider=%s error_type=%s", provider, type(exc).__name__)
        added += 1

    return {"attempted": attempted, "added": added, "failed": failed}


COMPANY_WATCH_MANIFEST_PATH = Path(__file__).with_name("data") / "company_watch_companies_2026-11-18.csv"
COMPANY_WATCH_MANIFEST_SOURCE_REF = "main@da7e42dbaaeee0a89ebdde92799aee8db7543ec6"
COMPANY_WATCH_MANIFEST_SHA256 = "146582ae4f3d68a9f13eff23b90bcf2ef5f28c9ab2020948d1ffaf82a5e7e4bd"


@app.post("/api/discovery/company-watch/import", dependencies=[Depends(require_admin)])
def import_company_watch_manifest(payload: dict[str, Any] | None = None):
    """Import the pinned 100-row manifest as review-only rows and ATS candidates."""
    dry_run = bool(payload and payload.get("dry_run"))
    try:
        manifest = company_watch_manifest.parse_manifest(
            COMPANY_WATCH_MANIFEST_PATH, _normalise_global_ats_candidate_url
        )
    except (OSError, UnicodeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"Company Watch manifest validation failed: {exc}") from exc

    if manifest["manifest_sha256"] != COMPANY_WATCH_MANIFEST_SHA256:
        raise HTTPException(
            status_code=409,
            detail="Pinned Company Watch manifest hash changed; update the source reference before importing.",
        )

    summary = {
        "manifest_sha256": manifest["manifest_sha256"],
        "source_ref": COMPANY_WATCH_MANIFEST_SOURCE_REF,
        "rows_total": manifest["rows_total"],
        "classification_counts": manifest["counts"],
        "dry_run": dry_run,
        "company_records_created": 0,
        "boards_linked": 0,
        "verified": 0,
        "activated": 0,
        "scheduled": 0,
        "network_requests": 0,
        "notifications_sent": 0,
    }
    if dry_run:
        return summary

    timestamp = iso(now()) or ""
    inserted = updated = preserved_terminal = 0
    with DB_LOCK, connect_sqlite(DB_PATH) as conn:
        for row in manifest["rows"]:
            candidate_id = None
            candidate = row["candidate"]
            if candidate:
                source_reference = row["verification_source"] or row["careers_url"]
                existing = conn.execute(
                    """SELECT id,review_status,discovery_method,source_reference
                       FROM ats_global_discovery_candidates
                       WHERE provider=? AND candidate_host=? AND board_key=?""",
                    (candidate["provider"], candidate["candidate_host"], candidate["board_key"]),
                ).fetchone()
                conn.execute(
                    """INSERT INTO ats_global_discovery_candidates(
                           provider,board_key,board_url,candidate_host,discovery_method,
                           source_reference,source_captured_at,first_discovered_at,last_seen_at,
                           confidence,review_status,created_at,updated_at
                       ) VALUES(?,?,?,?,?, ?,NULL,?,?,?,'discovered',?,?)
                       ON CONFLICT(provider,candidate_host,board_key) DO UPDATE SET
                           board_url=excluded.board_url,
                           discovery_method=CASE
                               WHEN COALESCE(ats_global_discovery_candidates.discovery_method,'')!=''
                               THEN ats_global_discovery_candidates.discovery_method
                               ELSE excluded.discovery_method END,
                           source_reference=CASE
                               WHEN COALESCE(ats_global_discovery_candidates.source_reference,'')!=''
                               THEN ats_global_discovery_candidates.source_reference
                               ELSE excluded.source_reference END,
                           last_seen_at=excluded.last_seen_at,
                           review_status=CASE
                               WHEN ats_global_discovery_candidates.review_status IN ('linked','rejected')
                               THEN ats_global_discovery_candidates.review_status ELSE 'discovered' END,
                           updated_at=excluded.updated_at""",
                    (
                        candidate["provider"], candidate["board_key"], candidate["board_url"],
                        candidate["candidate_host"], "company_watch_manifest",
                        source_reference, timestamp, timestamp, row["candidate_confidence"],
                        timestamp, timestamp,
                    ),
                )
                candidate_id = int(conn.execute(
                    """SELECT id FROM ats_global_discovery_candidates
                       WHERE provider=? AND candidate_host=? AND board_key=?""",
                    (candidate["provider"], candidate["candidate_host"], candidate["board_key"]),
                ).fetchone()[0])
                if existing is None:
                    inserted += 1
                elif existing[1] in {"linked", "rejected"}:
                    preserved_terminal += 1
                else:
                    updated += 1

            conn.execute(
                """INSERT INTO company_watch_manifest_rows(
                       manifest_sha256,row_number,company_name,sector,country,careers_url,
                       board_type,scan_mode,scan_enabled,verification_status,
                       verification_source,verification_note,classification,review_reason,
                       candidate_provider,candidate_board_key,candidate_host,candidate_id,imported_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(manifest_sha256,row_number) DO UPDATE SET
                       company_name=excluded.company_name,sector=excluded.sector,
                       country=excluded.country,careers_url=excluded.careers_url,
                       board_type=excluded.board_type,scan_mode=excluded.scan_mode,
                       scan_enabled=excluded.scan_enabled,
                       verification_status=excluded.verification_status,
                       verification_source=excluded.verification_source,
                       verification_note=excluded.verification_note,
                       classification=excluded.classification,
                       review_reason=excluded.review_reason,
                       candidate_provider=excluded.candidate_provider,
                       candidate_board_key=excluded.candidate_board_key,
                       candidate_host=excluded.candidate_host,
                       candidate_id=excluded.candidate_id,
                       imported_at=excluded.imported_at""",
                (
                    manifest["manifest_sha256"], row["row_number"], row["company_name"],
                    row["sector"], row["country"], row["careers_url"], row["board_type"],
                    row["scan_mode"], row["scan_enabled"], row["verification_status"],
                    row["verification_source"], row["verification_note"], row["classification"],
                    row["review_reason"], candidate.get("provider") if candidate else None,
                    candidate.get("board_key") if candidate else None,
                    candidate.get("candidate_host") if candidate else None,
                    candidate_id, timestamp,
                ),
            )

        manual_review = manifest["counts"].get("manual_review", 0)
        invalid = manifest["counts"].get("invalid", 0)
        conn.execute(
            """INSERT INTO company_watch_manifest_imports(
                   manifest_sha256,source_ref,rows_total,candidate_staged,manual_review,invalid,
                   candidate_inserted,candidate_updated,candidate_preserved_terminal,imported_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(manifest_sha256) DO UPDATE SET
                   source_ref=excluded.source_ref,rows_total=excluded.rows_total,
                   candidate_staged=excluded.candidate_staged,manual_review=excluded.manual_review,
                   invalid=excluded.invalid,candidate_inserted=excluded.candidate_inserted,
                   candidate_updated=excluded.candidate_updated,
                   candidate_preserved_terminal=excluded.candidate_preserved_terminal,
                   imported_at=excluded.imported_at""",
            (
                manifest["manifest_sha256"], COMPANY_WATCH_MANIFEST_SOURCE_REF,
                manifest["rows_total"], manifest["counts"].get("candidate_staged", 0),
                manual_review, invalid, inserted, updated, preserved_terminal, timestamp,
            ),
        )
        conn.commit()

    summary.update({
        "dry_run": False,
        "candidate_inserted": inserted,
        "candidate_updated": updated,
        "candidate_preserved_terminal": preserved_terminal,
        "manual_review_rows": manifest["counts"].get("manual_review", 0),
        "invalid_rows": manifest["counts"].get("invalid", 0),
    })
    return summary


@app.get("/api/discovery/company-watch/manifest", dependencies=[Depends(require_admin)])
def company_watch_manifest_status():
    with connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        batch = conn.execute(
            "SELECT * FROM company_watch_manifest_imports ORDER BY imported_at DESC LIMIT 1"
        ).fetchone()
        if not batch:
            return {"imported": False, "manifest": None, "classification_counts": {}}
        counts = conn.execute(
            """SELECT classification,COUNT(*) AS count
               FROM company_watch_manifest_rows WHERE manifest_sha256=?
               GROUP BY classification ORDER BY classification""",
            (batch["manifest_sha256"],),
        ).fetchall()
        manual_rows = conn.execute(
            """SELECT row_number,company_name,sector,country,careers_url,board_type,scan_mode,
                      scan_enabled,verification_status,verification_source,verification_note,
                      classification,review_reason,candidate_provider,candidate_board_key,candidate_host
               FROM company_watch_manifest_rows
               WHERE manifest_sha256=? AND classification!='candidate_staged'
               ORDER BY row_number""",
            (batch["manifest_sha256"],),
        ).fetchall()
    return {
        "imported": True, "manifest": dict(batch),
        "classification_counts": {row["classification"]: row["count"] for row in counts},
        "manual_review_rows": [dict(row) for row in manual_rows],
    }


@app.get("/api/discovery/global-candidates", dependencies=[Depends(require_admin)])
def list_global_ats_candidates(status: str | None = None, provider: str | None = None, limit: int = 250):
    limit = max(1, min(int(limit), 500))
    if status and status not in {"discovered", "linked", "rejected", "stale"}:
        raise HTTPException(status_code=422, detail="Unsupported candidate review status.")
    if provider and provider not in GLOBAL_DISCOVERY_PROVIDERS:
        raise HTTPException(status_code=422, detail="Unsupported global candidate provider.")
    query = """SELECT g.id,g.provider,g.board_key,g.board_url,g.candidate_host,
                      g.discovery_method,g.source_reference,g.source_captured_at,
                      g.first_discovered_at,g.last_seen_at,g.confidence,g.review_status,
                      g.linked_company_id,g.linked_board_registry_id,g.last_error_type,c.company_name,
                      b.review_status AS board_review_status,
                      (SELECT m.row_number FROM company_watch_manifest_rows m
                       WHERE m.candidate_id=g.id ORDER BY m.imported_at DESC LIMIT 1) AS manifest_row_number,
                      (SELECT m.manifest_sha256 FROM company_watch_manifest_rows m
                       WHERE m.candidate_id=g.id ORDER BY m.imported_at DESC LIMIT 1) AS manifest_sha256,
                      (SELECT m.company_name FROM company_watch_manifest_rows m
                       WHERE m.candidate_id=g.id ORDER BY m.imported_at DESC LIMIT 1) AS manifest_company_name,
                      (SELECT m.sector FROM company_watch_manifest_rows m
                       WHERE m.candidate_id=g.id ORDER BY m.imported_at DESC LIMIT 1) AS manifest_sector,
                      (SELECT m.country FROM company_watch_manifest_rows m
                       WHERE m.candidate_id=g.id ORDER BY m.imported_at DESC LIMIT 1) AS manifest_country,
                      (SELECT m.careers_url FROM company_watch_manifest_rows m
                       WHERE m.candidate_id=g.id ORDER BY m.imported_at DESC LIMIT 1) AS manifest_careers_url,
                      (SELECT m.scan_enabled FROM company_watch_manifest_rows m
                       WHERE m.candidate_id=g.id ORDER BY m.imported_at DESC LIMIT 1) AS manifest_scan_enabled,
                      (SELECT m.verification_status FROM company_watch_manifest_rows m
                       WHERE m.candidate_id=g.id ORDER BY m.imported_at DESC LIMIT 1) AS manifest_verification_status,
                      (SELECT m.verification_source FROM company_watch_manifest_rows m
                       WHERE m.candidate_id=g.id ORDER BY m.imported_at DESC LIMIT 1) AS manifest_verification_source,
                      (SELECT m.verification_note FROM company_watch_manifest_rows m
                       WHERE m.candidate_id=g.id ORDER BY m.imported_at DESC LIMIT 1) AS manifest_verification_note,
                      (SELECT m.review_reason FROM company_watch_manifest_rows m
                       WHERE m.candidate_id=g.id ORDER BY m.imported_at DESC LIMIT 1) AS manifest_review_reason,
                      g.created_at,g.updated_at
               FROM ats_global_discovery_candidates g
               LEFT JOIN employer_companies c ON c.id=g.linked_company_id
               LEFT JOIN ats_board_registry b ON b.id=g.linked_board_registry_id"""
    clauses: list[str] = []
    values: list[Any] = []
    if status:
        clauses.append("g.review_status=?")
        values.append(status)
    if provider:
        clauses.append("g.provider=?")
        values.append(provider)
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY g.last_seen_at DESC,g.id DESC LIMIT ?"
    values.append(limit)
    with connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(query, values).fetchall()
    return {"candidates": [dict(row) for row in rows]}


def _global_candidate_discovered_from(candidate: Any) -> str:
    """Use a safe clickable HTTPS provenance URL or fall back to the public board root."""
    board_url = str(candidate["board_url"])
    reference = str(candidate["source_reference"] or "")
    try:
        parsed = urlsplit(reference)
        if parsed.scheme.lower() == "https" and parsed.hostname and parsed.username is None and parsed.password is None:
            return reference
    except ValueError:
        pass
    return board_url


@app.post("/api/discovery/global-candidates/{candidate_id}/link", dependencies=[Depends(require_admin)])
def link_global_ats_candidate(candidate_id: int, payload: dict[str, Any]):
    company_id = payload.get("company_id")
    if isinstance(company_id, bool) or not isinstance(company_id, int) or company_id < 1:
        raise HTTPException(status_code=422, detail="company_id must be a positive integer.")
    timestamp = iso(now()) or ""
    with DB_LOCK, connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        candidate = conn.execute(
            "SELECT * FROM ats_global_discovery_candidates WHERE id=?", (candidate_id,)
        ).fetchone()
        if not candidate:
            raise HTTPException(status_code=404, detail="ATS candidate was not found.")
        if candidate["review_status"] == "rejected":
            raise HTTPException(status_code=409, detail="Rejected ATS candidates cannot be linked.")
        if candidate["review_status"] == "linked":
            if candidate["linked_company_id"] == company_id:
                linked_board = conn.execute(
                    "SELECT review_status FROM ats_board_registry WHERE id=?",
                    (candidate["linked_board_registry_id"],),
                ).fetchone()
                board_status = str(linked_board[0]) if linked_board else "unknown"
                return {
                    "candidate_id": candidate_id, "review_status": "linked",
                    "board_registry_id": candidate["linked_board_registry_id"],
                    "board_review_status": board_status,
                    "verified": board_status in {"verified", "active"},
                    "activated": board_status == "active",
                }
            raise HTTPException(status_code=409, detail="ATS candidate is already linked to another employer.")
        company = conn.execute("SELECT id,company_name FROM employer_companies WHERE id=?", (company_id,)).fetchone()
        if not company:
            raise HTTPException(status_code=404, detail="Employer company was not found.")
        existing = conn.execute(
            """SELECT id,company_id,review_status FROM ats_board_registry
               WHERE provider=? AND board_url=? ORDER BY id LIMIT 1""",
            (candidate["provider"], candidate["board_url"]),
        ).fetchone()
        if existing and int(existing["company_id"]) != company_id:
            raise HTTPException(status_code=409, detail="This ATS board URL is already associated with a different employer.")
        key_conflict = conn.execute(
            """SELECT id,board_url FROM ats_board_registry
               WHERE company_id=? AND provider=? AND board_key=? ORDER BY id LIMIT 1""",
            (company_id, candidate["provider"], candidate["board_key"]),
        ).fetchone()
        if key_conflict and not existing and str(key_conflict["board_url"]) != str(candidate["board_url"]):
            raise HTTPException(status_code=409, detail="This employer already has a different board URL with the same ATS board key.")
        if existing:
            board_registry_id = int(existing["id"])
            board_review_status = str(existing["review_status"])
        else:
            provider = str(candidate["provider"])
            collector_source = board_discovery.COLLECTOR_SOURCES.get(provider)
            collector_available = bool(collector_source)
            cursor = conn.execute(
                """INSERT INTO ats_board_registry(
                       company_id,provider,board_key,board_url,discovered_from,confidence,
                       collector_source,collector_available,review_status,last_seen_at,
                       created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,?,?, 'discovered',?,?,?)""",
                (
                    company_id, provider, candidate["board_key"], candidate["board_url"],
                    _global_candidate_discovered_from(candidate),
                    candidate["confidence"],
                    collector_source, int(collector_available), timestamp, timestamp, timestamp,
                ),
            )
            board_registry_id = int(cursor.lastrowid)
            board_review_status = "discovered"
        conn.execute(
            """UPDATE ats_global_discovery_candidates
               SET review_status='linked',linked_company_id=?,linked_board_registry_id=?,updated_at=?
               WHERE id=?""",
            (company_id, board_registry_id, timestamp, candidate_id),
        )
        conn.commit()
    return {
        "candidate_id": candidate_id, "company_id": company_id,
        "company_name": company["company_name"], "board_registry_id": board_registry_id,
        "review_status": "linked", "board_review_status": board_review_status,
        "verified": board_review_status in {"verified", "active"},
        "activated": board_review_status == "active",
    }


@app.post("/api/discovery/global-candidates/{candidate_id}/review", dependencies=[Depends(require_admin)])
def review_global_ats_candidate(candidate_id: int, payload: dict[str, Any]):
    status = str(payload.get("status") or "").strip().lower()
    if status != "rejected":
        raise HTTPException(status_code=422, detail="Only 'rejected' is supported for unmatched candidates.")
    with DB_LOCK, connect_sqlite(DB_PATH) as conn:
        row = conn.execute(
            "SELECT review_status FROM ats_global_discovery_candidates WHERE id=?", (candidate_id,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="ATS candidate was not found.")
        if row[0] == "linked":
            raise HTTPException(status_code=409, detail="Linked ATS candidates must be managed through the employer board registry.")
        conn.execute(
            "UPDATE ats_global_discovery_candidates SET review_status='rejected',updated_at=? WHERE id=?",
            (iso(now()), candidate_id),
        )
        conn.commit()
    return {"candidate_id": candidate_id, "review_status": "rejected", "activated": False}


@app.get("/api/discovery/global-candidates/discovery-status", dependencies=[Depends(require_admin)])
def global_ats_discovery_status():
    """Show persisted CDX cooldowns, crawl selection, host budgets and run history."""
    return global_ats_discovery.discovery_status(str(DB_PATH))


@app.post("/api/discovery/global-candidates/discover/commoncrawl", dependencies=[Depends(require_admin)])
def run_commoncrawl_candidate_discovery():
    """Run one globally serialized Common Crawl catalogue refresh or provider query."""
    result = global_ats_discovery.run_commoncrawl_once(
        str(DB_PATH),
        importer=import_global_ats_candidates,
    )
    auto_add = auto_add_verified_global_ats_candidates()
    return {**result, "auto_added": auto_add["added"], "auto_add_attempted": auto_add["attempted"]}


@app.post("/api/discovery/global-candidates/discover/sitemaps", dependencies=[Depends(require_admin)])
def run_public_sitemap_candidate_discovery(payload: dict[str, Any]):
    """Scan one submitted public site for sitemap/career-link ATS candidates only."""
    website_url = payload.get("website_url")
    careers_url = payload.get("careers_url")
    if not isinstance(website_url, str) or not website_url.strip():
        raise HTTPException(status_code=422, detail="website_url is required.")
    if careers_url is not None and not isinstance(careers_url, str):
        raise HTTPException(status_code=422, detail="careers_url must be a string when supplied.")
    try:
        return global_ats_discovery.discover_public_sitemaps(
            str(DB_PATH),
            website_url,
            careers_url=careers_url,
            importer=import_global_ats_candidates,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/discovery/companies/scan", dependencies=[Depends(require_admin)])
def discover_company_boards(payload: dict[str, Any]):
    """Register one employer and discover public ATS board candidates for review."""
    company_name = str(payload.get("company_name") or "").strip()
    website_url = str(payload.get("website_url") or "").strip()
    careers_url_value = payload.get("careers_url")
    careers_url = str(careers_url_value).strip() if careers_url_value else None
    country_value = payload.get("country")
    country = str(country_value).strip()[:80] if country_value else None
    if not company_name or not website_url:
        raise HTTPException(status_code=422, detail="company_name and website_url are required.")
    try:
        result = board_discovery.discover_public_careers(
            company_name, website_url, careers_url
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    domain = board_discovery.domain_key(result["website_url"])
    timestamp = iso(now())
    with DB_LOCK, connect_sqlite(DB_PATH) as conn:
        conn.execute(
            """INSERT INTO employer_companies(
                   company_name,domain,website_url,careers_url,country,discovery_status,
                   pages_checked,last_discovered_at,error_count,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(domain) DO UPDATE SET
                   company_name=excluded.company_name,
                   website_url=excluded.website_url,
                   careers_url=excluded.careers_url,
                   country=COALESCE(excluded.country,employer_companies.country),
                   discovery_status=excluded.discovery_status,
                   pages_checked=excluded.pages_checked,
                   last_discovered_at=excluded.last_discovered_at,
                   error_count=excluded.error_count,
                   updated_at=excluded.updated_at""",
            (
                company_name, domain, result["website_url"], result["careers_url"],
                country, result["discovery_status"], result["pages_checked"],
                timestamp, len(result["errors"]), timestamp, timestamp,
            ),
        )
        company_row = conn.execute(
            "SELECT id FROM employer_companies WHERE domain=?", (domain,)
        ).fetchone()
        company_id = int(company_row[0])
        stored_ids: list[int] = []
        for board in result["boards"]:
            conn.execute(
                """INSERT INTO ats_board_registry(
                       company_id,provider,board_key,board_url,discovered_from,confidence,
                       collector_source,collector_available,review_status,last_seen_at,
                       created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,'discovered',?,?,?)
                   ON CONFLICT(company_id,provider,board_key) DO UPDATE SET
                       board_url=excluded.board_url,
                       discovered_from=excluded.discovered_from,
                       confidence=excluded.confidence,
                       collector_source=excluded.collector_source,
                       collector_available=excluded.collector_available,
                       last_seen_at=excluded.last_seen_at,
                       review_status=CASE
                           WHEN ats_board_registry.review_status IN ('active','rejected')
                           THEN ats_board_registry.review_status
                           ELSE 'discovered' END,
                       updated_at=excluded.updated_at""",
                (
                    company_id, board["provider"], board["board_key"],
                    board["board_url"], board["discovered_from"],
                    board.get("confidence", "medium"), board.get("collector_source"),
                    int(bool(board.get("collector_available"))), timestamp,
                    timestamp, timestamp,
                ),
            )
            row = conn.execute(
                "SELECT id FROM ats_board_registry WHERE company_id=? AND provider=? AND board_key=?",
                (company_id, board["provider"], board["board_key"]),
            ).fetchone()
            if row:
                stored_ids.append(int(row[0]))
        conn.commit()

    return {
        "company_id": company_id,
        "company_name": company_name,
        "domain": domain,
        "discovery_status": result["discovery_status"],
        "pages_checked": result["pages_checked"],
        "boards_discovered": len(result["boards"]),
        "board_ids": stored_ids,
        "boards": result["boards"],
        "errors": result["errors"],
        "activation_note": "Discovery never enables a source. Review and verify each board before connecting it to a collector.",
    }


@app.post("/api/discovery/directories/last-round/import", dependencies=[Depends(require_admin)])
def import_last_round_ats_directory():
    """Import the attributed CC BY 4.0 ATS directory as unverified candidates only."""
    directory_path = ROOT / "data" / "lastroundai-ats-company-directory-2026-08.csv"
    try:
        candidates = ats_directory.load_directory(directory_path)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=500, detail=f"ATS directory could not be read ({type(exc).__name__}).") from exc
    timestamp = iso(now()) or ""
    inserted_companies = 0
    inserted_boards = 0
    updated_boards = 0
    with DB_LOCK, connect_sqlite(DB_PATH) as conn:
        for board in candidates:
            provider = board["provider"]
            slug = board["board_key"]
            company_name = board["company_name"]
            # Reuse a previously discovered board instead of creating a duplicate
            # company row with a synthetic directory domain.
            existing_any = conn.execute(
                """SELECT id,company_id FROM ats_board_registry
                   WHERE provider=? AND board_key=?
                   ORDER BY CASE review_status WHEN 'active' THEN 0 WHEN 'verified' THEN 1 ELSE 2 END,id
                   LIMIT 1""",
                (provider, slug),
            ).fetchone()
            if existing_any:
                conn.execute(
                    "UPDATE ats_board_registry SET directory_last_crawled=?,last_seen_at=?,updated_at=? WHERE id=?",
                    (board["last_crawled"], timestamp, timestamp, int(existing_any[0])),
                )
                updated_boards += 1
                continue
            domain = ats_directory.synthetic_domain(provider, slug)
            before = conn.total_changes
            conn.execute(
                """INSERT INTO employer_companies(
                       company_name,domain,website_url,careers_url,country,discovery_status,
                       pages_checked,last_discovered_at,error_count,created_at,updated_at
                   ) VALUES(?,?,?,?,NULL,'seeded_directory',0,?,0,?,?)
                   ON CONFLICT(domain) DO UPDATE SET
                       company_name=excluded.company_name,
                       website_url=excluded.website_url,
                       careers_url=excluded.careers_url,
                       discovery_status=CASE WHEN employer_companies.discovery_status IN ('scanned','boards_found')
                                             THEN employer_companies.discovery_status ELSE 'seeded_directory' END,
                       last_discovered_at=excluded.last_discovered_at,
                       updated_at=excluded.updated_at""",
                (company_name, domain, board["board_url"], board["board_url"], timestamp, timestamp, timestamp),
            )
            if conn.total_changes > before:
                inserted_companies += 1
            company = conn.execute("SELECT id FROM employer_companies WHERE domain=?", (domain,)).fetchone()
            if not company:
                continue
            existing = conn.execute(
                "SELECT id,review_status FROM ats_board_registry WHERE company_id=? AND provider=? AND board_key=?",
                (int(company[0]), provider, slug),
            ).fetchone()
            conn.execute(
                """INSERT INTO ats_board_registry(
                       company_id,provider,board_key,board_url,discovered_from,confidence,
                       collector_source,collector_available,review_status,last_seen_at,
                       created_at,updated_at,directory_last_crawled
                   ) VALUES(?,?,?,?,?,'low',?,1,'discovered',?,?,?,?)
                   ON CONFLICT(company_id,provider,board_key) DO UPDATE SET
                       board_url=excluded.board_url,
                       discovered_from=excluded.discovered_from,
                       collector_source=excluded.collector_source,
                       collector_available=1,
                       directory_last_crawled=excluded.directory_last_crawled,
                       last_seen_at=excluded.last_seen_at,
                       review_status=CASE WHEN ats_board_registry.review_status IN ('active','rejected','verified','reviewed')
                                          THEN ats_board_registry.review_status ELSE 'discovered' END,
                       updated_at=excluded.updated_at""",
                (int(company[0]), provider, slug, board["board_url"], ats_directory.DATASET_URL,
                 provider, timestamp, timestamp, timestamp, board["last_crawled"]),
            )
            if existing is None:
                inserted_boards += 1
            elif existing[1] not in {"active", "rejected", "verified", "reviewed"}:
                updated_boards += 1
        conn.commit()
    return {
        "dataset": ats_directory.DATASET_NAME,
        "snapshot": ats_directory.DATASET_SNAPSHOT,
        "license": ats_directory.DATASET_LICENSE,
        "attribution": ats_directory.DATASET_ATTRIBUTION,
        "source_url": ats_directory.DATASET_URL,
        "companies_in_snapshot": len(candidates),
        "companies_added_or_refreshed": inserted_companies,
        "boards_added": inserted_boards,
        "unverified_boards_refreshed": updated_boards,
        "review_status": "discovered",
        "activation": "none; imported candidates are not verified or scheduled",
        "coverage_limit": "Greenhouse, Lever and Ashby only; Workday, Keka and Darwinbox are not in this dataset",
    }


@app.get("/api/discovery/companies", dependencies=[Depends(require_admin)])
def list_discovered_companies(limit: int = 100):
    limit = max(1, min(int(limit), 500))
    with connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT c.id,c.company_name,c.domain,c.website_url,c.careers_url,c.country,
                      c.discovery_status,c.pages_checked,c.last_discovered_at,c.error_count,
                      COUNT(b.id) AS board_count
               FROM employer_companies c LEFT JOIN ats_board_registry b ON b.company_id=c.id
               GROUP BY c.id ORDER BY c.updated_at DESC LIMIT ?""",
            (limit,),
        ).fetchall()
    return {"companies": [dict(row) for row in rows]}


@app.get("/api/discovery/coverage-summary", dependencies=[Depends(require_admin)])
def get_discovery_coverage_summary():
    """Return registry counts by provider and review state; never imply total market coverage."""
    with connect_sqlite(DB_PATH) as conn:
        total = conn.execute("SELECT COUNT(*) FROM ats_board_registry").fetchone()[0]
        directory_seeded = conn.execute(
            "SELECT COUNT(*) FROM ats_board_registry WHERE directory_last_crawled IS NOT NULL"
        ).fetchone()[0]
        rows = conn.execute(
            """SELECT provider,review_status,COUNT(*),
                      SUM(CASE WHEN collector_available=1 THEN 1 ELSE 0 END),
                      SUM(CASE WHEN directory_last_crawled IS NOT NULL THEN 1 ELSE 0 END)
               FROM ats_board_registry GROUP BY provider,review_status ORDER BY provider,review_status"""
        ).fetchall()
    providers: dict[str, Any] = {}
    for provider, status, count, available, seeded in rows:
        entry = providers.setdefault(provider, {
            "total": 0, "collector_available": 0, "directory_seeded": 0, "by_status": {}
        })
        entry["by_status"][status] = int(count or 0)
        entry["total"] += int(count or 0)
        entry["collector_available"] += int(available or 0)
        entry["directory_seeded"] += int(seeded or 0)
    return {
        "employer_boards_known": int(total or 0),
        "directory_seed_candidates": int(directory_seeded or 0),
        "providers": providers,
        "market_coverage_percentage": None,
        "coverage_note": "Registry coverage is not total market coverage. Candidate directories are not verified boards; private and non-indexed employers may be absent.",
    }


@app.get("/api/workday/inventory-status", dependencies=[Depends(require_admin)])
def get_workday_inventory_status():
    """Explain per-board Workday inventory progress without implying full coverage."""
    config = get_config()
    configured = config.get("workday_boards", [])
    boards: list[dict[str, Any]] = []
    for board in configured if isinstance(configured, list) else []:
        if not isinstance(board, dict):
            continue
        parsed = _parse_workday_board_url(board.get("url"))
        if not parsed:
            continue
        board_key = f"{parsed['tenant']}:{parsed['site']}"
        state = _workday_get_board_poll_state(board_key)
        facet_work_remaining = bool(
            state.get("facet_queue") or state.get("active_facet_query")
        )
        if state.get("truncated_reason") and facet_work_remaining:
            status = "in_progress_incomplete"
            last_attempt = state.get("last_inventory_attempt_at")
            next_due_at = None
            if last_attempt:
                try:
                    last_dt = dt.datetime.fromisoformat(str(last_attempt).replace("Z", "+00:00"))
                    if last_dt.tzinfo is None:
                        last_dt = last_dt.replace(tzinfo=UTC)
                    next_due_at = iso(last_dt + dt.timedelta(seconds=WORKDAY_INVENTORY_PAGE_INTERVAL_SECONDS))
                except ValueError:
                    next_due_at = None
        elif state.get("truncated_reason"):
            status = "truncated"
            next_due_at = None
        elif state.get("inventory_complete"):
            status = "complete"
            last_full = state.get("last_full_inventory_at")
            next_due_at = None
            if last_full:
                try:
                    last_dt = dt.datetime.fromisoformat(str(last_full).replace("Z", "+00:00"))
                    if last_dt.tzinfo is None:
                        last_dt = last_dt.replace(tzinfo=UTC)
                    next_due_at = iso(last_dt + dt.timedelta(seconds=WORKDAY_FULL_INVENTORY_REFRESH_SECONDS))
                except ValueError:
                    next_due_at = None
        elif state.get("last_inventory_attempt_at"):
            status = "in_progress"
            try:
                last_dt = dt.datetime.fromisoformat(str(state["last_inventory_attempt_at"]).replace("Z", "+00:00"))
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=UTC)
                next_due_at = iso(last_dt + dt.timedelta(seconds=WORKDAY_INVENTORY_PAGE_INTERVAL_SECONDS))
            except ValueError:
                next_due_at = None
        else:
            status = "not_started"
            next_due_at = iso(now())
        boards.append({
            "company": str(board.get("company") or "Unknown employer"),
            "board_key": board_key,
            "url": parsed["url"],
            "status": status,
            "freshness_poll_seconds": int(config.get("poll_seconds", {}).get("workday", 120)),
            "inventory_page_interval_seconds": WORKDAY_INVENTORY_PAGE_INTERVAL_SECONDS,
            "next_inventory_offset": state.get("next_inventory_offset"),
            "reported_total": state.get("reported_total"),
            "facets_available": len(state.get("facets") or []),
            "facet_partitioned": bool(state.get("facet_partition_started")),
            "pending_facet_partitions": len(state.get("facet_queue") or []),
            "active_facet_query": bool(state.get("active_facet_query")),
            "active_applied_facets": state.get("active_facets") or {},
            "last_inventory_attempt_at": state.get("last_inventory_attempt_at"),
            "last_full_inventory_at": state.get("last_full_inventory_at"),
            "next_inventory_due_at": next_due_at,
            "truncated_reason": state.get("truncated_reason"),
            "inventory_complete": bool(state.get("inventory_complete")),
        })
    return {
        "boards_configured": len(boards),
        "boards": boards,
        "freshness_poll_note": "The first page is polled on the source cadence. At most one extra inventory page per board is requested every 15 minutes.",
        "coverage_note": "Queries reporting the 2,000-result cap are subdivided using available jobFamilyGroup, timeType, locations and workerSubType facets. Any leaf that cannot be safely subdivided remains explicitly incomplete.",
    }


@app.get("/api/discovery/scheduler/status", dependencies=[Depends(require_admin)])
def board_scheduler_status():
    """Expose persistent per-board due times and shared host budgets to admins."""
    config = get_config()
    snapshot = board_scheduler.status(str(DB_PATH))
    by_key = {(row["source"], row["board_key"]): row for row in snapshot["boards"]}
    source_enabled = config["source_enabled"]
    boards = []
    for board in board_scheduler.configured_boards(config, include_paused=True):
        source, key = board["source"], board["board_key"]
        boards.append({
            **by_key.get((source, key), {}),
            "source": source,
            "board_key": key,
            "company_name": board["company_name"],
            "enabled": board["enabled"],
            "is_active": bool(source_enabled.get(source) and board["enabled"]),
            "poll_interval_seconds": board["poll_interval_seconds"],
            "poll_override_seconds": config["poll_seconds"].get(f"{source}/{key}"),
        })
    return {**snapshot, "configured_boards": boards, "source_enabled": source_enabled}


@app.patch("/api/discovery/scheduler/settings", dependencies=[Depends(require_admin)])
def update_scheduler_settings(payload: dict[str, Any]):
    source = payload.get("source")
    key = payload.get("board_key")
    has_enabled = "enabled" in payload
    has_interval = "poll_seconds" in payload
    enabled = payload.get("enabled")
    interval = payload.get("poll_seconds")
    if not isinstance(source, str) or source not in COLLECTORS:
        raise HTTPException(status_code=422, detail="Unknown source.")
    if has_enabled and type(enabled) is not bool:
        raise HTTPException(status_code=422, detail="Enabled must be a boolean.")
    if key is None and (not has_enabled or has_interval):
        raise HTTPException(status_code=422, detail="A platform change requires an enabled setting.")
    if key is not None and (not isinstance(key, str) or not key or not (has_enabled or has_interval)):
        raise HTTPException(status_code=422, detail="A board change requires a board key and a setting.")
    if interval is not None and (type(interval) is not int or not 60 <= interval <= 86400):
        raise HTTPException(status_code=422, detail="Board poll interval must be 60–86400 seconds or null.")

    with config_lock:
        config = get_config()
        if key is None:
            config["source_enabled"][source] = enabled
        else:
            known = board_scheduler.configured_boards(config, include_paused=True)
            if not any(board["source"] == source and board["board_key"] == key for board in known):
                raise HTTPException(status_code=404, detail="Configured board was not found.")
            qualified = f"{source}/{key}"
            if has_enabled:
                paused = set(config.get("paused_boards", []))
                if enabled:
                    paused.discard(qualified)
                else:
                    paused.add(qualified)
                config["paused_boards"] = sorted(paused)
            if has_interval:
                if interval is None:
                    config["poll_seconds"].pop(qualified, None)
                else:
                    config["poll_seconds"][qualified] = interval
        save_config(config)
    return board_scheduler_status()


@app.get("/api/discovery/boards", dependencies=[Depends(require_admin)])
def list_discovered_boards(status: str | None = None, limit: int = 250):
    limit = max(1, min(int(limit), 1000))
    query = """SELECT b.id,b.company_id,c.company_name,c.domain,b.provider,b.board_key,
                      b.board_url,b.discovered_from,b.confidence,b.collector_source,
                      b.collector_available,b.review_status,b.baseline_pending,b.last_verified_at,
                      b.last_seen_at,b.last_error_type,b.directory_last_crawled
               FROM ats_board_registry b JOIN employer_companies c ON c.id=b.company_id"""
    values: list[Any] = []
    if status:
        if status not in {"discovered", "reviewed", "verified", "rejected", "active"}:
            raise HTTPException(status_code=422, detail="Unsupported board review status.")
        query += " WHERE b.review_status=?"
        values.append(status)
    query += " ORDER BY b.last_seen_at DESC,b.id DESC LIMIT ?"
    values.append(limit)
    with connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(query, values).fetchall()
    return {"boards": [dict(row) for row in rows]}


@app.post("/api/discovery/boards/add-url", dependencies=[Depends(require_admin)])
def add_employer_board_url(payload: dict[str, Any]):
    """Register, verify and enable a supported public employer board from one URL."""
    raw_url = payload.get("url")
    if not isinstance(raw_url, str) or not raw_url.strip() or len(raw_url) > 2048:
        raise HTTPException(status_code=422, detail="Paste one public HTTPS careers URL.")
    try:
        parsed = urlsplit(raw_url.strip())
        clean_url = parsed._replace(query="", fragment="").geturl()
        detected = board_discovery.detect_ats_board(raw_url.strip())
        if not detected and not ({"domain", "country"} & set(parse_qs(parsed.query))):
            detected = board_discovery.detect_ats_board(clean_url)
        if not detected or not detected.get("collector_available"):
            raise ValueError("This career URL is not a supported employer board yet.")
        provider = str(detected["provider"])
        if provider in public_job_boards.LABELS:
            board_url = str(detected["board_url"])
        else:
            board_url = _normalise_global_ats_candidate_url(clean_url)["board_url"]
        board_url = board_discovery._public_https_url(board_url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    key = str(detected["board_key"])
    label = key.split(":", 1)[0].split(".", 1)[0]
    company = re.sub(r"(?<=[a-z])(?=[A-Z])|[-_]", " ", label).strip().title() or provider.title()
    if provider == "eightfold" and key == "paypal.eightfold.ai":
        company = "PayPal"
    timestamp = iso(now())
    with DB_LOCK, connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        existing = conn.execute(
            """SELECT b.id,b.review_status,c.company_name FROM ats_board_registry b
               JOIN employer_companies c ON c.id=b.company_id
               WHERE b.provider=? AND lower(b.board_key)=lower(?) ORDER BY b.id LIMIT 1""",
            (provider, key),
        ).fetchone()
        if existing:
            board_id = int(existing["id"])
            company = str(existing["company_name"])
            if existing["review_status"] == "active":
                return {"board_id": board_id, "company_name": company, "provider": provider,
                        "board_url": board_url, "review_status": "active"}
        else:
            domain = f"manual-board:{provider}:{key.lower()}"
            conn.execute(
                """INSERT INTO employer_companies(
                       company_name,domain,website_url,careers_url,country,discovery_status,
                       pages_checked,last_discovered_at,error_count,created_at,updated_at
                   ) VALUES(?,?,?,?,NULL,'boards_found',0,?,0,?,?)""",
                (company, domain, board_url, board_url, timestamp, timestamp, timestamp),
            )
            company_id = conn.execute("SELECT id FROM employer_companies WHERE domain=?", (domain,)).fetchone()[0]
            cursor = conn.execute(
                """INSERT INTO ats_board_registry(
                       company_id,provider,board_key,board_url,discovered_from,confidence,
                       collector_source,collector_available,review_status,last_seen_at,created_at,updated_at
                   ) VALUES(?,?,?,?,?,'high',?,1,'discovered',?,?,?)""",
                (company_id, provider, key, board_url, clean_url,
                 detected["collector_source"], timestamp, timestamp, timestamp),
            )
            board_id = int(cursor.lastrowid)
        conn.commit()
    verify_discovered_board(board_id)
    activated = activate_discovered_board(board_id)
    return {"board_id": board_id, "company_name": company, "provider": provider,
            "board_url": board_url, "review_status": activated["review_status"]}


@app.post("/api/discovery/boards/{board_id}/verify", dependencies=[Depends(require_admin)])
def verify_discovered_board(board_id: int):
    """Probe a known public ATS endpoint; verification never enables polling."""
    with connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """SELECT id,provider,board_key,board_url,collector_available
               FROM ats_board_registry WHERE id=?""", (board_id,)
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Discovered board was not found.")
    candidate = dict(row)
    if not candidate["collector_available"]:
        raise HTTPException(status_code=409, detail="This ATS has been discovered but its V2 collector is not implemented yet.")
    try:
        result = board_discovery.probe_public_board(candidate)
    except (ValueError, requests.RequestException) as exc:
        error_type = type(exc).__name__
        with DB_LOCK, connect_sqlite(DB_PATH) as conn:
            conn.execute(
                "UPDATE ats_board_registry SET last_error_type=?,updated_at=? WHERE id=?",
                (error_type, iso(now()), board_id),
            )
            conn.commit()
        raise HTTPException(
            status_code=502,
            detail=f"Public {candidate['provider']} board verification failed ({error_type}).",
        ) from exc
    timestamp = iso(now())
    with DB_LOCK, connect_sqlite(DB_PATH) as conn:
        conn.execute(
            """UPDATE ats_board_registry
               SET review_status='verified',last_verified_at=?,last_seen_at=?,
                   last_error_type=NULL,updated_at=? WHERE id=?""",
            (timestamp, timestamp, timestamp, board_id),
        )
        conn.commit()
    return {"board_id": board_id, **result, "scheduler_enabled": False}


@app.post("/api/discovery/boards/{board_id}/review", dependencies=[Depends(require_admin)])
def review_discovered_board(board_id: int, payload: dict[str, Any]):
    status = str(payload.get("status") or "").strip().lower()
    if status not in {"reviewed", "rejected"}:
        raise HTTPException(status_code=422, detail="status must be 'reviewed' or 'rejected'.")
    with DB_LOCK, connect_sqlite(DB_PATH) as conn:
        cursor = conn.execute(
            "UPDATE ats_board_registry SET review_status=?,updated_at=? WHERE id=? AND review_status!='active'",
            (status, iso(now()), board_id),
        )
        if cursor.rowcount == 0:
            existing = conn.execute("SELECT review_status FROM ats_board_registry WHERE id=?", (board_id,)).fetchone()
            if not existing:
                raise HTTPException(status_code=404, detail="Discovered board was not found.")
            if existing[0] == "active":
                raise HTTPException(status_code=409, detail="Active boards cannot be changed through discovery review.")
        conn.commit()
    return {"board_id": board_id, "review_status": status}


@app.post("/api/discovery/boards/{board_id}/activate", dependencies=[Depends(require_admin)])
def activate_discovered_board(board_id: int):
    """Attach a verified board to its collector and enable that source.

    The first successful poll is marked as historical baseline so an existing
    vacancy archive does not trigger a backfill alert burst.
    """
    with connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """SELECT b.id,b.provider,b.board_key,b.board_url,b.collector_source,
                      b.collector_available,b.review_status,c.company_name
               FROM ats_board_registry b JOIN employer_companies c ON c.id=b.company_id
               WHERE b.id=?""", (board_id,)
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Discovered board was not found.")
    board = dict(row)
    if board["review_status"] != "verified":
        raise HTTPException(status_code=409, detail="Verify this public board endpoint before activation.")
    if not board["collector_available"] or not board["collector_source"]:
        raise HTTPException(status_code=409, detail="This ATS has been discovered but no supported V2 collector is available.")

    source = str(board["collector_source"])
    provider = str(board["provider"])
    key = str(board["board_key"])
    company = str(board["company_name"])
    registry_entry: dict[str, Any]
    config_key: str
    if provider == "workday":
        config_key = "workday_boards"
        registry_entry = {"url": board["board_url"], "company": company}
    elif provider == "greenhouse":
        config_key = "greenhouse_boards"
        registry_entry = {"token": key, "company": company}
    elif provider == "ashby":
        config_key = "ashby_boards"
        registry_entry = {"board": key, "company": company}
    elif provider == "recruitee":
        config_key = "recruitee_boards"
        registry_entry = {"board": key, "company": company}
    elif provider == "lever":
        config_key = "lever_boards"
        registry_entry = {
            "site": key, "company": company,
            "instance": "eu" if ".eu." in (urlsplit(board["board_url"]).hostname or "") else "global",
        }
    elif provider == "smartrecruiters":
        config_key = "smartrecruiters_boards"
        registry_entry = {"company_identifier": key, "company": company}
    elif provider == "workable":
        config_key = "workable_boards"
        registry_entry = {"account": key, "company": company}
    elif provider == "keka":
        config_key = "keka_boards"
        registry_entry = {"careers_url": board["board_url"], "company": company}
    elif provider == "darwinbox":
        config_key = "darwinbox_boards"
        registry_entry = {"careers_url": board["board_url"], "company": company}
    elif provider in public_job_boards.LABELS:
        config_key = board_scheduler.BOARD_CONFIG_KEYS[provider]
        registry_entry = {"careers_url": board["board_url"], "company": company}
    else:
        raise HTTPException(status_code=409, detail="This board provider has no activation mapping.")

    config = get_config()
    current_entries = list(config.get(config_key) or [])

    def same_configured_board(item: Any) -> bool:
        if not isinstance(item, dict):
            return False
        if provider == "greenhouse":
            return str(item.get("token") or "").strip().lower() == key.lower()
        if provider in {"ashby", "recruitee"}:
            return str(item.get("board") or "").strip().lower() == key.lower()
        if provider == "lever":
            item_instance = str(item.get("instance") or "global").strip().lower()
            expected_instance = "eu" if ".eu." in (urlsplit(board["board_url"]).hostname or "") else "global"
            return str(item.get("site") or "").strip().lower() == key.lower() and item_instance == expected_instance
        if provider == "smartrecruiters":
            value = item.get("company_identifier") or item.get("identifier")
            return isinstance(value, str) and value.strip().lower() == key.lower()
        if provider == "workable":
            value = item.get("account") or item.get("subdomain")
            return isinstance(value, str) and value.strip().lower() == key.lower()
        if provider == "workday":
            parsed = _parse_workday_board_url(item.get("url"))
            return bool(parsed and f"{parsed['tenant']}:{parsed['site']}".lower() == key.lower())
        if provider in {"keka", "darwinbox", *public_job_boards.LABELS}:
            value = item.get("careers_url") or item.get("url")
            detected = board_discovery.detect_ats_board(value) if isinstance(value, str) else None
            return bool(detected and detected.get("provider") == provider and str(detected.get("board_key", "")).lower() == key.lower())
        return False

    existing = next((
        item for item in current_entries
        if isinstance(item, dict) and str(item.get("registry_id") or "") == str(board_id)
    ), None)
    if existing is None:
        existing = next((item for item in current_entries if same_configured_board(item)), None)
        if existing is not None:
            linked_id = existing.get("registry_id")
            if linked_id not in (None, "", board_id, str(board_id)):
                raise HTTPException(status_code=409, detail="This board is already linked to a different registry entry.")
            existing["registry_id"] = board_id
    if existing is None:
        registry_entry["registry_id"] = board_id
        current_entries.append(registry_entry)
    config[config_key] = current_entries
    config.setdefault("source_enabled", {})[source] = True
    try:
        saved = save_config(config)
    except HTTPException:
        raise
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"Board configuration could not be activated: {type(exc).__name__}.") from exc

    timestamp = iso(now())
    with DB_LOCK, connect_sqlite(DB_PATH) as conn:
        conn.execute(
            """UPDATE ats_board_registry
               SET review_status='active',baseline_pending=1,last_verified_at=COALESCE(last_verified_at,?),
                   last_seen_at=?,last_error_type=NULL,updated_at=? WHERE id=?""",
            (timestamp, timestamp, timestamp, board_id),
        )
        conn.commit()
    board_scheduler.sync_config(str(DB_PATH), saved)
    refresh_job_evaluations(saved)
    refresh_notification_decisions(saved)
    refresh_configured_user_evaluations()
    interval = int(saved.get("poll_seconds", {}).get(source, 120))
    return {
        "board_id": board_id, "provider": provider, "collector_source": source,
        "review_status": "active", "source_enabled": True,
        "poll_interval_seconds": interval, "baseline_pending": True,
        "first_poll_note": "Existing board inventory will be ingested silently once before fresh-job alerts are eligible.",
    }


@app.post("/api/discovery/boards/{board_id}/deactivate", dependencies=[Depends(require_admin)])
def deactivate_discovered_board(board_id: int):
    """Remove one active employer board without disabling its provider peers."""
    with connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id,provider,collector_source,review_status FROM ats_board_registry WHERE id=?",
            (board_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Discovered board was not found.")
    board = dict(row)
    if board["review_status"] != "active":
        raise HTTPException(status_code=409, detail="Only an active board can be disabled.")

    source = str(board["collector_source"] or "")
    config_key = board_scheduler.BOARD_CONFIG_KEYS.get(str(board["provider"]))
    if not source or not config_key:
        raise HTTPException(status_code=409, detail="This board has no supported collector configuration.")
    if source_state.get(source, {}).get("running"):
        raise HTTPException(status_code=409, detail="This provider is polling now. Retry after the current poll completes.")

    config = get_config()
    entries = list(config.get(config_key) or [])
    remaining = [
        item for item in entries
        if not (isinstance(item, dict) and str(item.get("registry_id") or "") == str(board_id))
    ]
    if len(remaining) == len(entries):
        raise HTTPException(status_code=409, detail="Board is not linked to its provider allowlist; configuration was not changed.")

    config[config_key] = remaining
    if not remaining:
        config.setdefault("source_enabled", {})[source] = False
    try:
        saved = save_config(config)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"Board configuration could not be updated: {type(exc).__name__}.") from exc

    timestamp = iso(now())
    with DB_LOCK, connect_sqlite(DB_PATH) as conn:
        conn.execute(
            "UPDATE ats_board_registry SET review_status='verified',baseline_pending=0,updated_at=? WHERE id=?",
            (timestamp, board_id),
        )
        conn.commit()
    board_scheduler.sync_config(str(DB_PATH), saved)
    return {
        "board_id": board_id,
        "review_status": "verified",
        "source": source,
        "source_enabled": bool(saved.get("source_enabled", {}).get(source)),
        "remaining_boards": len(remaining),
        "takes_effect_next_poll": True,
    }


@app.get("/api/theirstack-api/status", dependencies=[Depends(require_admin)])
def theirstack_api_status():
    """Return safe poller and local-credit status without exposing the bearer key."""
    config = get_config()
    current = dt.datetime.now(UTC)
    period_start = _theirstack_api_period_start(current)
    today_start = current.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    with connect_sqlite(DB_PATH) as conn:
        usage = conn.execute(
            """SELECT
                 COALESCE(SUM(CASE WHEN period_start=? AND status IN ('reserved','unknown','complete_unverified','complete')
                                   THEN CASE WHEN status IN ('reserved','unknown','complete_unverified')
                                             THEN reserved_credits ELSE COALESCE(charged_credits,0) END ELSE 0 END),0),
                 COALESCE(SUM(CASE WHEN created_at>=? AND status IN ('reserved','unknown','complete_unverified','complete')
                                   THEN CASE WHEN status IN ('reserved','unknown','complete_unverified')
                                             THEN reserved_credits ELSE COALESCE(charged_credits,0) END ELSE 0 END),0),
                 SUM(CASE WHEN period_start=? AND status IN ('unknown','complete_unverified') THEN 1 ELSE 0 END),
                 COUNT(*),MAX(created_at)
               FROM theirstack_api_usage_ledger""",
            (period_start, today_start, period_start),
        ).fetchone()
        latest = conn.execute(
            """SELECT provider_remaining FROM theirstack_api_usage_ledger
               WHERE provider_remaining IS NOT NULL ORDER BY id DESC LIMIT 1"""
        ).fetchone()
        pending = conn.execute(
            "SELECT COUNT(*) FROM theirstack_api_job_queue WHERE status='pending'"
        ).fetchone()
    monthly_used = int(usage[0] or 0)
    daily_used = int(usage[1] or 0)
    return {
        "api_key_configured": theirstack_api.api_key_configured(),
        "source_enabled": bool(config.get("source_enabled", {}).get("theirstack_api", False)),
        "poll_seconds": int(config.get("poll_seconds", {}).get("theirstack_api", 900)),
        "budget": {
            "monthly_hard_cap": THEIRSTACK_API_MAX_MONTHLY_CREDITS,
            "daily_hard_cap": THEIRSTACK_API_MAX_DAILY_CREDITS,
            "max_request_credits": THEIRSTACK_API_MAX_REQUEST_CREDITS,
            "free_monthly_allowance": 350,
            "reserved_for_other_workspace_use": 150,
            "locally_counted_period_credits": monthly_used,
            "locally_counted_today_credits": daily_used,
            "remaining_local_monthly_credits": max(0, THEIRSTACK_API_MAX_MONTHLY_CREDITS - monthly_used),
            "remaining_local_daily_credits": max(0, THEIRSTACK_API_MAX_DAILY_CREDITS - daily_used),
            "uncertain_requests": int(usage[2] or 0),
            "ledger_rows": int(usage[3] or 0),
            "last_request_at": usage[4],
            "last_provider_credits_remaining": int(latest[0]) if latest and latest[0] is not None else None,
            "pending_jobs": int(pending[0] or 0) if pending else 0,
        },
        "note": "Hourly dev-only backup polling. Each returned job costs one TheirStack credit; webhook/API usage outside this app is not counted in the local ledger.",
    }


@app.get("/api/brightdata-linkedin/status", dependencies=[Depends(require_admin)])
def brightdata_linkedin_status():
    """Return safe Bright Data dev-poller status without exposing its API key."""
    config = get_config()
    current = dt.datetime.now(UTC)
    period_start = _brightdata_period_start(current)
    today_start = current.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    with connect_sqlite(DB_PATH) as conn:
        usage = conn.execute(
            """SELECT
                 COALESCE(SUM(CASE WHEN period_start=? AND status IN ('reserved','running','unknown','complete')
                   THEN CASE WHEN status IN ('reserved','running','unknown') THEN reserved_records ELSE COALESCE(charged_records,0) END ELSE 0 END),0),
                 COALESCE(SUM(CASE WHEN created_at>=? AND status IN ('reserved','running','unknown','complete')
                   THEN CASE WHEN status IN ('reserved','running','unknown') THEN reserved_records ELSE COALESCE(charged_records,0) END ELSE 0 END),0),
                 SUM(CASE WHEN period_start=? AND status='unknown' THEN 1 ELSE 0 END),
                 COUNT(*),MAX(created_at),
                 SUM(CASE WHEN status='running' THEN 1 ELSE 0 END)
               FROM brightdata_linkedin_usage_ledger""",
            (period_start, today_start, period_start),
        ).fetchone()
        pending = conn.execute(
            "SELECT COUNT(*) FROM brightdata_linkedin_job_queue WHERE status='pending'"
        ).fetchone()
    monthly_used, daily_used = int(usage[0] or 0), int(usage[1] or 0)
    return {
        "api_key_configured": brightdata_linkedin.api_key_configured(),
        "source_enabled": bool(config.get("source_enabled", {}).get("brightdata_linkedin", False)),
        "poll_seconds": int(config.get("poll_seconds", {}).get("brightdata_linkedin", 300)),
        "dataset_id": brightdata_linkedin.LINKEDIN_JOBS_DATASET_ID,
        "budget": {
            "monthly_hard_cap": BRIGHTDATA_MAX_MONTHLY_RECORDS,
            "daily_hard_cap": BRIGHTDATA_MAX_DAILY_RECORDS,
            "max_records_per_snapshot": BRIGHTDATA_MAX_REQUEST_RECORDS,
            "free_monthly_allowance": 5000,
            "reserved_for_other_account_use": 0,
            "locally_counted_period_records": monthly_used,
            "locally_counted_today_records": daily_used,
            "remaining_local_monthly_records": max(0, BRIGHTDATA_MAX_MONTHLY_RECORDS - monthly_used),
            "remaining_local_daily_records": max(0, BRIGHTDATA_MAX_DAILY_RECORDS - daily_used),
            "uncertain_requests": int(usage[2] or 0),
            "ledger_rows": int(usage[3] or 0),
            "last_request_at": usage[4],
            "running_snapshots": int(usage[5] or 0),
            "pending_jobs": int(pending[0] or 0) if pending else 0,
        },
        "note": "LinkedIn backup search. New snapshots follow the configured poll interval (minimum 120 seconds), with up to six returned records per snapshot. Bright Data account usage outside this service is not included in the local ledger.",
    }


@app.get("/api/hirebase/status", dependencies=[Depends(require_admin)])
def hirebase_status():
    """Show safe Hirebase configuration and local budget state; never returns the key."""
    config = get_config()
    cutoff = iso(current_day_start_utc()) or iso(now())
    with connect_sqlite(DB_PATH) as conn:
        monthly = conn.execute(
            """SELECT COALESCE(SUM(CASE WHEN status IN ('reserved','unknown','complete_unverified')
                                        THEN reserved_jobs ELSE COALESCE(returned_jobs,0) END),0),
                      COUNT(*),MAX(created_at),MAX(period_end),MAX(included_remaining)
               FROM hirebase_usage_ledger
               WHERE period_start=(SELECT period_start FROM hirebase_usage_ledger
                                   ORDER BY created_at DESC,id DESC LIMIT 1)"""
        ).fetchone()
        daily = conn.execute(
            """SELECT COALESCE(SUM(CASE WHEN status IN ('reserved','unknown','complete_unverified')
                                        THEN reserved_jobs ELSE COALESCE(returned_jobs,0) END),0)
               FROM hirebase_usage_ledger WHERE created_at>=?""", (cutoff,)
        ).fetchone()
        providers = conn.execute(
            """SELECT provider,COALESCE(SUM(CASE WHEN status IN ('reserved','unknown','complete_unverified')
                                                  THEN reserved_jobs ELSE COALESCE(returned_jobs,0) END),0)
               FROM hirebase_usage_ledger WHERE created_at>=? GROUP BY provider""", (cutoff,)
        ).fetchall()
    local_monthly = int(monthly[0] or 0)
    return {
        "api_key_configured": hirebase.api_key_configured(),
        "source_enabled": bool(config.get("source_enabled", {}).get("hirebase", False)),
        "poll_seconds": int(config.get("poll_seconds", {}).get("hirebase", 300)),
        "budget": {
            "monthly_hard_cap": HIREBASE_MAX_MONTHLY_JOBS,
            "daily_hard_cap": HIREBASE_MAX_DAILY_JOBS,
            "per_provider_daily_cap": HIREBASE_PROVIDER_DAILY_JOBS,
            "free_plan_monthly_allowance": 500,
            "safety_buffer": 0,
            "locally_counted_period_jobs": local_monthly,
            "locally_counted_today_jobs": int(daily[0] or 0),
            "remaining_local_monthly_budget": max(0, HIREBASE_MAX_MONTHLY_JOBS - local_monthly),
            "remaining_local_daily_budget": max(0, HIREBASE_MAX_DAILY_JOBS - int(daily[0] or 0)),
            "provider_today": {str(row[0]): int(row[1] or 0) for row in providers},
            "last_query_at": monthly[2],
            "last_metered_remaining": monthly[4],
            "ledger_rows": int(monthly[1] or 0),
        },
        "note": "LinkedIn only; fallback runs when every enabled LinkedIn source path is unavailable. Usage counts include reserved/uncertain requests until reconciled.",
    }


@app.post("/api/hirebase/estimate", dependencies=[Depends(require_admin)])
def hirebase_estimate(payload: dict[str, Any]):
    """Estimate one small provider query without spending job-result credits."""
    provider = str(payload.get("provider") or "").strip().lower()
    limit = payload.get("limit", HIREBASE_PROVIDER_LIMIT)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= HIREBASE_PROVIDER_LIMIT:
        raise HTTPException(status_code=422, detail=f"limit must be between 1 and {HIREBASE_PROVIDER_LIMIT}.")
    try:
        query = hirebase.provider_query(provider, limit=limit)
        cost = hirebase.estimate(query)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except hirebase.HirebaseError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {
        "provider": provider, "estimated_job_credits": cost,
        "result_limit": limit, "estimate_costs_job_credits": 0,
        "query_scope": "public employer postings in India; global ingestion, no user profile filters",
        "search_spends_credits": True,
    }


@app.get("/api/source-status/summary", dependencies=[Depends(require_admin)])
def source_status_summary():
    """Return the reduced source summary to administrators only."""
    config = get_config()
    with connect_sqlite(DB_PATH) as conn:
        rows = conn.execute("""
            SELECT sr.source, sr.finished_at, sr.jobs_seen, sr.new_jobs
            FROM source_runs sr
            JOIN (
                SELECT source, MAX(finished_at) AS latest_finished_at
                FROM source_runs GROUP BY source
            ) latest
              ON latest.source = sr.source AND latest.latest_finished_at = sr.finished_at
            ORDER BY sr.source
        """).fetchall()
    history = {
        row[0]: {"last_run": row[1], "jobs_seen": row[2] or 0, "new_jobs": row[3] or 0}
        for row in rows
    }
    sources = []
    for source in SOURCE_NAMES:
        item = history.get(source, {})
        runtime = source_state.get(source, {})
        sources.append({
            "source": source,
            "enabled": bool(config.get("source_enabled", {}).get(source, True)),
            "last_run": item.get("last_run"),
            "jobs_seen": item.get("jobs_seen", 0),
            "new_jobs": item.get("new_jobs", 0),
            "runtime": {
                "running": bool(runtime.get("running")),
                "last_success": runtime.get("last_success"),
            },
        })
    return {"sources": sources}


@app.get("/api/source-status", dependencies=[Depends(require_admin)])
def source_status():
    config = get_config()
    cutoff = iso(now() - dt.timedelta(hours=24))
    with connect_sqlite(DB_PATH) as conn:
        latest_rows = conn.execute("""
            SELECT
                sr.source, sr.finished_at, sr.jobs_seen, sr.new_jobs, sr.error,
                sr.run_id, sr.outcome, sr.duration_seconds, sr.error_type,
                sr.http_status, sr.retry_after_seconds, sr.cooldown_seconds,
                sr.requests_attempted, sr.responses_received, sr.request_exceptions,
                sr.http_2xx, sr.http_3xx, sr.http_4xx, sr.http_5xx, sr.http_429,
                sr.retry_attempts, sr.request_duration_ms_total,
                sr.http_status_counts_json, sr.pages_attempted, sr.pages_succeeded,
                sr.pages_failed, sr.boards_attempted, sr.boards_succeeded, sr.boards_failed,
                sr.request_duration_ms_min, sr.request_duration_ms_max,
                sr.request_latency_buckets_json, sr.collector_duration_ms,
                sr.shadow_duration_ms, sr.upsert_duration_ms,
                sr.evaluation_duration_ms, sr.notification_duration_ms
            FROM source_runs sr
            JOIN (
                SELECT source, MAX(finished_at) AS latest_finished_at
                FROM source_runs
                GROUP BY source
            ) latest
              ON latest.source = sr.source
             AND latest.latest_finished_at = sr.finished_at
            ORDER BY sr.source
        """).fetchall()
        window_rows = conn.execute("""
            SELECT
                source,
                COUNT(*) AS runs,
                SUM(CASE WHEN requests_attempted IS NOT NULL THEN 1 ELSE 0 END) AS measured_runs,
                SUM(COALESCE(requests_attempted, 0)),
                SUM(COALESCE(responses_received, 0)),
                SUM(COALESCE(request_exceptions, 0)),
                SUM(COALESCE(http_2xx, 0)),
                SUM(COALESCE(http_3xx, 0)),
                SUM(COALESCE(http_4xx, 0)),
                SUM(COALESCE(http_5xx, 0)),
                SUM(COALESCE(http_429, 0)),
                SUM(COALESCE(retry_attempts, 0)),
                SUM(COALESCE(request_duration_ms_total, 0)),
                SUM(COALESCE(pages_attempted, 0)),
                SUM(COALESCE(pages_succeeded, 0)),
                SUM(COALESCE(pages_failed, 0)),
                SUM(COALESCE(boards_attempted, 0)),
                SUM(COALESCE(boards_succeeded, 0)),
                SUM(COALESCE(boards_failed, 0)),
                SUM(COALESCE(jobs_seen, 0)),
                SUM(COALESCE(new_jobs, 0)),
                SUM(CASE WHEN outcome IN ('failed', 'rate_limited') THEN 1 ELSE 0 END),
                SUM(CASE WHEN outcome IN ('partial_failed', 'partial_rate_limited') THEN 1 ELSE 0 END),
                SUM(COALESCE(collector_duration_ms, 0)),
                SUM(COALESCE(shadow_duration_ms, 0)),
                SUM(COALESCE(upsert_duration_ms, 0)),
                SUM(COALESCE(evaluation_duration_ms, 0)),
                SUM(COALESCE(notification_duration_ms, 0)),
                SUM(CASE WHEN collector_duration_ms IS NOT NULL THEN 1 ELSE 0 END)
            FROM source_runs
            WHERE finished_at >= ?
            GROUP BY source
        """, (cutoff,)).fetchall()
        status_rows = conn.execute("""
            SELECT source, http_status_counts_json
            FROM source_runs
            WHERE finished_at >= ? AND http_status_counts_json IS NOT NULL
        """, (cutoff,)).fetchall()
        try:
            naukri_feed_row = conn.execute(
                "SELECT feed_updated_at, last_observed_at, feed_age_seconds, jobs_count, snapshot_unchanged "
                "FROM source_feed_state WHERE source='naukri'"
            ).fetchone()
        except sqlite3.OperationalError:
            naukri_feed_row = None

    last_naukri_feed = None
    if naukri_feed_row:
        relay_updated_at = parse_relative(naukri_feed_row[0])
        current_feed_age = (
            max(0.0, (now() - relay_updated_at).total_seconds())
            if relay_updated_at else None
        )
        last_naukri_feed = {
            "relay_updated_at": naukri_feed_row[0],
            "last_observed_at": naukri_feed_row[1],
            "age_seconds": round(current_feed_age, 1) if current_feed_age is not None else None,
            "age_at_last_poll_seconds": round(naukri_feed_row[2], 1),
            "jobs_count": naukri_feed_row[3],
            "snapshot_unchanged": bool(naukri_feed_row[4]),
            "fresh": current_feed_age is not None and current_feed_age <= NAUKRI_RELAY_MAX_AGE_SECONDS,
            "max_age_seconds": NAUKRI_RELAY_MAX_AGE_SECONDS,
        }

    history = {}
    for row in latest_rows:
        status_counts = {}
        try:
            parsed_counts = json.loads(row[22] or "{}")
            if isinstance(parsed_counts, dict):
                status_counts = {
                    str(code): int(count)
                    for code, count in parsed_counts.items()
                    if str(code).isdigit() and isinstance(count, int) and count >= 0
                }
        except (TypeError, ValueError, json.JSONDecodeError):
            status_counts = {}
        latency_buckets = {}
        try:
            parsed_buckets = json.loads(row[31] or "{}")
            if isinstance(parsed_buckets, dict):
                latency_buckets = {
                    str(bucket): int(count)
                    for bucket, count in parsed_buckets.items()
                    if bucket in REQUEST_LATENCY_BUCKETS and isinstance(count, int) and count >= 0
                }
        except (TypeError, ValueError, json.JSONDecodeError):
            latency_buckets = {}
        metrics_measured = row[12] is not None
        history[row[0]] = {
            "last_run": row[1],
            "jobs_seen": row[2] or 0,
            "new_jobs": row[3] or 0,
            "last_error": row[4],
            "last_run_id": row[5],
            "last_run_outcome": row[6],
            "last_run_duration_seconds": row[7],
            "last_error_type": row[8],
            "last_http_status": row[9],
            "last_retry_after_seconds": row[10],
            "last_cooldown_seconds": row[11],
            "last_request_metrics": ({
                "measured": True,
                "requests_attempted": row[12] or 0,
                "responses_received": row[13] or 0,
                "request_exceptions": row[14] or 0,
                "http_2xx": row[15] or 0,
                "http_3xx": row[16] or 0,
                "http_4xx": row[17] or 0,
                "http_5xx": row[18] or 0,
                "http_429": row[19] or 0,
                "retry_attempts": row[20] or 0,
                "request_duration_ms_total": round(row[21] or 0.0, 3),
                "avg_request_duration_ms": round((row[21] or 0.0) / row[12], 2) if row[12] else None,
                "request_duration_ms_min": row[29],
                "request_duration_ms_max": row[30],
                "request_latency_buckets": latency_buckets,
                "http_status_counts": status_counts,
                "pages_attempted": row[23] or 0,
                "pages_succeeded": row[24] or 0,
                "pages_failed": row[25] or 0,
                "boards_attempted": row[26] or 0,
                "boards_succeeded": row[27] or 0,
                "boards_failed": row[28] or 0,
            } if metrics_measured else None),
            "last_phase_metrics": {
                "collector_duration_ms": row[32],
                "shadow_duration_ms": row[33],
                "upsert_duration_ms": row[34],
                "evaluation_duration_ms": row[35],
                "notification_duration_ms": row[36],
            },
        }

    windows = {}
    for row in window_rows:
        windows[row[0]] = {
            "runs": row[1] or 0,
            "measured_runs": row[2] or 0,
            "requests_attempted": row[3] or 0,
            "responses_received": row[4] or 0,
            "request_exceptions": row[5] or 0,
            "http_2xx": row[6] or 0,
            "http_3xx": row[7] or 0,
            "http_4xx": row[8] or 0,
            "http_5xx": row[9] or 0,
            "http_429": row[10] or 0,
            "retry_attempts": row[11] or 0,
            "request_duration_ms_total": round(row[12] or 0.0, 3),
            "avg_request_duration_ms": round((row[12] or 0.0) / row[3], 2) if row[3] else None,
            "pages_attempted": row[13] or 0,
            "pages_succeeded": row[14] or 0,
            "pages_failed": row[15] or 0,
            "boards_attempted": row[16] or 0,
            "boards_succeeded": row[17] or 0,
            "boards_failed": row[18] or 0,
            "jobs_seen": row[19] or 0,
            "new_jobs": row[20] or 0,
            "failed_runs": row[21] or 0,
            "partial_runs": row[22] or 0,
            "phase_duration_ms_total": {
                "collector": round(row[23] or 0.0, 3),
                "shadow": round(row[24] or 0.0, 3),
                "upsert": round(row[25] or 0.0, 3),
                "evaluation": round(row[26] or 0.0, 3),
                "notification": round(row[27] or 0.0, 3),
            },
            "phase_measured_runs": row[28] or 0,
            "phase_duration_ms_avg": {
                "collector": round((row[23] or 0.0) / row[28], 3) if row[28] else None,
                "shadow": round((row[24] or 0.0) / row[28], 3) if row[28] else None,
                "upsert": round((row[25] or 0.0) / row[28], 3) if row[28] else None,
                "evaluation": round((row[26] or 0.0) / row[28], 3) if row[28] else None,
                "notification": round((row[27] or 0.0) / row[28], 3) if row[28] else None,
            },
            "http_status_counts": {},
        }
    for source, raw_counts in status_rows:
        try:
            parsed_counts = json.loads(raw_counts or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(parsed_counts, dict):
            continue
        target = windows.setdefault(source, {
            "runs": 0, "measured_runs": 0, **{field: 0 for field in (
                "requests_attempted", "responses_received", "request_exceptions",
                "http_2xx", "http_3xx", "http_4xx", "http_5xx", "http_429",
                "retry_attempts", "request_duration_ms_total", "pages_attempted",
                "pages_succeeded", "pages_failed", "boards_attempted", "boards_succeeded",
                "boards_failed", "jobs_seen", "new_jobs", "failed_runs", "partial_runs",
            )}, "phase_duration_ms_total": {"collector": 0.0, "shadow": 0.0, "upsert": 0.0, "evaluation": 0.0, "notification": 0.0},
            "phase_measured_runs": 0,
            "phase_duration_ms_avg": {"collector": None, "shadow": None, "upsert": None, "evaluation": None, "notification": None},
            "http_status_counts": {},
        })
        for code, count in parsed_counts.items():
            if str(code).isdigit() and isinstance(count, int) and count >= 0:
                target["http_status_counts"][str(code)] = (
                    target["http_status_counts"].get(str(code), 0) + count
                )

    sources = []
    for source in SOURCE_NAMES:
        item = history.get(source, {})
        sources.append({
            "source": source,
            "enabled": bool(config.get("source_enabled", {}).get(source, True)),
            "last_run": item.get("last_run"),
            "jobs_seen": item.get("jobs_seen", 0),
            "new_jobs": item.get("new_jobs", 0),
            "last_error": item.get("last_error"),
            "last_run_id": item.get("last_run_id"),
            "last_run_outcome": item.get("last_run_outcome"),
            "last_run_duration_seconds": item.get("last_run_duration_seconds"),
            "last_error_type": item.get("last_error_type"),
            "last_http_status": item.get("last_http_status"),
            "last_retry_after_seconds": item.get("last_retry_after_seconds"),
            "last_cooldown_seconds": item.get("last_cooldown_seconds"),
            "last_request_metrics": item.get("last_request_metrics"),
            "last_phase_metrics": item.get("last_phase_metrics"),
            "last_feed": last_naukri_feed if source == "naukri" else None,
            "last_24h": windows.get(source, {
                "runs": 0, "measured_runs": 0, "requests_attempted": 0,
                "responses_received": 0, "request_exceptions": 0,
                "http_2xx": 0, "http_3xx": 0, "http_4xx": 0, "http_5xx": 0,
                "http_429": 0, "retry_attempts": 0, "request_duration_ms_total": 0.0,
                "avg_request_duration_ms": None, "pages_attempted": 0, "pages_succeeded": 0, "pages_failed": 0,
                "boards_attempted": 0, "boards_succeeded": 0, "boards_failed": 0,
                "jobs_seen": 0, "new_jobs": 0, "failed_runs": 0, "partial_runs": 0,
                "phase_duration_ms_total": {"collector": 0.0, "shadow": 0.0, "upsert": 0.0, "evaluation": 0.0, "notification": 0.0},
                "phase_measured_runs": 0,
                "phase_duration_ms_avg": {"collector": None, "shadow": None, "upsert": None, "evaluation": None, "notification": None},
                "http_status_counts": {},
            }),
            "runtime": source_state.get(source, {}),
        })

    return {"window_hours": 24, "sources": sources}


@app.get("/api/dedupe-candidates", dependencies=[Depends(require_admin)])
def dedupe_candidates(limit: int = 100):
    limit = max(1, min(limit, 500))
    with connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        source_placeholders = ",".join("?" for _ in SOURCE_NAMES)
        rows = conn.execute(f"""
            SELECT id, source, source_job_id, company, title, location, url, description
            FROM jobs
            WHERE source IN ({source_placeholders})
            ORDER BY id ASC
        """, SOURCE_NAMES).fetchall()

    by_identity: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        item = dict(row)
        identity = canonical_identity(item)
        key = (identity["company_norm"], identity["title_norm"])
        if key[0] and key[1]:
            by_identity.setdefault(key, []).append(item)

    candidates = []
    for group in by_identity.values():
        sources = {item["source"] for item in group}
        if len(sources) < 2:
            continue

        for i, left in enumerate(group):
            for right in group[i + 1:]:
                if left["source"] == right["source"]:
                    continue
                score, method = canonical_match_score(left, right)
                if score <= 0:
                    continue
                candidates.append({
                    "job_a_id": left["id"],
                    "source_a": left["source"],
                    "source_job_id_a": left["source_job_id"],
                    "title_a": left["title"],
                    "company_a": left["company"],
                    "location_a": left["location"],
                    "job_b_id": right["id"],
                    "source_b": right["source"],
                    "source_job_id_b": right["source_job_id"],
                    "title_b": right["title"],
                    "company_b": right["company"],
                    "location_b": right["location"],
                    "score": score,
                    "method": method,
                    "auto_link": auto_link_allowed(score, method),
                })

    candidates.sort(key=lambda item: (-item["score"], item["job_a_id"], item["job_b_id"]))
    return {
        "candidates": candidates[:limit],
        "jobs_considered": len(rows),
        "identity_groups": len(by_identity),
    }


@app.get("/api/opportunities")
def opportunities(
    minutes: int = 60,
    limit: int = 100,
    today_only: bool = False,
    user: dict[str, Any] = Depends(require_admin),
):
    minutes = max(1, min(minutes, 10080))
    limit = max(1, min(limit, 500))
    cutoff = iso(current_day_start_utc()) if today_only else iso(
        now() - dt.timedelta(minutes=minutes)
    )
    owner_id = int(user["id"]) if isinstance(user, dict) and user.get("id") else None
    with connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("""
            SELECT
                co.id,
                co.canonical_url,
                co.company_norm,
                co.title_norm,
                co.location_norm,
                co.first_seen_at,
                co.last_seen_at,
                co.representative_job_id,
                COUNT(j.id) AS observation_count,
                COUNT(DISTINCT j.source) AS source_count,
                GROUP_CONCAT(DISTINCT j.source) AS sources
            FROM canonical_opportunities co
            JOIN jobs j ON j.canonical_opportunity_id = co.id
            WHERE co.last_seen_at >= ?
              AND (
                j.source_owner_user_id IS NULL
                OR (? IS NOT NULL AND j.source_owner_user_id=?)
              )
            GROUP BY co.id
            ORDER BY co.last_seen_at DESC
            LIMIT ?
        """, (cutoff, owner_id, owner_id, limit)).fetchall()
    return {
        "opportunities": [dict(row) for row in rows]
    }


class ApplicationCreateRequest(BaseModel):
    job_id: int = Field(gt=0)
    applied_at: str | None = Field(default=None, max_length=64)
    status: str = "Applied"
    notes: str = Field(default="", max_length=user_applications.MAX_NOTES_LENGTH)


class ApplicationUpdateRequest(BaseModel):
    status: str | None = None
    notes: str | None = Field(default=None, max_length=user_applications.MAX_NOTES_LENGTH)


class ApplicationImportRequest(BaseModel):
    applications: list[dict[str, Any]] = Field(max_length=user_applications.MAX_IMPORT_RECORDS)


@app.get("/api/applications")
def list_user_applications(user: dict[str, Any] = Depends(require_authenticated)):
    return {"applications": user_applications.list_for_user(DB_PATH, user["id"])}


@app.post("/api/applications")
def create_user_application(
    payload: ApplicationCreateRequest,
    response: Response,
    user: dict[str, Any] = Depends(require_authenticated),
):
    try:
        application, created = user_applications.create(
            DB_PATH, user["id"], payload.job_id,
            applied_at=payload.applied_at, status=payload.status, notes=payload.notes,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    response.status_code = 201 if created else 200
    if created:
        _capture_posthog_event("application_created")
    return {"application": application, "created": created}


@app.patch("/api/applications/{application_id}")
def update_user_application(
    application_id: int,
    payload: ApplicationUpdateRequest,
    user: dict[str, Any] = Depends(require_authenticated),
):
    fields = payload.model_fields_set
    if not fields or not fields.issubset({"status", "notes"}):
        raise HTTPException(status_code=422, detail="Provide application status or notes to update.")
    try:
        application = user_applications.update(
            DB_PATH, user["id"], application_id,
            status=payload.status if "status" in fields else None,
            notes=payload.notes if "notes" in fields else None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if application is None:
        raise HTTPException(status_code=404, detail="Application record not found.")
    if "status" in fields:
        _capture_posthog_event(
            "application_status_updated", properties={"status": application["status"]}
        )
    return {"application": application}


@app.delete("/api/applications/{application_id}", status_code=204)
def delete_user_application(
    application_id: int,
    user: dict[str, Any] = Depends(require_authenticated),
):
    if not user_applications.delete(DB_PATH, user["id"], application_id):
        raise HTTPException(status_code=404, detail="Application record not found.")
    _capture_posthog_event("application_removed")
    return Response(status_code=204)


@app.post("/api/applications/import")
def import_user_applications(
    payload: ApplicationImportRequest,
    user: dict[str, Any] = Depends(require_authenticated),
):
    try:
        return user_applications.import_legacy(DB_PATH, user["id"], payload.applications)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/hiring-posts")
def get_hiring_posts(user: dict[str, Any] = Depends(require_authenticated)):
    return {"posts": hiring_posts.recent(
        DB_PATH, user_id=int(user["id"]), is_admin=user["role"] == "admin"
    )}


_WORK_MODE_LABEL = r"(fully[ -]remote|remote|hybrid|on[ -]?site|work from home|wfh)"
_WORK_MODE_LINE = re.compile(
    rf"^\s*[*#\- ]*(?:work\s+(?:arrangement|mode|model|location)|workplace(?:\s+type)?|location)"
    rf"\s*\**\s*:\s*\**\s*{_WORK_MODE_LABEL}\b",
    re.I | re.M,
)
_WORK_MODE_SENTENCE = re.compile(rf"\bthis (?:position|role|job) is (?:a )?{_WORK_MODE_LABEL}\b", re.I)
_WORK_MODE_CARD = re.compile(rf"\b{_WORK_MODE_LABEL}\b", re.I)


def _feed_location(description: str, card: str, title: str = "") -> str:
    resolved = resolve_work_location(description or "", card or "", title or "")[0]
    return " / ".join(
        label for value in split_location_values(resolved)
        if (label := location_option_label(value)) and valid_location_option(label)
    )


def _feed_location_matches(description: str, card: str, title: str, selected: str) -> int:
    locations = split_location_values(_feed_location(description or "", card or "", title or ""))
    return int(any(location_matches_filter(location, selected or "") for location in locations))


def _feed_location_matcher(selected_locations: list[str]):
    selected = tuple(value for value in selected_locations if value)

    def matches(description: str, card: str, title: str) -> int:
        explicit = extract_explicit_work_location(description or "")
        raw_locations = split_location_values(explicit or card or "")
        locations = [
            label for value in raw_locations
            if (label := location_option_label(value)) and valid_location_option(label)
        ]
        if not locations and not explicit:
            title_location = extract_title_work_location(title or "")
            locations = [
                label for value in split_location_values(title_location or "")
                if (label := location_option_label(value)) and valid_location_option(label)
            ]
        return int(any(
            location_matches_filter(job_location, selected_location)
            for job_location in locations
            for selected_location in selected
        ))

    return matches


def _feed_work_mode(description: str, details: dict | str | None, location: str) -> str:
    description = description or ""
    stated = _WORK_MODE_LINE.search(description) or _WORK_MODE_SENTENCE.search(description)
    if not isinstance(details, dict):
        details = _job_source_details({"source_details_json": details})
    workplace = str(details.get("workplace_type") or "").casefold().replace("_", " ")
    card = _WORK_MODE_CARD.fullmatch(workplace.strip()) or _WORK_MODE_CARD.search(location or "")
    mode = stated or card
    if mode:
        label = mode[1].casefold().replace("-", "").replace(" ", "")
        return label if label in {"hybrid", "onsite"} else "remote"
    return "remote" if details.get("telecommuting") is True else ""


_JOB_ROLE_CATEGORIES = (
    "Software Development", "Backend", "Frontend", "Full Stack", "Mobile",
    "Data Engineering", "Data Science & Analytics", "AI & Machine Learning",
    "DevOps & SRE", "Cloud & Platform Engineering", "QA & Test Engineering",
    "Cybersecurity", "IT Support & Systems Administration", "Network Engineering",
    "Database Administration", "Civil Engineering", "Mechanical Engineering",
    "Electrical & Electronics Engineering", "Chemical & Process Engineering",
    "Industrial & Manufacturing Engineering", "Environmental Engineering",
    "Biomedical Engineering", "Aerospace Engineering", "Automotive Engineering",
    "Robotics & Mechatronics", "Architecture & Building Design", "Solutions Architecture", "Product Management",
    "Project & Program Management", "UX/UI Design", "Graphic & Visual Design",
    "Sales & Business Development", "Marketing & Communications", "Customer Success",
    "Customer Support", "Finance & Accounting", "Business Analysis",
    "Human Resources & Recruiting", "Operations & Supply Chain",
    "Research & Laboratory Science", "Healthcare & Clinical", "Education & Teaching",
    "Legal", "Construction & Skilled Trades", "Retail & Hospitality",
    "Engineering (Unspecified)",
    # Keep the original categories enabled for saved profiles and older URLs.
    "Engineering", "Data & AI", "QA & Testing", "Security", "Product", "Design",
    "Sales", "Marketing", "Business & Finance", "Operations", "HR & Recruiting",
    "Support", "Research", "Other",
)

_LEGACY_ROLE_CATEGORY_CHILDREN = {
    "engineering": {"Engineering (Unspecified)"},
    "data & ai": {"Data Engineering", "Data Science & Analytics", "AI & Machine Learning"},
    "qa & testing": {"QA & Test Engineering"},
    "security": {"Cybersecurity"},
    "product": {"Product Management"},
    "design": {"UX/UI Design", "Graphic & Visual Design"},
    "sales": {"Sales & Business Development"},
    "marketing": {"Marketing & Communications"},
    "business & finance": {"Finance & Accounting", "Business Analysis"},
    "operations": {"Operations & Supply Chain"},
    "hr & recruiting": {"Human Resources & Recruiting"},
    "support": {"Customer Support", "IT Support & Systems Administration"},
    "research": {"Research & Laboratory Science"},
}
_LEGACY_JOB_ROLE_CATEGORIES = frozenset({
    "engineering", "data & ai", "qa & testing", "security", "product", "design",
    "sales", "marketing", "business & finance", "operations", "hr & recruiting",
    "support", "research",
})

_ROLE_TITLE_RULES = (
    ("Full Stack", r"\b(full[ -]?stack|fullstack)\b"),
    ("Frontend", r"\b(front[ -]?end|ui engineer|web ui)\b"),
    ("Backend", r"\b(back[ -]?end|server[ -]?side)\b"),
    ("Mobile", r"\b(mobile (?:app(?:lication)? )?(?:developer|engineer)|android (?:developer|engineer)|ios (?:developer|engineer)|react native (?:developer|engineer))\b"),
    ("Data Engineering", r"\b(data engineer|data platform engineer|etl developer)\b"),
    ("AI & Machine Learning", r"\b(machine learning|\bml engineer|artificial intelligence|ai engineer|deep learning|nlp engineer)\b"),
    ("Data Science & Analytics", r"\b(data scientist|analytics engineer|data analyst|business intelligence analyst|bi analyst)\b"),
    ("Cloud & Platform Engineering", r"\b(cloud engineer|cloud architect|platform engineer|cloud support engineer)\b"),
    ("DevOps & SRE", r"\b(devops|site reliability|\bsre\b|release engineer|build and release engineer)\b"),
    ("QA & Test Engineering", r"\b(qa engineer|qa analyst|software quality engineer|quality assurance|test engineer|software tester|test automation|automation test)\b"),
    ("Cybersecurity", r"\b(cyber ?security|information security|\binfosec\b|penetration tester|security analyst|security engineer)\b"),
    ("Database Administration", r"\b(database administrator|database engineer|database developer|\bdba\b)\b"),
    ("Network Engineering", r"\b(network engineer|network architect|network administrator)\b"),
    ("IT Support & Systems Administration", r"\b(it support|technical support engineer|support engineer|systems administrator|system administrator|help ?desk|service desk|desktop support)\b"),
    ("Civil Engineering", r"\b(civil engineer|structural engineer|transportation engineer|geotechnical engineer|construction engineer)\b"),
    ("Mechanical Engineering", r"\b(mechanical engineer|hvac engineer|thermal engineer|manufacturing design engineer)\b"),
    ("Electrical & Electronics Engineering", r"\b(electrical engineer|electronics engineer|electrical design engineer|power systems engineer|hardware engineer)\b"),
    ("Chemical & Process Engineering", r"\b(chemical engineer|chemical process engineer|process safety engineer)\b"),
    ("Industrial & Manufacturing Engineering", r"\b(industrial engineer|manufacturing engineer|production engineer)\b"),
    ("Environmental Engineering", r"\b(environmental engineer|water resources engineer|sustainability engineer)\b"),
    ("Biomedical Engineering", r"\b(biomedical engineer|biomedical engineering|medical device engineer|clinical engineer)\b"),
    ("Aerospace Engineering", r"\b(aerospace engineer|aeronautical engineer|aviation engineer|propulsion engineer)\b"),
    ("Automotive Engineering", r"\b(automotive engineer|vehicle systems engineer|ev powertrain engineer)\b"),
    ("Robotics & Mechatronics", r"\b(robotics engineer|roboticist|mechatronics engineer|controls engineer)\b"),
    ("Solutions Architecture", r"\b(solution architect|solutions architect|enterprise architect|software architect)\b"),
    ("Architecture & Building Design", r"\b(architect|architectural designer|building designer)\b"),
    ("Software Development", r"\b(software engineer|software developer|application developer|application engineer|programmer|web developer)\b"),
    ("Product Management", r"\b(product manager|product owner|product management)\b"),
    ("Project & Program Management", r"\b(project manager|program manager|programme manager|project coordinator|program coordinator)\b"),
    ("UX/UI Design", r"\b(ux designer|ui designer|ux researcher|product designer|interaction designer|user experience designer)\b"),
    ("Graphic & Visual Design", r"\b(graphic designer|visual designer|brand designer|motion designer)\b"),
    ("Finance & Accounting", r"\b(accountant|accounting|financial analyst|finance analyst|auditor|bookkeeper|payroll specialist|tax analyst)\b"),
    ("Business Analysis", r"\b(business analyst|business systems analyst|requirements analyst|process analyst)\b"),
    ("Sales & Business Development", r"\b(sales|account executive|business development|presales|pre[ -]?sales)\b"),
    ("Marketing & Communications", r"\b(marketing|communications|public relations|\bpr manager|growth marketer|content strategist|seo specialist)\b"),
    ("Customer Success", r"\b(customer success|client success|implementation specialist|customer onboarding)\b"),
    ("Customer Support", r"\b(customer support(?: engineer)?|customer service|customer care|support representative|call center)\b"),
    ("Human Resources & Recruiting", r"\b(recruiter|talent acquisition|human resources|hr manager|hr business partner|people operations|people partner)\b"),
    ("Operations & Supply Chain", r"\b(operations|supply chain|logistics|procurement|inventory|warehouse manager)\b"),
    ("Research & Laboratory Science", r"\b(research scientist|research associate|laboratory scientist|lab technician|researcher|laboratory researcher)\b"),
    ("Healthcare & Clinical", r"\b(nurse|physician|doctor|clinician|clinical coordinator|medical assistant|pharmacist|therapist)\b"),
    ("Education & Teaching", r"\b(teacher|educator|instructor|lecturer|professor|tutor|curriculum developer)\b"),
    ("Legal", r"\b(attorney|lawyer|legal counsel|paralegal|legal assistant|solicitor)\b"),
    ("Construction & Skilled Trades", r"\b(electrician|plumber|carpenter|welder|machinist|equipment operator|construction worker|site supervisor)\b"),
    ("Retail & Hospitality", r"\b(retail associate|store manager|hospitality|hotel|restaurant|chef|server|guest services)\b"),
)

_ROLE_DESCRIPTION_EVIDENCE = {
    "Software Development": ((3, r"software (?:development|engineering)|application development|microservices"), (2, r"rest api|web application|backend services|frontend application"), (2, r"python|java|javascript|typescript|c\+\+|php|ruby|golang|rust"), (2, r"react|angular|vue|node\.js|django|spring boot|fastapi|\.net")),
    "Backend": ((3, r"server[- ]side|backend services|api development|distributed systems"), (2, r"database schema|microservices|rest api|graphql")),
    "Frontend": ((3, r"frontend application|user interface development|web ui"), (2, r"react|angular|vue\.js|css|html|accessibility")),
    "Full Stack": ((4, r"full[- ]stack|end[- ]to[- ]end web application"),),
    "Mobile": ((4, r"ios and android|mobile application development|mobile app development"), (2, r"swift|kotlin|react native|flutter")),
    "Data Engineering": ((4, r"data pipeline|etl/elt|data warehouse|lakehouse"), (2, r"apache spark|airflow|dbt|kafka")),
    "Data Science & Analytics": ((4, r"statistical modeling|business intelligence|data visualization|predictive analytics"), (2, r"tableau|power bi|look(er)?|sql|experimentation")),
    "AI & Machine Learning": ((4, r"machine learning|deep learning|large language model|neural network"), (3, r"pytorch|tensorflow|computer vision|natural language processing")),
    "Cloud & Platform Engineering": ((4, r"cloud architecture|cloud infrastructure|cloud migration"), (2, r"aws|azure|google cloud|terraform|kubernetes")),
    "DevOps & SRE": ((4, r"site reliability|infrastructure as code|continuous integration|continuous delivery|ci/cd|observability"), (2, r"kubernetes|terraform|on[- ]call|deployment automation")),
    "QA & Test Engineering": ((4, r"test automation|automated testing|quality assurance|software testing"), (2, r"selenium|playwright|cypress|pytest|junit")),
    "Cybersecurity": ((4, r"penetration testing|security operations|threat detection|incident response|siem"), (2, r"vulnerability management|identity and access management|iam|security controls")),
    "IT Support & Systems Administration": ((4, r"help desk|service desk|desktop support|end-user support|active directory"), (2, r"troubleshooting|ticketing system|endpoint management|it support")),
    "Network Engineering": ((4, r"network architecture|routing and switching|network security|wireless network"), (2, r"tcp/ip|dns|firewall|cisco|network monitoring")),
    "Database Administration": ((4, r"database administration|database performance tuning|database backup and recovery"), (2, r"oracle database|postgresql|sql server|database replication")),
    "Civil Engineering": ((4, r"structural design|civil infrastructure|site engineering|transportation engineering"), (2, r"autocad civil 3d|surveying|concrete|geotechnical|revit")),
    "Mechanical Engineering": ((4, r"mechanical design|hvac systems|thermal systems|product mechanical design"), (3, r"solidworks|gd&t|thermodynamics|cad")),
    "Electrical & Electronics Engineering": ((4, r"circuit design|power systems|electrical design|pcb design"), (2, r"plc|scada|electronics|embedded hardware")),
    "Chemical & Process Engineering": ((4, r"chemical process|process engineering|process plant|mass transfer|distillation"), (2, r"process safety|chemical production|reaction engineering")),
    "Industrial & Manufacturing Engineering": ((4, r"lean manufacturing|manufacturing process|production line|six sigma"), (2, r"continuous improvement|factory operations|quality systems")),
    "Environmental Engineering": ((4, r"environmental impact|environmental remediation|water treatment|wastewater"), (2, r"sustainability|environmental compliance|air quality")),
    "Biomedical Engineering": ((4, r"medical device|biomedical|clinical engineering|biomaterials"), (2, r"medical equipment|device validation|biomechanics")),
    "Aerospace Engineering": ((4, r"aerospace|aerodynamics|aircraft design|propulsion systems"), (2, r"flight systems|avionics|spacecraft")),
    "Automotive Engineering": ((4, r"automotive|vehicle systems|ev powertrain|automotive electronics"), (2, r"vehicle design|battery systems|automotive manufacturing")),
    "Robotics & Mechatronics": ((4, r"robotics|mechatronics|robotic systems|motion control"), (2, r"ros|control systems|autonomous systems")),
    "Architecture & Building Design": ((4, r"building design|architectural design|building plans|revit architecture"), (2, r"bim|autocad|building codes|construction documents")),
    "Solutions Architecture": ((4, r"solution architecture|enterprise architecture|technical architecture"), (2, r"system integration|architecture diagrams|cloud architecture|technical design")),
    "Product Management": ((4, r"product roadmap|product strategy|product requirements|product backlog"), (2, r"prioritization|user stories|market research|product launch")),
    "Project & Program Management": ((4, r"project plan|program delivery|project schedule|project budget"), (2, r"pmp|risk register|cross-functional delivery|stakeholder management")),
    "UX/UI Design": ((4, r"user research|usability testing|interaction design|user experience"), (2, r"wireframes|prototypes|figma|design systems")),
    "Graphic & Visual Design": ((4, r"brand identity|visual communication|graphic design|marketing collateral"), (2, r"adobe creative suite|illustration|typography|motion graphics")),
    "Sales & Business Development": ((4, r"sales quota|sales pipeline|new business development|prospecting"), (2, r"crm|account executive|revenue growth|lead generation")),
    "Marketing & Communications": ((4, r"demand generation|marketing campaigns|content strategy|public relations"), (2, r"seo|sem|social media|brand awareness|communications")),
    "Customer Success": ((4, r"customer onboarding|customer adoption|renewals|churn reduction"), (2, r"customer health|account retention|customer success")),
    "Customer Support": ((4, r"customer inquiries|customer complaints|support tickets|customer service"), (2, r"zendesk|troubleshooting|case resolution|service level")),
    "Finance & Accounting": ((4, r"financial reporting|general ledger|accounts payable|accounts receivable|gaap"), (2, r"budgeting|forecasting|reconciliation|tax compliance")),
    "Business Analysis": ((4, r"business requirements|requirements gathering|process mapping|business process analysis"), (2, r"use cases|user stories|stakeholder interviews|functional specifications")),
    "Human Resources & Recruiting": ((4, r"talent acquisition|employee relations|recruitment process|workforce planning"), (2, r"applicant tracking system|ats|human resources|onboarding employees")),
    "Operations & Supply Chain": ((4, r"supply chain|inventory management|logistics operations|procurement"), (2, r"warehouse|vendor management|demand planning|distribution")),
    "Research & Laboratory Science": ((4, r"laboratory research|experimental design|scientific research|peer-reviewed publications"), (2, r"laboratory|research methods|sample analysis|scientific experiments")),
    "Healthcare & Clinical": ((4, r"patient care|clinical practice|patient outcomes|clinical procedures"), (2, r"nursing|medical records|healthcare|clinical trial")),
    "Education & Teaching": ((4, r"lesson planning|classroom instruction|curriculum development|student assessment"), (2, r"teaching|educational program|learning outcomes|instruction")),
    "Legal": ((4, r"legal research|litigation|contract drafting|legal counsel"), (2, r"regulatory compliance|case law|legal documents|law degree")),
    "Construction & Skilled Trades": ((4, r"construction site|building trades|equipment installation|trade certification"), (2, r"electrical wiring|plumbing|carpentry|welding|jobsite safety")),
    "Retail & Hospitality": ((4, r"guest services|hotel operations|restaurant operations|point of sale"), (2, r"retail store|food service|front of house|merchandising")),
}


def _supported_feed_role_categories() -> list[str]:
    labels = profile_taxonomy.list_enabled_labels(DB_PATH, "role", limit=500)
    return labels or list(_JOB_ROLE_CATEGORIES)


def _validated_feed_role_category(value: str, categories: list[str]) -> str:
    normalized = str(value or "").strip().casefold()
    if not normalized:
        return ""
    by_normalized_label = {label.casefold(): label for label in categories}
    if normalized not in by_normalized_label:
        raise HTTPException(status_code=422, detail="role_category is not a supported job category.")
    return by_normalized_label[normalized]


def _validated_feed_role_categories(value: str, categories: list[str]) -> list[str]:
    selected = []
    for part in str(value or "").split("||"):
        category = _validated_feed_role_category(part, categories)
        if category and category not in selected:
            selected.append(category)
    return selected


def _role_category_matches(category: str, selected: list[str]) -> bool:
    normalized = str(category or "").casefold()
    selected_labels = {str(value).casefold() for value in selected}
    if normalized in selected_labels:
        return True
    if normalized in _LEGACY_ROLE_CATEGORY_CHILDREN and selected_labels.intersection(
        child.casefold() for child in _LEGACY_ROLE_CATEGORY_CHILDREN[normalized]
    ):
        return True
    return any(
        normalized in {child.casefold() for child in _LEGACY_ROLE_CATEGORY_CHILDREN.get(value, ())}
        for value in selected_labels
    )


def _role_classification_evidence(source_details: Any, description: str = "") -> str:
    details = source_details if isinstance(source_details, dict) else _job_source_details(
        {"source_details_json": source_details}
    )
    structured = []
    for key in ("key_skills", "department", "function"):
        value = details.get(key)
        if isinstance(value, list):
            structured.extend(str(item) for item in value if isinstance(item, str))
        elif isinstance(value, str):
            structured.append(value)
    return " ".join((*structured, str(description or "")))


@lru_cache(maxsize=32)
def _feed_role_category_patterns(
    category_labels: tuple[str, ...],
    title_mapping_pairs: tuple[tuple[str, str], ...],
    signal_pairs: tuple[tuple[str, str, str], ...] = (),
    overridden_categories: tuple[str, ...] = (),
):
    enabled_categories = {label.casefold(): label for label in category_labels}
    overrides = {str(label).casefold() for label in overridden_categories}

    def enabled(label: str) -> str:
        return enabled_categories.get(label.casefold(), "")

    def phrase_pattern(phrase: str):
        normalized = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9+#./ -]+", " ", phrase.casefold())).strip()
        if not normalized:
            return "", None
        return normalized, re.compile(
            r"(?<![\w])" + re.escape(normalized).replace(r"\ ", r"\s+") + r"(?![\w])"
        )

    mappings = tuple(
        (enabled(category), pattern, needle)
        for title, category in title_mapping_pairs
        if enabled(category)
        for needle, pattern in (phrase_pattern(title),)
        if pattern
    )
    signals = tuple(
        (enabled(category), kind, pattern, needle)
        for kind, value, category in signal_pairs
        if enabled(category)
        for needle, pattern in (phrase_pattern(value),)
        if pattern
    )
    specific = tuple(
        (label, pattern)
        for label in sorted(
            (label for label in category_labels
             if label.casefold() != "other" and label.casefold() not in _LEGACY_JOB_ROLE_CATEGORIES),
            key=len,
            reverse=True,
        )
        if label.casefold() not in overrides
        for _, pattern in (phrase_pattern(label),)
        if pattern
    )
    title_rules = tuple(
        (enabled(category), re.compile(pattern))
        for category, pattern in _ROLE_TITLE_RULES
        if enabled(category) and category.casefold() not in overrides
    )
    description_rules = tuple(
        (enabled(category), tuple((weight, re.compile(pattern)) for weight, pattern in signals))
        for category, signals in _ROLE_DESCRIPTION_EVIDENCE.items()
        if enabled(category) and category.casefold() not in overrides
    )
    vague_title = re.compile(
        r"\b(engineer|engineering|analyst|manager|specialist|associate|coordinator|consultant|"
        r"scientist|architect|technician|developer|programmer|officer|executive|administrator|"
        r"admin|lead|director|professional|representative|agent|assistant|operator|worker|"
        r"advisor|adviser|clerk|support)\b"
    )
    generic_engineering_fallback = "engineering (unspecified)" not in overrides
    return (
        enabled_categories, mappings, signals, specific, title_rules,
        description_rules, vague_title, generic_engineering_fallback,
    )


def _feed_role_category(
    title: str,
    categories: list[str] | None = None,
    title_mappings: list[dict[str, str]] | None = None,
    description: str = "",
    source_details: Any = None,
    role_signals: list[dict[str, str]] | None = None,
    overridden_categories: list[str] | None = None,
) -> str:
    matches = _feed_role_categories(
        title, categories, title_mappings, description, source_details,
        role_signals, overridden_categories,
    )
    return matches[0] if matches else "Other"


def _feed_role_categories(
    title: str,
    categories: list[str] | None = None,
    title_mappings: list[dict[str, str]] | None = None,
    description: str = "",
    source_details: Any = None,
    role_signals: list[dict[str, str]] | None = None,
    overridden_categories: list[str] | None = None,
) -> list[str]:
    compiled_patterns = _feed_role_category_context(
        categories, title_mappings, role_signals, overridden_categories,
    )
    return _feed_role_categories_for_context(title, description, source_details, compiled_patterns)


def _feed_role_category_context(
    categories: list[str] | None = None,
    title_mappings: list[dict[str, str]] | None = None,
    role_signals: list[dict[str, str]] | None = None,
    overridden_categories: list[str] | None = None,
):
    category_labels = tuple(categories or _JOB_ROLE_CATEGORIES)
    mapping_pairs = tuple(
        (str(mapping.get("title") or ""), str(mapping.get("category") or ""))
        for mapping in (title_mappings or ())
    )
    signal_pairs = tuple(
        (str(signal.get("kind") or ""), str(signal.get("value") or ""), str(signal.get("category") or ""))
        for signal in (role_signals or ())
    )
    return _feed_role_category_patterns(
        category_labels, mapping_pairs, signal_pairs,
        tuple(str(value) for value in (overridden_categories or ())),
    )


def _feed_role_category_context_for_filter(
    compiled_patterns: Any,
    selected_categories: list[str],
) -> tuple[Any, set[str]]:
    """Preselect category rules once instead of rescanning the full taxonomy per job."""
    (enabled_categories, mappings, signals, specific, title_rules,
     description_rules, vague_title, generic_engineering_fallback) = compiled_patterns
    relevant_categories = {
        label for label in enabled_categories.values()
        if any(_role_category_matches(label, [selected]) for selected in selected_categories)
    }
    return (
        (
            enabled_categories,
            tuple(rule for rule in mappings if rule[0] in relevant_categories),
            tuple(rule for rule in signals if rule[0] in relevant_categories),
            tuple(rule for rule in specific if rule[0] in relevant_categories),
            tuple(rule for rule in title_rules if rule[0] in relevant_categories),
            tuple(rule for rule in description_rules if rule[0] in relevant_categories),
            vague_title,
            generic_engineering_fallback,
        ),
        relevant_categories,
    )


def _feed_role_categories_for_context(
    title: str,
    description: str = "",
    source_details: Any = None,
    compiled_patterns: Any = None,
    category_filter: list[str] | None = None,
) -> list[str]:
    value = re.sub(r"[^a-z0-9+#./ -]+", " ", str(title or "").casefold())
    value = re.sub(r"\s+", " ", value).strip()
    description_text = str(description or "")[:12000].casefold()
    evidence = re.sub(
        r"[^a-z0-9+#./ -]+", " ",
        f"{value} {description_text}",
    )
    evidence = re.sub(r"\s+", " ", evidence).strip()
    details = source_details if isinstance(source_details, dict) else _job_source_details(
        {"source_details_json": source_details}
    )
    skill_values = details.get("key_skills") or []
    if isinstance(skill_values, str):
        skill_values = re.split(r"[,;|\n]+", skill_values)
    skills = [
        re.sub(r"\s+", " ", re.sub(r"[^a-z0-9+#./ -]+", " ", str(item).casefold())).strip()
        for item in skill_values if isinstance(item, (str, int, float))
    ]
    structured_evidence = _role_classification_evidence(details, "")
    structured_evidence = re.sub(
        r"[^a-z0-9+#./ -]+", " ", structured_evidence.casefold(),
    )
    structured_evidence = re.sub(r"\s+", " ", structured_evidence).strip()
    (enabled_categories, mappings, signals, specific, title_rules,
     description_rules, vague_title, generic_engineering_fallback) = compiled_patterns
    relevant_categories = None
    if category_filter:
        relevant_categories = category_filter if isinstance(category_filter, set) else {
            label for label in enabled_categories.values()
            if any(_role_category_matches(label, [selected]) for selected in category_filter)
        }

    def relevant(category: str) -> bool:
        return relevant_categories is None or category in relevant_categories

    matches: list[str] = []

    def add(category: str) -> None:
        if category and category.casefold() != "other" and relevant(category) and category not in matches:
            matches.append(category)

    for category, pattern, needle in mappings:
        if category and relevant(category) and needle in value and pattern.search(value):
            add(category)
    for category, kind, pattern, needle in signals:
        if kind == "title" and relevant(category) and needle in value and pattern.search(value):
            add(category)
    for label, pattern in specific:
        if relevant(label) and pattern.search(value):
            add(label)
    for label, pattern in title_rules:
        if relevant(label) and pattern.search(value):
            add(label)

    for category, kind, pattern, needle in signals:
        if not relevant(category):
            continue
        if kind == "skill":
            # Literal screening avoids running hundreds of phrase regexes over
            # every long description; the regex still enforces exact boundaries.
            found = any(needle in skill and pattern.search(skill) for skill in skills)
            if not found and needle in evidence:
                found = bool(pattern.search(description_text))
            if found:
                add(category)
        elif kind == "keyword" and (
            (needle in evidence and pattern.search(evidence))
            or (needle in structured_evidence and pattern.search(structured_evidence))
        ):
            add(category)

    # Description-based inference is used only after specific title evidence
    # and requires a clear score lead to avoid turning incidental JD terms
    # into a confident occupation label.
    if not matches:
        ranked = []
        for label, signals in description_rules:
            score = sum(weight for weight, pattern in signals if pattern.search(evidence))
            if score:
                ranked.append((score, label))
        ranked.sort(key=lambda item: (-item[0], item[1].casefold()))
        if ranked and ranked[0][0] >= 4 and (len(ranked) == 1 or ranked[0][0] - ranked[1][0] >= 2):
            add(ranked[0][1])

    # Generic labels such as "Engineer", "Analyst", and "Manager" do not
    # identify an occupation family by themselves. Keep them discoverable as
    # unclassified unless the title at least establishes engineering work.
    engineering_unspecified = enabled_categories.get("engineering (unspecified)", "")
    if (generic_engineering_fallback and not matches and engineering_unspecified
            and relevant(engineering_unspecified) and re.search(r"\b(engineer|engineering)\b", value)):
        add(engineering_unspecified)
    return matches or [enabled_categories.get("other", "Other")]


def _feed_job_role_category(
    title: str,
    description: str,
    source_details_json: str | dict | None,
    categories: list[str],
    title_mappings: list[dict[str, str]],
    role_signals: list[dict[str, str]] | None = None,
    overridden_categories: list[str] | None = None,
) -> str:
    return _feed_role_category(
        title, categories, title_mappings, description, source_details_json,
        role_signals, overridden_categories,
    )


_EXPERIENCE_BANDS = {"entry", "junior", "mid", "senior", "unknown"}


def _experience_band_condition(band: str) -> str:
    # Feed bands classify by the stated minimum experience requirement. Their
    # upper bounds are exclusive, so a 1+ year role belongs to Junior rather
    # than Entry, and a 3+ year role belongs to Mid rather than Junior.
    minimum = "COALESCE(j.experience_min_years, j.experience_max_years)"
    if band == "unknown":
        return "j.experience_min_years IS NULL AND j.experience_max_years IS NULL"
    if band == "entry":
        return f"{minimum} >= 0 AND {minimum} < 1"
    if band == "junior":
        return f"{minimum} >= 1 AND {minimum} < 3"
    if band == "mid":
        return f"{minimum} >= 3 AND {minimum} < 6"
    return f"{minimum} >= 6"


@app.get("/api/jobs")
def jobs(
    minutes: int = 60,
    limit: int = 100,
    today_only: bool = False,
    all_time: bool = False,
    q: str = "",
    search: str = "",
    page: int | None = None,
    per_page: int | None = None,
    status: str | None = None,
    source: str = "",
    role_category: str = "",
    experience_band: str = "",
    min_score: int = 0,
    max_age_hours: int | None = None,
    sort: str = "newest",
    sort_by: str | None = None,
    sort_order: str | None = None,
    alertable_only: bool = False,
    remote_only: bool = False,
    location: str = "",
    work_mode: str = "",
    hiring_posts_only: bool = False,
    user: dict[str, Any] = Depends(require_authenticated),
    background_tasks: BackgroundTasks = None,
):
    preferences = user_preferences.get_user_preferences(DB_PATH, user["id"])
    browsing_without_preferences = not preferences["onboarding_complete"]
    is_admin = user["role"] == "admin"
    minutes = max(1, min(minutes, 10080))
    legacy_limit = max(1, min(limit, 500))
    paginated = page is not None or per_page is not None
    page_number = max(1, int(page or 1))
    page_size = max(1, min(int(per_page or legacy_limit), 100)) if paginated else legacy_limit
    offset = (page_number - 1) * page_size if paginated else 0
    if today_only:
        cutoff = iso(current_day_start_utc())
    else:
        cutoff = "" if all_time else iso(now() - dt.timedelta(minutes=minutes))

    query = (search or q or "").strip()[:200]
    use_job_search_fts = (
        len(query) >= 3
        and _JOB_SEARCH_FTS_READY_DB_PATH == str(DB_PATH.resolve())
    )
    use_evaluation_reasons_fts = (
        use_job_search_fts
        and _JOB_EVALUATION_REASONS_FTS_READY_DB_PATH == str(DB_PATH.resolve())
    )
    source_filter = (source or "").strip().casefold()[:64]
    role_category = str(role_category or "").strip()
    role_categories = _supported_feed_role_categories()
    selected_role_categories = _validated_feed_role_categories(role_category, role_categories)
    role_signal_context = profile_taxonomy.list_enabled_role_category_signal_context(DB_PATH)
    role_signals = role_signal_context["signals"]
    role_category_overrides = role_signal_context["overrides"]
    role_category_patterns = _feed_role_category_context(
        role_categories, None, role_signals, role_category_overrides,
    )
    role_category_filter: set[str] | list[str] = selected_role_categories
    role_category_filter_patterns = role_category_patterns
    if selected_role_categories:
        role_category_filter_patterns, role_category_filter = _feed_role_category_context_for_filter(
            role_category_patterns, selected_role_categories,
        )
    experience_band = str(experience_band or "").strip().casefold()
    if experience_band and experience_band not in _EXPERIENCE_BANDS:
        raise HTTPException(status_code=422, detail="experience_band must be entry, junior, mid, senior, or unknown.")
    location_filters = [
        value.strip()[:100]
        for value in str(location or "").split("||")
        if value.strip()
    ]
    work_modes = [
        value.strip().casefold()
        for value in str(work_mode or "").split("||")
        if value.strip()
    ]
    invalid_modes = set(work_modes) - {"remote", "hybrid", "onsite"}
    if invalid_modes:
        raise HTTPException(status_code=422, detail="work_mode must be remote, hybrid, or onsite.")
    if remote_only and not work_modes:
        work_modes = ["remote"]
    min_score = max(0, min(int(min_score), 100))
    max_age_hours = None if max_age_hours is None else max(1, min(int(max_age_hours), 72))
    status = (status or "all").strip().casefold()
    if status not in {"matched", "all", "unmatched"}:
        raise HTTPException(status_code=422, detail="status must be matched, all, or unmatched.")
    if not is_admin and status == "unmatched":
        raise HTTPException(status_code=403, detail="Users can view background-relevant jobs or their matched jobs.")
    legacy_sort = sort if sort in {"newest", "match", "company"} else "newest"
    sort_by = sort_by or {
        "newest": "created_at", "match": "match_score", "company": "company"
    }[legacy_sort]
    if sort_by not in {"created_at", "match_score", "company"}:
        raise HTTPException(status_code=422, detail="sort_by must be created_at, match_score, or company.")
    sort_order = (sort_order or ("asc" if sort_by == "company" else "desc")).casefold()
    if sort_order not in {"asc", "desc"}:
        raise HTTPException(status_code=422, detail="sort_order must be asc or desc.")
    age_cutoff = iso(now() - dt.timedelta(hours=max_age_hours)) if max_age_hours else None
    threshold = int(preferences.get("match_threshold", 55))

    if not browsing_without_preferences:
        schedule_user_job_evaluation_initialization(
            background_tasks, int(user["id"]), preferences
        )

    personalized_feed = not is_admin and not browsing_without_preferences
    personalization_pending = False
    personalization_fingerprint = ""
    personalization_ready = True
    show_previous_matcher_evaluations = False
    if personalized_feed:
        evaluation_preferences = _with_user_role_title_context(int(user["id"]), preferences)
        personalization_fingerprint = user_preferences.preferences_fingerprint(
            evaluation_preferences, MATCHER_RULES_VERSION
        )
        initialization_fingerprint = _user_job_evaluation_initialization_fingerprint(int(user["id"]))
        personalization_ready = initialization_fingerprint == personalization_fingerprint
        show_previous_matcher_evaluations = (
            not personalization_ready
            and MATCHER_RULES_VERSION > 1
            and initialization_fingerprint == user_preferences.preferences_fingerprint(
                evaluation_preferences, MATCHER_RULES_VERSION - 1
            )
        )
        personalization_pending = not personalization_ready

    score_sql = "COALESCE(e.score, 0)"
    match_sql = "COALESCE(e.match, 0)"
    alertable_sql = "COALESCE(e.alertable, 0)"
    if is_admin:
        score_sql = "CASE WHEN j.source_owner_user_id IS NULL THEN COALESCE(ge.score, 0) ELSE COALESCE(e.score, 0) END"
        match_sql = "CASE WHEN j.source_owner_user_id IS NULL THEN COALESCE(ge.match, 0) ELSE COALESCE(e.match, 0) END"
        alertable_sql = "CASE WHEN j.source_owner_user_id IS NULL THEN COALESCE(ge.alertable, 0) ELSE COALESCE(e.alertable, 0) END"
    params = {
        "user_id": user["id"], "cutoff": cutoff,
        "is_admin": int(is_admin), "role": user["role"],
    }
    if personalized_feed:
        params["preference_fingerprint"] = personalization_fingerprint
    conditions = [
        "j.discovered_at >= :cutoff",
        "(j.source_owner_user_id IS NULL OR j.source_owner_user_id=:user_id)",
    ]
    if hiring_posts_only:
        params["hiring_post_cutoff"] = iso(now() - dt.timedelta(days=2))
        conditions.append("""
            j.source='hackernews' AND EXISTS (
                SELECT 1 FROM hiring_posts hp
                WHERE hp.job_id=j.id AND hp.last_seen_at>=:hiring_post_cutoff
            )
        """)
    if status == "matched":
        conditions.append(f"{match_sql}=1")
    elif status == "unmatched":
        conditions.append(f"{match_sql}=0")
    if personalized_feed:
        if personalization_ready or not show_previous_matcher_evaluations:
            conditions.append("e.preference_fingerprint=:preference_fingerprint")
        else:
            # Keep scores for unchanged preferences visible during a matcher
            # rules-only refresh; changed profiles must never reuse old matches.
            conditions.append("e.job_id IS NOT NULL")
        if status == "all":
            conditions.append("e.relevant=1")
    elif status == "all" and not is_admin:
        # Without a completed profile there is no safe basis for calling the
        # shared inventory background-relevant.
        conditions.append("0")
    if query:
        escaped_query = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params["search_pattern"] = f"%{escaped_query.lower()}%"
        if use_evaluation_reasons_fts:
            params["search_fts_query"] = '"' + query.replace('"', '""') + '"'
            rowid_base = _JOB_EVALUATION_SEARCH_ROWID_BASE
            params["user_eval_rowid_min"] = -((int(user["id"]) + 1) * rowid_base - 1)
            params["user_eval_rowid_max"] = -(int(user["id"]) * rowid_base + 1)
            params["user_eval_rowid_base"] = rowid_base
            conditions.append("""
                j.id IN (
                    SELECT rowid FROM jobs_search_fts WHERE jobs_search_fts MATCH :search_fts_query
                    UNION
                    SELECT rowid FROM job_evaluation_reasons_fts
                    WHERE job_evaluation_reasons_fts MATCH :search_fts_query
                    UNION
                    SELECT (-rowid % :user_eval_rowid_base)
                    FROM user_job_evaluation_reasons_fts
                    WHERE user_job_evaluation_reasons_fts MATCH :search_fts_query
                      AND rowid BETWEEN :user_eval_rowid_min AND :user_eval_rowid_max
                )
            """)
        elif use_job_search_fts:
            params["search_fts_query"] = '"' + query.replace('"', '""') + '"'
            conditions.append("""
                j.id IN (
                    SELECT rowid FROM jobs_search_fts WHERE jobs_search_fts MATCH :search_fts_query
                    UNION
                    SELECT job_id FROM user_job_evaluations
                    WHERE user_id=:user_id AND LOWER(reasons_json) LIKE :search_pattern ESCAPE '\\'
                    UNION
                    SELECT job_id FROM job_evaluations
                    WHERE LOWER(reasons_json) LIKE :search_pattern ESCAPE '\\'
                )
            """)
        else:
            conditions.append("""
                LOWER(
                    COALESCE(j.company, '') || ' ' ||
                    COALESCE(j.title, '') || ' ' ||
                    COALESCE(j.location, '') || ' ' ||
                    COALESCE(j.source, '') || ' ' ||
                    COALESCE(j.source_job_id, '') || ' ' ||
                    COALESCE(j.description, '') || ' ' ||
                    COALESCE(j.source_details_json, '{}') || ' ' ||
                    COALESCE(e.reasons_json, '') || ' ' ||
                    COALESCE(ge.reasons_json, '')
                ) LIKE :search_pattern ESCAPE '\\'
            """)
    if source_filter:
        params["source"] = source_filter
        conditions.append("LOWER(j.source)=:source")
    if experience_band:
        conditions.append(_experience_band_condition(experience_band))
    if min_score:
        params["min_score"] = min_score
        conditions.append(f"{score_sql} >= :min_score")
        if min_score >= threshold:
            conditions.append(f"{match_sql}=1")
    if age_cutoff:
        params["age_cutoff"] = age_cutoff
        conditions.append("julianday(COALESCE(j.source_posted_at, j.discovered_at)) >= julianday(:age_cutoff)")
    if alertable_only:
        conditions.append(f"{alertable_sql}=1")
    # When role categories are selected, apply location/work-mode in the same
    # candidate pass below. Keeping these Python-backed predicates out of the
    # page SQL avoids parsing job descriptions twice for the same request.
    if location_filters and not selected_role_categories:
        conditions.append(
            "feed_location_matches_any(j.description, j.location, j.title)=1"
        )
    if work_modes and not selected_role_categories:
        mode_params = []
        for index, mode in enumerate(work_modes):
            param_name = f"work_mode_{index}"
            params[param_name] = mode
            mode_params.append(f":{param_name}")
        conditions.append(
            "feed_work_mode(j.description, j.source_details_json, j.location) IN ("
            + ", ".join(mode_params) + ")"
        )

    where_sql = " WHERE " + " AND ".join(conditions)
    count_from = " FROM jobs j"
    if personalized_feed and status in {"all", "matched"}:
        # Both member views constrain the user's evaluation below. Keep jobs
        # outermost so SQLite applies the discovery-date index before probing
        # that user's evaluation index. An e-first plan scans historical
        # evaluations outside a short date window.
        count_from += (
            " CROSS JOIN user_job_evaluations e"
            " ON e.job_id=j.id AND e.user_id=:user_id"
            " LEFT JOIN job_evaluations ge ON ge.job_id=j.id"
        )
    elif (
        status != "all"
        or personalized_feed
        or (query and not use_evaluation_reasons_fts)
        or min_score
        or alertable_only
    ):
        count_from += (
            " LEFT JOIN user_job_evaluations e ON e.job_id=j.id AND e.user_id=:user_id"
            " LEFT JOIN job_evaluations ge ON ge.job_id=j.id"
        )

    posted_sql = "COALESCE(j.source_posted_at, j.discovered_at)"
    order_expressions = {
        "created_at": posted_sql,
        "match_score": score_sql,
        "company": "j.company COLLATE NOCASE",
    }
    order_sql = " ORDER BY " + order_expressions[sort_by] + " " + sort_order.upper()
    if sort_by != "created_at":
        order_sql += f", {posted_sql} DESC"
    order_sql += ", j.id DESC"

    with connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        if location_filters:
            conn.create_function(
                "feed_location_matches_any", 3,
                _feed_location_matcher(location_filters),
                deterministic=True,
            )
        if work_modes:
            conn.create_function("feed_work_mode", 3, _feed_work_mode, deterministic=True)
        # Keep the count, page IDs and details on the same snapshot while ingestion writes.
        conn.execute("BEGIN")
        if selected_role_categories:
            candidates = conn.execute(
                "SELECT j.id, j.title, j.description, j.source_details_json" + count_from + where_sql, params,
            )
            location_matches = _feed_location_matcher(location_filters) if location_filters else None
            matched_ids = []
            for candidate in candidates:
                candidate_categories = _feed_role_categories_for_context(
                    candidate["title"], candidate["description"],
                    candidate["source_details_json"], role_category_filter_patterns,
                    role_category_filter,
                )
                if any(
                    _role_category_matches(category, selected_role_categories)
                    for category in candidate_categories
                ):
                    matched_ids.append(int(candidate["id"]))

            if matched_ids and (location_filters or work_modes):
                # Read long descriptions only for role matches, then evaluate
                # the expensive text filters once before the final page query.
                conn.execute(
                    "CREATE TEMP TABLE feed_role_candidates (job_id INTEGER PRIMARY KEY)"
                )
                conn.executemany(
                    "INSERT INTO feed_role_candidates(job_id) VALUES (?)",
                    ((job_id,) for job_id in matched_ids),
                )
                detail_columns = ["j.id"]
                if location_filters:
                    detail_columns.extend(("j.description", "j.location", "j.title"))
                if work_modes:
                    detail_columns.extend(("j.description", "j.location", "j.source_details_json"))
                detail_query = (
                    "SELECT " + ", ".join(dict.fromkeys(detail_columns))
                    + " FROM jobs j JOIN feed_role_candidates c ON c.job_id=j.id"
                )
                filtered_ids = []
                for candidate in conn.execute(detail_query):
                    if location_matches and not location_matches(
                        candidate["description"], candidate["location"], candidate["title"],
                    ):
                        continue
                    if work_modes and _feed_work_mode(
                        candidate["description"], candidate["source_details_json"], candidate["location"],
                    ) not in work_modes:
                        continue
                    filtered_ids.append(int(candidate["id"]))
                matched_ids = filtered_ids
            conn.execute(
                "CREATE TEMP TABLE feed_role_matches (job_id INTEGER PRIMARY KEY)"
            )
            conn.executemany(
                "INSERT INTO feed_role_matches(job_id) VALUES (?)",
                ((job_id,) for job_id in matched_ids),
            )
            conditions.append("j.id IN (SELECT job_id FROM feed_role_matches)")
            where_sql = " WHERE " + " AND ".join(conditions)
        fast_personalized_page = (
            personalized_feed
            and not query
            and not source_filter
            and not selected_role_categories
            and not experience_band
            and not min_score
            and not alertable_only
            and not location_filters
            and not work_modes
            and sort_by == "created_at"
        )
        if fast_personalized_page and hiring_posts_only:
            # Start with the small recent-post set instead of walking the full
            # jobs feed to find its linked hiring-post jobs.
            page_from = """
            FROM (
                SELECT DISTINCT job_id
                FROM hiring_posts
                WHERE job_id IS NOT NULL AND last_seen_at>=:hiring_post_cutoff
            ) AS hp_feed
            JOIN jobs AS j ON j.id=hp_feed.job_id
            CROSS JOIN user_job_evaluations AS e
              ON e.job_id=j.id AND e.user_id=:user_id
            LEFT JOIN job_evaluations ge ON ge.job_id=j.id
            LEFT JOIN notification_ledger nl
              ON nl.canonical_opportunity_id=j.canonical_opportunity_id
             AND :is_admin=1
            """
        elif fast_personalized_page:
            # Walk jobs in feed order and probe each user's evaluation by its
            # (user_id, job_id) key. This returns the first page without sorting
            # every relevant job before LIMIT can take effect.
            page_from = """
            FROM jobs AS j INDEXED BY idx_jobs_feed_posted
            CROSS JOIN user_job_evaluations AS e
              ON e.job_id=j.id AND e.user_id=:user_id
            LEFT JOIN job_evaluations ge ON ge.job_id=j.id
            LEFT JOIN notification_ledger nl
              ON nl.canonical_opportunity_id=j.canonical_opportunity_id
             AND :is_admin=1
            """
        else:
            page_from = """
            FROM jobs j
            LEFT JOIN user_job_evaluations e
              ON e.job_id=j.id AND e.user_id=:user_id
            LEFT JOIN job_evaluations ge ON ge.job_id=j.id
            LEFT JOIN notification_ledger nl
              ON nl.canonical_opportunity_id=j.canonical_opportunity_id
             AND :is_admin=1
            """
        page_query = (
            """
            SELECT
                j.*,
                e.match AS evaluation_match,
                e.score AS evaluation_score,
                e.reasons_json AS evaluation_reasons_json,
                e.relevant AS evaluation_relevant,
                e.relevance_reasons_json AS evaluation_relevance_reasons_json,
                e.experience_min_years AS evaluation_experience_min_years,
                e.experience_max_years AS evaluation_experience_max_years,
                e.alertable AS evaluation_alertable,
                e.alertability_reasons_json AS evaluation_alertability_reasons_json,
                ge.match AS admin_evaluation_match,
                ge.score AS admin_evaluation_score,
                ge.reasons_json AS admin_evaluation_reasons_json,
                ge.experience_min_years AS admin_evaluation_experience_min_years,
                ge.experience_max_years AS admin_evaluation_experience_max_years,
                ge.alertable AS admin_evaluation_alertable,
                ge.alertability_reasons_json AS admin_evaluation_alertability_reasons_json,
                nl.status AS notification_status,
                nl.decision_reason_json AS notification_decision_reasons_json,
                nl.sent_at AS notification_sent_at,
                nl.last_error AS notification_last_error,
                nl.candidate_job_id AS notification_candidate_job_id
            """
            + page_from
            + where_sql
            + " " + order_sql
            + " LIMIT :page_size OFFSET :offset"
        )
        page_params = {**params, "page_size": page_size, "offset": offset}
        rows = conn.execute(page_query, page_params).fetchall()
        total = int(conn.execute(
            "SELECT COUNT(*)" + count_from + where_sql, params,
        ).fetchone()[0])
        page_count = (total + page_size - 1) // page_size if total else 0
        # A stale/out-of-range page needs a count to clamp it to the last page.
        if paginated and not rows and page_number > 1:
            if page_count:
                page_number = min(page_number, page_count)
                page_params["offset"] = (page_number - 1) * page_size
                rows = conn.execute(page_query, page_params).fetchall()
        if paginated and not page_count:
            page_number = 1
            page_params["offset"] = 0

    def parse_json_list(value: Any) -> list[Any]:
        try:
            parsed = json.loads(value or "[]")
        except (TypeError, json.JSONDecodeError):
            return []
        return parsed if isinstance(parsed, list) else []

    result = []
    for row in rows:
        item = dict(row)
        item.pop("feed_total", None)
        _serialize_job_description(item)
        item["source_details"] = merge_description_skills(
            item["source_details"], item.get("description"),
        )
        if item.get("source") == "hackernews":
            item["url"] = item["source_details"].get("apply_url") or item.get("url", "")
        item["role_categories"] = _feed_role_categories_for_context(
            item.get("title"), item.get("description"), item.get("source_details"),
            role_category_patterns,
        )
        item["role_category"] = item["role_categories"][0] if item["role_categories"] else "Other"
        use_admin_evaluation = (
            user["role"] == "admin" and item.get("source_owner_user_id") is None
        )
        member_match = item.pop("evaluation_match", 0)
        admin_match = item.pop("admin_evaluation_match", 0)
        item["likely_match"] = bool(
            (admin_match if use_admin_evaluation else member_match) or 0
        )
        member_score = item.pop("evaluation_score", None)
        admin_score = item.pop("admin_evaluation_score", None)
        score = admin_score if use_admin_evaluation else member_score
        item["match_score"] = int(score or 0)
        member_reasons = item.pop("evaluation_reasons_json", None)
        admin_reasons = item.pop("admin_evaluation_reasons_json", None)
        item["match_reasons"] = parse_json_list(
            admin_reasons if use_admin_evaluation else member_reasons
        )
        member_relevant = item.pop("evaluation_relevant", 0)
        member_relevance_reasons = item.pop("evaluation_relevance_reasons_json", None)
        if not is_admin:
            item["background_relevant"] = bool(member_relevant or 0)
            item["relevance_reasons"] = parse_json_list(member_relevance_reasons)
        member_exp_min = item.pop("evaluation_experience_min_years", None)
        member_exp_max = item.pop("evaluation_experience_max_years", None)
        admin_exp_min = item.pop("admin_evaluation_experience_min_years", None)
        admin_exp_max = item.pop("admin_evaluation_experience_max_years", None)
        exp_min = admin_exp_min if use_admin_evaluation else member_exp_min
        exp_max = admin_exp_max if use_admin_evaluation else member_exp_max
        item["experience_min_years"] = exp_min if exp_min is not None else item.get("experience_min_years")
        item["experience_max_years"] = exp_max if exp_max is not None else item.get("experience_max_years")
        item["experience_provenance"] = item.get("experience_provenance") or "unknown"
        item["experience_confidence"] = item.get("experience_confidence") or "unknown"
        if item["experience_provenance"] == "unknown":
            inferred_experience = _experience_provenance_details(item)
            item["experience_provenance"] = inferred_experience["provenance"]
            item["experience_confidence"] = inferred_experience["confidence"]
            if item["experience_min_years"] is None:
                item["experience_min_years"] = inferred_experience["min_years"]
            if item["experience_max_years"] is None:
                item["experience_max_years"] = inferred_experience["max_years"]
        user_alertable = item.pop("evaluation_alertable", 0)
        user_alertability_reasons = item.pop("evaluation_alertability_reasons_json", None)
        admin_alertable = item.pop("admin_evaluation_alertable", 0)
        admin_alertability_reasons = item.pop("admin_evaluation_alertability_reasons_json", None)
        item["alertable"] = bool(
            (admin_alertable if use_admin_evaluation else user_alertable) or 0
        )
        item["alertability_reasons"] = parse_json_list(
            admin_alertability_reasons if use_admin_evaluation else user_alertability_reasons
        )
        item["notification_status"] = item.get("notification_status") or "not_eligible"
        item["notification_decision_reasons"] = parse_json_list(
            item.pop("notification_decision_reasons_json", None)
        )
        item["notification_sent_at"] = item.get("notification_sent_at")
        item["notification_last_error"] = item.get("notification_last_error")
        item["notification_candidate_job_id"] = item.get("notification_candidate_job_id")
        result.append(item)

    pagination = {
        "page": page_number,
        "per_page": page_size,
        "total": total,
        "total_pages": page_count,
        "has_previous": page_number > 1,
        "has_next": offset + len(result) < total,
    }
    return {
        "jobs": result,
        "pagination": pagination,
        "personalization_pending": personalization_pending,
    }


@app.get("/api/job-locations")
def job_locations(
    q: str = "",
    limit: int = 300,
    all: bool = False,
    user: dict[str, Any] = Depends(require_authenticated),
):
    """Return the shared admin-managed location catalog for the feed filter."""
    del user
    if all:
        return Response(
            content=profile_taxonomy.location_catalog_json(DB_PATH),
            media_type="application/json",
        )
    try:
        items = profile_taxonomy.list_options(DB_PATH, "location", q, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    locations = [str(item.get("path") or item.get("label") or "").strip() for item in items]
    return {"locations": list(dict.fromkeys(value for value in locations if value))}


@app.get("/api/notification-queue", dependencies=[Depends(require_admin)])
def notification_queue(limit: int = 100):
    limit = max(1, min(limit, 500))
    with connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("""
            SELECT
                nl.canonical_opportunity_id,
                nl.status,
                nl.candidate_job_id,
                nl.created_at,
                nl.updated_at,
                nl.sent_at,
                nl.last_error,
                nl.decision_reason_json,
                j.source,
                j.source_job_id,
                j.company,
                j.title,
                j.location,
                j.url,
                j.source_posted_at,
                j.discovered_at,
                e.score,
                e.reasons_json,
                e.experience_min_years,
                e.experience_max_years
            FROM notification_ledger nl
            LEFT JOIN jobs j ON j.id=nl.candidate_job_id
            LEFT JOIN job_evaluations e ON e.job_id=nl.candidate_job_id
            WHERE nl.status IN ('queued','failed')
            ORDER BY nl.created_at ASC
            LIMIT ?
        """, (limit,)).fetchall()

    result=[]
    for row in rows:
        item=dict(row)
        item["decision_reasons"]=json.loads(item.pop("decision_reason_json") or "[]")
        item["match_reasons"]=json.loads(item.pop("reasons_json") or "[]")
        result.append(item)
    return {"notifications": result}


@app.get("/api/opportunities/{opportunity_id}")
def opportunity_detail(
    opportunity_id: int,
    user: dict[str, Any] = Depends(require_admin),
):
    owner_id = int(user["id"]) if isinstance(user, dict) and user.get("id") else None
    with connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        opportunity = conn.execute("""
            SELECT co.id, co.canonical_url, co.company_norm, co.title_norm, co.location_norm,
                   co.first_seen_at, co.last_seen_at, co.representative_job_id
            FROM canonical_opportunities co
            WHERE co.id=?
              AND EXISTS (
                SELECT 1 FROM jobs j
                WHERE j.canonical_opportunity_id=co.id
                  AND (
                    j.source_owner_user_id IS NULL
                    OR (? IS NOT NULL AND j.source_owner_user_id=?)
                  )
              )
        """, (opportunity_id, owner_id, owner_id)).fetchone()
        if not opportunity:
            raise HTTPException(status_code=404, detail="Opportunity not found")

        observations = conn.execute("""
            SELECT id, source, source_job_id, company, title, location, url,
                   source_posted_at, posted_precision, discovered_at,
                   discovery_latency_seconds, canonical_match_method,
                   canonical_match_confidence
            FROM jobs
            WHERE canonical_opportunity_id=?
              AND (
                source_owner_user_id IS NULL
                OR (? IS NOT NULL AND source_owner_user_id=?)
              )
            ORDER BY COALESCE(source_posted_at, discovered_at) DESC, id ASC
        """, (opportunity_id, owner_id, owner_id)).fetchall()

    return {
        "opportunity": dict(opportunity),
        "observations": [dict(row) for row in observations],
    }


@app.get("/api/llm-shadow-status", dependencies=[Depends(require_admin)])
def llm_shadow_status():
    """Return bounded Gemini shadow-mode health without exposing credentials or JD text."""
    return shadow_status(DB_PATH)


@app.get("/api/daily-summary")
def daily_summary(
    user: dict[str, Any] = Depends(require_authenticated),
    background_tasks: BackgroundTasks = None,
):
    preferences = user_preferences.get_user_preferences(DB_PATH, user["id"])
    if user["role"] != "admin" and not preferences["onboarding_complete"]:
        raise HTTPException(
            status_code=403,
            detail="Complete a target role and either choose a location or enable Remote only before opening the job feed.",
        )
    schedule_user_job_evaluation_initialization(
        background_tasks, int(user["id"]), preferences
    )
    cutoff = iso(current_day_start_utc())
    with connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        total = conn.execute(
            """SELECT COUNT(*) FROM jobs
               WHERE discovered_at >= ?
                 AND (source_owner_user_id IS NULL OR source_owner_user_id=?)""",
            (cutoff, user["id"]),
        ).fetchone()[0]
        if user["role"] == "admin":
            matched = conn.execute("""
                SELECT COUNT(*)
                FROM jobs j
                JOIN job_evaluations e ON e.job_id=j.id
                WHERE j.discovered_at >= ? AND e.match=1
                  AND j.source_owner_user_id IS NULL
            """, (cutoff,)).fetchone()[0]
        else:
            matched = conn.execute("""
                SELECT COUNT(*)
                FROM jobs j
                JOIN user_job_evaluations e ON e.job_id=j.id AND e.user_id=?
                WHERE j.discovered_at >= ? AND e.match=1
                  AND (j.source_owner_user_id IS NULL OR j.source_owner_user_id=?)
            """, (user["id"], cutoff, user["id"])).fetchone()[0]
        alertable = 0
        alerted = 0
        if user["role"] == "admin":
            alertable = conn.execute("""
                SELECT COUNT(*)
                FROM jobs j
                JOIN job_evaluations e ON e.job_id=j.id
                WHERE j.discovered_at >= ? AND e.alertable=1
                  AND j.source_owner_user_id IS NULL
            """, (cutoff,)).fetchone()[0]
            alerted = conn.execute("""
                SELECT COUNT(*)
                FROM notification_ledger nl
                JOIN jobs j ON j.id=nl.candidate_job_id
                WHERE j.discovered_at >= ? AND nl.status='sent'
                  AND j.source_owner_user_id IS NULL
            """, (cutoff,)).fetchone()[0]

    local_now = now().astimezone(IST)
    return {
        "date": local_now.strftime("%Y-%m-%d"),
        "timezone": "Asia/Kolkata",
        "total_jobs_discovered": total,
        "matched_jobs": matched,
        "alertable_jobs": alertable,
        "alerts_sent": alerted,
        "resets_at_local_midnight": True,
    }


@app.get("/api/jobs/{job_id}")
def job_detail(
    job_id: int,
    background_tasks: BackgroundTasks = None,
    user: dict[str, Any] = Depends(require_authenticated),
):
    preferences = user_preferences.get_user_preferences(DB_PATH, user["id"])
    if preferences["onboarding_complete"]:
        schedule_user_job_evaluation_initialization(
            background_tasks, int(user["id"]), preferences
        )
    with _USER_EVALUATION_INIT_LOCK:
        evaluation_initialization_pending = _user_evaluation_init_key(
            int(user["id"]), DB_PATH
        ) in _USER_EVALUATION_INIT_PENDING
    with connect_sqlite(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """SELECT j.*, e.match AS likely_match, e.score AS match_score,
                      e.reasons_json AS match_reasons_json,
                      e.experience_min_years AS evaluation_experience_min_years,
                      e.experience_max_years AS evaluation_experience_max_years,
                      e.alertable AS evaluation_alertable,
                      e.alertability_reasons_json AS evaluation_alertability_reasons_json,
                      ge.match AS admin_likely_match, ge.score AS admin_match_score,
                      ge.reasons_json AS admin_match_reasons_json,
                      ge.experience_min_years AS admin_evaluation_experience_min_years,
                      ge.experience_max_years AS admin_evaluation_experience_max_years,
                      ge.alertable AS admin_alertable,
                      ge.alertability_reasons_json AS admin_alertability_reasons_json
               FROM jobs j
               LEFT JOIN user_job_evaluations e
                 ON e.job_id=j.id AND e.user_id=?
               LEFT JOIN job_evaluations ge ON ge.job_id=j.id
               WHERE j.id=?
                 AND (? OR e.job_id IS NOT NULL OR ?)
                 AND (j.source_owner_user_id IS NULL OR j.source_owner_user_id=?)""",
            (
                user["id"], job_id, not preferences["onboarding_complete"],
                evaluation_initialization_pending, user["id"],
            ),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Job not found")
    result = dict(row)
    if _hydrate_linkedin_detail_for_response(result, int(user["id"]), preferences):
        background_tasks.add_task(refresh_configured_user_evaluations, [int(job_id)])
    _serialize_job_description(result)
    if result.get("source") == "hackernews":
        result["url"] = result["source_details"].get("apply_url") or result.get("url", "")
    result.pop("source_details_json", None)
    use_admin_evaluation = (
        user["role"] == "admin" and result.get("source_owner_user_id") is None
    )
    if use_admin_evaluation:
        result["likely_match"] = bool(result.pop("admin_likely_match") or 0)
        result["match_score"] = int(result.pop("admin_match_score") or 0)
        match_reasons_json = result.pop("admin_match_reasons_json")
        exp_min = result.pop("admin_evaluation_experience_min_years")
        exp_max = result.pop("admin_evaluation_experience_max_years")
        alertable = result.pop("admin_alertable")
        alertability_reasons_json = result.pop("admin_alertability_reasons_json")
    else:
        result["likely_match"] = bool(result.pop("likely_match") or 0)
        result["match_score"] = int(result.pop("match_score") or 0)
        match_reasons_json = result.pop("match_reasons_json")
        exp_min = result.pop("evaluation_experience_min_years")
        exp_max = result.pop("evaluation_experience_max_years")
        alertable = result.pop("evaluation_alertable")
        alertability_reasons_json = result.pop("evaluation_alertability_reasons_json")
    for field in (
        "evaluation_experience_min_years", "evaluation_experience_max_years",
        "evaluation_alertable", "evaluation_alertability_reasons_json",
        "admin_likely_match", "admin_match_score", "admin_match_reasons_json",
        "admin_evaluation_experience_min_years", "admin_evaluation_experience_max_years",
        "admin_alertable", "admin_alertability_reasons_json",
    ):
        result.pop(field, None)
    result["alertable"] = bool(alertable or 0)
    try:
        result["alertability_reasons"] = json.loads(alertability_reasons_json or "[]")
    except (TypeError, json.JSONDecodeError):
        result["alertability_reasons"] = []
    if result["source"] != "instahyre":
        result["experience_min_years"] = exp_min if exp_min is not None else result.get("experience_min_years")
        result["experience_max_years"] = exp_max if exp_max is not None else result.get("experience_max_years")
    result["experience_provenance"] = result.get("experience_provenance") or "unknown"
    result["experience_confidence"] = result.get("experience_confidence") or "unknown"
    if result["experience_provenance"] == "unknown":
        inferred_experience = _experience_provenance_details(result)
        result["experience_provenance"] = inferred_experience["provenance"]
        result["experience_confidence"] = inferred_experience["confidence"]
        if result["experience_min_years"] is None:
            result["experience_min_years"] = inferred_experience["min_years"]
        if result["experience_max_years"] is None:
            result["experience_max_years"] = inferred_experience["max_years"]
    try:
        result["match_reasons"] = json.loads(match_reasons_json or "[]")
    except (TypeError, json.JSONDecodeError):
        result["match_reasons"] = []
    return result

def _local_admin_session(request: Request) -> dict[str, Any] | None:
    user = auth.get_session_user(DB_PATH, request.cookies.get(SESSION_COOKIE_NAME, ""))
    return user if user is not None and user["role"] == "admin" else None


@app.get("/admin/login", include_in_schema=False)
def admin_login_page(request: Request):
    if _local_admin_session(request):
        return RedirectResponse("/admin", status_code=303)
    return FileResponse(
        DASHBOARD_PATH / "admin-login.html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/admin", include_in_schema=False)
@app.get("/admin/", include_in_schema=False)
def admin_workspace(request: Request):
    if not _local_admin_session(request):
        return RedirectResponse("/admin/login", status_code=303)
    return FileResponse(DASHBOARD_PATH / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/", include_in_schema=False)
def root():
    # The dashboard shell determines admin/member capabilities from the session.
    # Serving it directly avoids a same-origin redirect on every admin page load.
    return FileResponse(DASHBOARD_PATH / "index.html", headers={"Cache-Control": "no-cache"})


if DASHBOARD_PATH.exists():
    app.mount("/dashboard", StaticFiles(directory=DASHBOARD_PATH, html=True), name="dashboard")
