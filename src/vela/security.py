"""Authentication: email OTP for humans, scoped JWTs for humans and agents."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import Depends, Header
from jose import JWTError, jwt

from .config import settings
from .errors import ApiError

TokenType = Literal["candidate", "org_user", "admin"]
Channel = Literal["api", "web", "mcp"]

ALGORITHM = "HS256"


def hash_otp(code: str) -> str:
    return hmac.new(settings.otp_pepper.encode(), code.encode(), hashlib.sha256).hexdigest()


def new_otp() -> tuple[str, str]:
    """Return (plaintext_code, stored_hash). Six digits, leading zeros allowed."""
    code = f"{secrets.randbelow(1_000_000):06d}"
    return code, hash_otp(code)


def create_token(
    subject: str,
    typ: TokenType,
    *,
    org_id: str | None = None,
    scopes: list[str] | None = None,
    ttl_hours: int | None = None,
    channel: Channel = "api",
    ttl_seconds: int | None = None,
) -> str:
    now = datetime.now(UTC)
    expires = now + (
        timedelta(seconds=ttl_seconds)
        if ttl_seconds is not None
        else timedelta(hours=ttl_hours or settings.jwt_ttl_hours)
    )
    payload: dict[str, Any] = {
        "sub": subject,
        "typ": typ,
        "iat": int(now.timestamp()),
        "exp": int(expires.timestamp()),
        "scopes": scopes or [],
        "ch": channel,
        "jti": secrets.token_urlsafe(16),
        "iss": settings.public_base_url.rstrip("/"),
    }
    if org_id:
        payload["org_id"] = org_id
    return jwt.encode(payload, settings.jwt_secret, algorithm=ALGORITHM)


def decode_token(token: str) -> dict[str, Any]:
    try:
        claims: dict[str, Any] = jwt.decode(token, settings.jwt_secret, algorithms=[ALGORITHM])
    except JWTError as exc:
        raise ApiError(401, "invalid-token", "Token is invalid or expired") from exc
    if claims.get("typ") not in {"candidate", "org_user", "admin"}:
        raise ApiError(401, "invalid-token", "Unknown token type")
    try:
        # Candidate and company subjects are UUIDs. Admin subjects are operator emails.
        if claims.get("typ") != "admin":
            claims["sub"] = uuid.UUID(str(claims["sub"]))
        if claims.get("org_id"):
            claims["org_id"] = uuid.UUID(str(claims["org_id"]))
    except (KeyError, ValueError) as exc:
        raise ApiError(401, "invalid-token", "Token subject is malformed") from exc
    return claims


def actor_from_header(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """FastAPI dependency: parse `Authorization: Bearer <jwt>` into an actor dict."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise ApiError(401, "missing-token", "Authorization header with a bearer token is required")
    return decode_token(authorization.split(" ", 1)[1].strip())


def require_candidate(actor: dict[str, Any] = Depends(actor_from_header)) -> dict[str, Any]:
    if actor["typ"] != "candidate":
        raise ApiError(403, "wrong-actor", "This endpoint is for candidates")
    return actor


def require_org(actor: dict[str, Any] = Depends(actor_from_header)) -> dict[str, Any]:
    if actor["typ"] != "org_user" or not actor.get("org_id"):
        raise ApiError(403, "wrong-actor", "This endpoint is for company users")
    return actor


def require_admin(actor: dict[str, Any] = Depends(actor_from_header)) -> dict[str, Any]:
    if actor["typ"] != "admin":
        raise ApiError(403, "wrong-actor", "Admin only")
    return actor


def require_scope(actor: dict[str, Any], scope: str) -> None:
    """Agent tokens carry explicit scopes; human tokens carry none and pass by default."""
    scopes = actor.get("scopes") or []
    if scopes and scope not in scopes:
        raise ApiError(403, "missing-scope", f"Token lacks scope {scope}")
