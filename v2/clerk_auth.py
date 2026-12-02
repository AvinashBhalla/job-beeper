"""Clerk session-token verification for the same-origin FastAPI application."""
from __future__ import annotations

import base64
import os
from functools import lru_cache
from typing import Any
from urllib.parse import urlparse

import jwt
from jwt import PyJWKClient


def _frontend_api(publishable_key: str) -> str:
    try:
        encoded = publishable_key.split("_", 2)[2]
        encoded += "=" * (-len(encoded) % 4)
        value = base64.b64decode(encoded).decode("ascii").rstrip("$").strip()
    except (IndexError, ValueError, UnicodeDecodeError) as exc:
        raise ValueError("Clerk publishable key is invalid.") from exc
    parsed = urlparse("https://" + value)
    if not parsed.hostname or parsed.path or parsed.query or parsed.fragment:
        raise ValueError("Clerk publishable key is invalid.")
    return parsed.netloc


def publishable_key() -> str:
    return os.getenv("CLERK_PUBLISHABLE_KEY", "").strip()


def frontend_api() -> str:
    key = publishable_key()
    return _frontend_api(key) if key else ""


@lru_cache(maxsize=4)
def _jwks_client(domain: str) -> PyJWKClient:
    # Keep ordinary session checks local and bound the first request after a
    # cache refresh. An unavailable Clerk JWKS endpoint must not hold up the
    # dashboard's auth bootstrap for the library's 30-second default timeout.
    return PyJWKClient(
        f"https://{domain}/.well-known/jwks.json",
        cache_jwk_set=True,
        lifespan=3600,
        timeout=5,
    )


def _authorized_parties() -> set[str]:
    configured = os.getenv("CLERK_AUTHORIZED_PARTIES", "")
    if not configured.strip():
        configured = "http://127.0.0.1:8001,http://localhost:8001"
    return {item.strip().rstrip("/") for item in configured.split(",") if item.strip()}


def verify_session_token(token: str) -> dict[str, Any]:
    """Verify signature, issuer, expiry and browser origin for a Clerk session JWT."""
    key = publishable_key()
    if not key:
        raise ValueError("Clerk authentication is not configured.")
    domain = _frontend_api(key)
    signing_key = _jwks_client(domain).get_signing_key_from_jwt(token)
    claims = jwt.decode(
        token,
        signing_key.key,
        algorithms=["RS256"],
        issuer=f"https://{domain}",
        options={"require": ["exp", "iss", "sub"], "verify_aud": False},
        leeway=5,
    )
    if claims.get("azp") not in _authorized_parties():
        raise ValueError("Clerk session origin is not allowed.")
    return claims
