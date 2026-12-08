"""Fixed-window rate limiting backed by Postgres.

The goal is abuse control, not precise traffic shaping. Windows are aligned so concurrent
processes share the same row; the increment is a single atomic upsert. Keys are HMACs of
the identity, so raw IP addresses never land in this table.

`trusted_proxy_headers` is off by default: trusting `X-Forwarded-For` from the open
internet lets a caller choose their own rate-limit bucket.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import time
from dataclasses import dataclass

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import db
from .config import settings

BYPASS_PREFIXES = (
    "/health",
    "/metrics",
    "/static",
    "/docs",
    "/redoc",
    "/openapi.json",
    "/favicon",
    "/.well-known",
)


@dataclass(frozen=True)
class Limit:
    scope: str
    max_requests: int
    window_seconds: int


def bucket_start(now: float, window_seconds: int) -> float:
    return math.floor(now / window_seconds) * window_seconds


def client_ip(request: Request) -> str:
    if settings.trusted_proxy_headers:
        forwarded = request.headers.get("x-forwarded-for") or ""
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def identity(request: Request) -> str:
    """Prefer a token identity; fall back to the client address."""
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        token = auth.split(" ", 1)[1].strip()
        return "token:" + hashlib.sha256(token.encode()).hexdigest()[:32]
    cookie = request.cookies.get(settings.session_cookie_name)
    if cookie:
        return "session:" + hashlib.sha256(cookie.encode()).hexdigest()[:32]
    return "ip:" + client_ip(request)


def hashed_key(scope: str, who: str) -> str:
    payload = f"{scope}|{who}".encode()
    return hmac.new(settings.jwt_secret.encode(), payload, hashlib.sha256).hexdigest()


def limit_for_path(path: str) -> Limit:
    if path.startswith("/v1/auth/"):
        return Limit("auth", settings.rate_limit_auth_per_hour, 3600)
    if path.startswith("/mcp"):
        return Limit("mcp", settings.rate_limit_mcp_per_minute, 60)
    return Limit("api", settings.rate_limit_per_minute, 60)


async def hit(scope: str, who: str, max_requests: int, window_seconds: int) -> int:
    """Increment and return seconds to wait (0 = allowed)."""
    now = time.time()
    start = bucket_start(now, window_seconds)
    count = await db.fetchval(
        """insert into rate_limit (key, window_start, count) values ($1, to_timestamp($2), 1)
           on conflict (key, window_start)
           do update set count = rate_limit.count + 1
           returning count""",
        hashed_key(scope, who),
        start,
    )
    if count is None or count <= max_requests:
        return 0
    return max(1, int(start + window_seconds - now))


def _response(retry_after: int, request: Request) -> JSONResponse | HTMLResponse:
    if "text/html" in (request.headers.get("accept") or ""):
        return HTMLResponse(
            "<!doctype html><meta charset=utf-8><title>Slow down</title>"
            "<body style='font-family:system-ui;max-width:32rem;margin:10vh auto;padding:1rem'>"
            "<h1>Too many requests</h1><p>Try again in a moment.</p></body>",
            status_code=429,
            headers={"Retry-After": str(retry_after)},
        )
    return JSONResponse(
        {
            "type": "https://vela.example/problems/rate-limited",
            "title": "Too many requests",
            "status": 429,
            "detail": f"Retry in {retry_after} seconds.",
        },
        status_code=429,
        headers={"Retry-After": str(retry_after)},
        media_type="application/problem+json",
    )


async def middleware(request: Request, call_next):
    path = request.url.path
    if not settings.rate_limit_enabled or path.startswith(BYPASS_PREFIXES):
        return await call_next(request)
    limit = limit_for_path(path)
    try:
        retry_after = await hit(limit.scope, identity(request), limit.max_requests, limit.window_seconds)
    except Exception:  # noqa: BLE001 - a database blip must not take down the site
        return await call_next(request)
    if retry_after:
        return _response(retry_after, request)
    return await call_next(request)


async def purge_old(retention_hours: int = 48) -> int:
    result = await db.execute(
        "delete from rate_limit where window_start < now() - ($1 || ' hours')::interval",
        str(retention_hours),
    )
    return int(result.split()[-1]) if result else 0
