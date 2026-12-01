"""Shared PostHog client configuration for the FastAPI application."""

import atexit
import builtins
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from posthog import Posthog

log = logging.getLogger(__name__)
_SOURCE_FILES = {p.name for p in Path(__file__).resolve().parent.glob('*.py')}
_EXCEPTION_TYPES = {name for name, value in vars(builtins).items() if isinstance(value, type) and issubclass(value, BaseException)}


def exception_capture_enabled() -> bool:
    return os.getenv("POSTHOG_DEV_EXCEPTION_AUTOCAPTURE", "").strip().lower() == "true"


def posthog_config() -> tuple[str, str] | None:
    """Accept only credential-free ingestion URLs with transport encryption."""
    token = os.getenv("POSTHOG_PROJECT_TOKEN", "").strip()
    host = os.getenv("POSTHOG_HOST", "").strip().rstrip("/")
    if not token or not host:
        return None
    try:
        url = urlsplit(host)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.password is not None or url.query or url.fragment or url.path
                or url.port is not None and not 1 <= url.port <= 65535):
            raise ValueError("invalid host")
    except ValueError:
        log.warning("PostHog host is invalid; telemetry is disabled")
        return None
    return token, host


def _sanitize_event(event: dict) -> dict | None:
    if event.get("event") == "$exception":
        properties = event.get("properties")
        if not isinstance(properties, dict) or not isinstance(properties.get("$exception_list"), list):
            return None
        sanitized = []
        for item in properties["$exception_list"]:
            if not isinstance(item, dict):
                return None
            name = item.get("type")
            safe = {"type": name if isinstance(name, str) and name in _EXCEPTION_TYPES else "Exception", "value": "[redacted]"}
            stack = item.get("stacktrace")
            if isinstance(stack, dict) and isinstance(stack.get("frames"), list):
                frames = []
                for frame in stack["frames"]:
                    if not isinstance(frame, dict):
                        continue
                    filename = str(frame.get("filename", "")).replace("\\", "/").split("/")[-1]
                    if filename not in _SOURCE_FILES:
                        continue
                    clean = {"filename": filename}
                    if type(frame.get("lineno")) is int and 0 < frame["lineno"] < 1000000:
                        clean["lineno"] = frame["lineno"]
                    frames.append(clean)
                safe["stacktrace"] = {"type": "raw", "frames": frames}
            sanitized.append(safe)
        event["properties"] = {"$exception_list": sanitized, "$exception_level": "error", "$geoip_disable": True}
        event["distinct_id"] = str(uuid4())
        return {k: v for k, v in event.items() if k in {"event", "properties", "distinct_id", "timestamp", "uuid"}}
    # radar's identification currently supplies email; only retain the reviewed role.
    properties = event.get("properties")
    if isinstance(properties, dict):
        for key in ("$ip", "$current_url", "$request_path", "$user_agent", "$raw_user_agent"):
            properties.pop(key, None)
    for container in (event, event.get("properties", {})):
        if isinstance(container, dict) and isinstance(container.get("$set"), dict):
            container["$set"] = {k: v for k, v in container["$set"].items() if k == "role"}
    return event


def create_posthog_client() -> Posthog | None:
    """Create the process-wide client when PostHog is configured."""
    config = posthog_config()
    if config is None:
        return None
    try:
        client = Posthog(
            config[0], host=config[1], enable_exception_autocapture=exception_capture_enabled(),
            privacy_mode=True, before_send=_sanitize_event, capture_exception_code_variables=False,
        )
    except Exception:
        log.warning("PostHog client setup failed; telemetry is disabled")
        return None
    atexit.register(client.shutdown)
    return client


posthog_client = create_posthog_client()
