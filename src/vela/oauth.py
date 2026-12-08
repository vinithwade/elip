"""Minimal OAuth 2.0 authorization server for remote MCP clients.

Remote MCP clients are public clients (desktop apps, hosted agents) with no place to hide
a secret, so this implements the authorization-code flow with mandatory PKCE S256 and no
client secret. Access tokens are short-lived scoped JWTs; refresh tokens are opaque and
stored only as hashes.

Scopes are deliberately narrow: `jobs:read`, `profile:read`, `prefs:write`,
`resume:write`. Nothing here can apply, contact a company, or delete a profile.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode, urlsplit

from . import db
from .config import settings
from .security import create_token, decode_token

DEFAULT_SCOPES = ["jobs:read", "profile:read", "prefs:write", "resume:write"]
ALLOWED_SCOPES = set(DEFAULT_SCOPES)
CODE_TTL = timedelta(minutes=10)


class OAuthError(ValueError):
    def __init__(self, error: str, description: str = "") -> None:
        self.error = error
        self.description = description
        super().__init__(description or error)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def parse_scopes(raw: str | None, *, fallback: list[str] | None = None) -> list[str]:
    requested = [s for s in (raw or "").split() if s]
    if not requested:
        return list(fallback or DEFAULT_SCOPES)
    unknown = set(requested) - ALLOWED_SCOPES
    if unknown:
        raise OAuthError("invalid_scope", f"unsupported scopes: {', '.join(sorted(unknown))}")
    return requested


def verify_pkce(verifier: str, challenge: str) -> bool:
    if not verifier or not challenge:
        return False
    digest = hashlib.sha256(verifier.encode()).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return secrets.compare_digest(computed, challenge)


def validate_redirect(raw: str) -> str:
    parts = urlsplit(raw or "")
    if parts.scheme not in {"https", "http"} or not parts.netloc:
        raise OAuthError("invalid_request", "redirect_uri must be an absolute http(s) URL")
    if parts.scheme == "http" and parts.hostname not in {"localhost", "127.0.0.1"}:
        raise OAuthError("invalid_request", "http redirects are only allowed for localhost")
    if parts.fragment:
        raise OAuthError("invalid_request", "redirect_uri must not contain a fragment")
    return raw


async def create_client(name: str, redirect_uris: list[str]) -> dict[str, Any]:
    if not name.strip() or len(name) > 200:
        raise OAuthError("invalid_client_metadata", "client_name is required")
    uris = [validate_redirect(u) for u in redirect_uris]
    if not uris:
        raise OAuthError("invalid_client_metadata", "at least one redirect_uri is required")
    if len(uris) > 10:
        raise OAuthError("invalid_client_metadata", "at most 10 redirect URIs")
    row = await db.fetchrow(
        "insert into oauth_client (client_name, redirect_uris) values ($1, $2) returning id",
        name.strip()[:200],
        uris,
    )
    return {
        "client_id": str(row["id"]),
        "client_name": name.strip()[:200],
        "redirect_uris": uris,
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }


async def get_client(client_id: str) -> dict[str, Any] | None:
    try:
        cid = uuid.UUID(str(client_id))
    except ValueError:
        return None
    row = await db.fetchrow(
        "select id, client_name, redirect_uris from oauth_client where id = $1", cid
    )
    return dict(row) if row else None


async def issue_code(
    *,
    client_id: str,
    candidate_id: str,
    redirect_uri: str,
    scopes: list[str],
    code_challenge: str,
) -> str:
    client = await get_client(client_id)
    if not client:
        raise OAuthError("invalid_client", "unknown client")
    if redirect_uri not in client["redirect_uris"]:
        raise OAuthError("invalid_request", "redirect_uri is not registered for this client")
    if len(code_challenge) < 43:
        raise OAuthError("invalid_request", "PKCE code_challenge is required (S256)")
    code = secrets.token_urlsafe(40)
    await db.execute(
        """insert into oauth_code
             (code_hash, client_id, candidate_id, scopes, redirect_uri, code_challenge, expires_at)
           values ($1, $2, $3, $4, $5, $6, $7)""",
        _hash(code),
        client["id"],
        uuid.UUID(str(candidate_id)),
        scopes,
        redirect_uri,
        code_challenge,
        datetime.now(UTC) + CODE_TTL,
    )
    await db.execute("update oauth_client set last_used_at = now() where id = $1", client["id"])
    return code


async def _issue_tokens(
    client_id: uuid.UUID, candidate_id: uuid.UUID, scopes: list[str]
) -> dict[str, Any]:
    access = create_token(
        str(candidate_id),
        "candidate",
        scopes=scopes,
        channel="mcp",
        ttl_seconds=settings.oauth_access_ttl_minutes * 60,
    )
    refresh = secrets.token_urlsafe(48)
    await db.execute(
        """insert into oauth_refresh (token_hash, client_id, candidate_id, scopes, expires_at)
           values ($1, $2, $3, $4, $5)""",
        _hash(refresh),
        client_id,
        candidate_id,
        scopes,
        datetime.now(UTC) + timedelta(days=settings.oauth_refresh_ttl_days),
    )
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": settings.oauth_access_ttl_minutes * 60,
        "refresh_token": refresh,
        "scope": " ".join(scopes),
    }


async def exchange_code(
    *, code: str, client_id: str, redirect_uri: str, code_verifier: str
) -> dict[str, Any]:
    client = await get_client(client_id)
    if not client:
        raise OAuthError("invalid_client", "unknown client")
    row = await db.fetchrow(
        """select id, client_id, candidate_id, scopes, redirect_uri, code_challenge,
                  expires_at, consumed_at
           from oauth_code where code_hash = $1""",
        _hash(code or ""),
    )
    if not row:
        raise OAuthError("invalid_grant", "authorization code is invalid")
    if row["consumed_at"]:
        # Replay: revoke everything minted for this client and fail closed.
        await db.execute(
            "update oauth_refresh set revoked_at = now() where client_id = $1 and revoked_at is null",
            row["client_id"],
        )
        raise OAuthError("invalid_grant", "authorization code was already used")
    if row["client_id"] != client["id"]:
        raise OAuthError("invalid_grant", "authorization code was issued to another client")
    if row["expires_at"] < datetime.now(UTC):
        raise OAuthError("invalid_grant", "authorization code expired")
    if row["redirect_uri"] != redirect_uri:
        raise OAuthError("invalid_grant", "redirect_uri does not match")
    if not verify_pkce(code_verifier, row["code_challenge"]):
        raise OAuthError("invalid_grant", "PKCE verification failed")

    # Consume atomically. Two concurrent exchanges must not both mint tokens.
    consumed = await db.fetchval(
        """update oauth_code set consumed_at = now()
           where id = $1 and consumed_at is null
           returning id""",
        row["id"],
    )
    if not consumed:
        await db.execute(
            "update oauth_refresh set revoked_at = now() where client_id = $1 and revoked_at is null",
            row["client_id"],
        )
        raise OAuthError("invalid_grant", "authorization code was already used")
    return await _issue_tokens(row["client_id"], row["candidate_id"], list(row["scopes"]))


async def exchange_refresh(*, refresh_token: str, client_id: str) -> dict[str, Any]:
    client = await get_client(client_id)
    if not client:
        raise OAuthError("invalid_client", "unknown client")
    row = await db.fetchrow(
        """select id, client_id, candidate_id, scopes, expires_at, revoked_at
           from oauth_refresh where token_hash = $1""",
        _hash(refresh_token or ""),
    )
    if (
        not row
        or row["revoked_at"]
        or row["expires_at"] < datetime.now(UTC)
        or row["client_id"] != client["id"]
    ):
        raise OAuthError("invalid_grant", "refresh token is invalid")
    # Rotate: old token is revoked as the new one is issued.
    await db.execute("update oauth_refresh set revoked_at = now() where id = $1", row["id"])
    return await _issue_tokens(row["client_id"], row["candidate_id"], list(row["scopes"]))


async def remember_consent(client_id: str, candidate_id: str, scopes: list[str]) -> None:
    await db.execute(
        """insert into oauth_consent (client_id, candidate_id, scopes, granted_at, revoked_at)
           values ($1, $2, $3, now(), null)
           on conflict (client_id, candidate_id)
           do update set scopes = excluded.scopes, granted_at = now(), revoked_at = null""",
        uuid.UUID(str(client_id)),
        uuid.UUID(str(candidate_id)),
        scopes,
    )


async def consented_scopes(client_id: str, candidate_id: str) -> list[str] | None:
    row = await db.fetchrow(
        """select scopes from oauth_consent
           where client_id = $1 and candidate_id = $2 and revoked_at is null""",
        uuid.UUID(str(client_id)),
        uuid.UUID(str(candidate_id)),
    )
    return list(row["scopes"]) if row else None


async def revoke_consent(client_id: str, candidate_id: str) -> None:
    await db.execute(
        """update oauth_consent set revoked_at = now()
           where client_id = $1 and candidate_id = $2""",
        uuid.UUID(str(client_id)),
        uuid.UUID(str(candidate_id)),
    )
    await db.execute(
        """update oauth_refresh set revoked_at = now()
           where client_id = $1 and candidate_id = $2 and revoked_at is null""",
        uuid.UUID(str(client_id)),
        uuid.UUID(str(candidate_id)),
    )


async def list_grants(candidate_id: str) -> list[dict[str, Any]]:
    rows = await db.fetch(
        """select c.id, c.client_name, g.scopes, g.granted_at
           from oauth_consent g join oauth_client c on c.id = g.client_id
           where g.candidate_id = $1 and g.revoked_at is null
           order by g.granted_at desc""",
        uuid.UUID(str(candidate_id)),
    )
    return [
        {
            "client_id": str(r["id"]),
            "client_name": r["client_name"],
            "scopes": list(r["scopes"]),
            "granted_at": r["granted_at"].isoformat(),
        }
        for r in rows
    ]


def redirect_with(uri: str, params: dict[str, Any]) -> str:
    sep = "&" if urlsplit(uri).query else "?"
    return f"{uri}{sep}{urlencode(params)}"


def token_claims(access_token: str) -> dict[str, Any]:
    return decode_token(access_token)


def bearer_candidate(access_token: str) -> uuid.UUID:
    claims = decode_token(access_token)
    if claims.get("typ") != "candidate":
        raise OAuthError("invalid_token", "not a candidate token")
    return claims["sub"]
