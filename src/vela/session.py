"""Web sessions and CSRF.

The browser gets an HttpOnly, SameSite=Lax JWT cookie with `ch=web`. API and MCP bearer
tokens deliberately do not work as cookies, and a cookie cannot be replayed as an API
bearer token because both channels are checked where it matters.

CSRF tokens are derived from the session's `jti`, so they rotate on every login and are
bound to one browser session.
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Any
from urllib.parse import urlsplit

from fastapi import Request, Response

from .config import settings
from .errors import ApiError
from .security import create_token, decode_token


def new_session_token(actor: dict[str, Any]) -> str:
    return create_token(
        str(actor["sub"]),
        actor["typ"],
        org_id=str(actor["org_id"]) if actor.get("org_id") else None,
        channel="web",
    )


def set_session(response: Response, token: str) -> None:
    response.set_cookie(
        settings.session_cookie_name,
        token,
        max_age=settings.jwt_ttl_hours * 3600,
        httponly=True,
        secure=settings.cookie_is_secure,
        samesite="lax",
        path="/",
    )


def clear_session(response: Response) -> None:
    response.delete_cookie(settings.session_cookie_name, path="/")


def session_actor(request: Request) -> dict[str, Any] | None:
    raw = request.cookies.get(settings.session_cookie_name)
    if not raw:
        return None
    try:
        claims = decode_token(raw)
    except ApiError:
        return None
    if claims.get("ch") != "web":
        return None
    return claims


def csrf_token(actor: dict[str, Any] | None) -> str:
    if not actor:
        return ""
    payload = f"csrf|{actor['sub']}|{actor.get('jti', '')}".encode()
    return hmac.new(settings.jwt_secret.encode(), payload, hashlib.sha256).hexdigest()[:40]


def verify_csrf(actor: dict[str, Any] | None, token: str | None) -> None:
    expected = csrf_token(actor)
    if not expected or not token or not hmac.compare_digest(expected, token):
        raise ApiError(403, "csrf", "The form expired. Refresh the page and try again.")


def safe_next(value: str | None, default: str = "/app") -> str:
    """Only relative, same-origin paths. Blocks `//evil.com` and `https://evil.com`."""
    if not value:
        return default
    parts = urlsplit(value)
    if parts.scheme or parts.netloc:
        return default
    if not value.startswith("/") or value.startswith("//"):
        return default
    return value
