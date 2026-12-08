"""Email OTP authentication.

No passwords and no social login. OTPs are scoped to an audience (`candidate`, `org`,
`admin`) so a code minted for one surface cannot authenticate another. The response is
always the same for an unknown company/admin address: we never confirm whether an email
is registered.
"""

from __future__ import annotations

import hmac
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel

from .. import db
from ..config import settings
from ..errors import ApiError
from ..notifications import enqueue_email
from ..security import create_token, hash_otp, new_otp

Audience = Literal["candidate", "org", "admin"]

router = APIRouter(prefix="/v1/auth", tags=["auth"])

OTP_TTL = timedelta(minutes=settings.otp_ttl_minutes)
OTP_MAX_ATTEMPTS = settings.otp_max_attempts


class OtpRequest(BaseModel):
    email: str
    audience: Audience = "candidate"


class OtpVerify(BaseModel):
    email: str
    code: str
    audience: Audience = "candidate"


def valid_email(email: str) -> str:
    email = email.strip().lower()
    if "@" not in email or len(email) > 254 or " " in email or email.count("@") != 1:
        raise ApiError(422, "invalid-email", "A valid email address is required")
    local, domain = email.split("@")
    if not local or "." not in domain:
        raise ApiError(422, "invalid-email", "A valid email address is required")
    return email


async def _org_user(email: str):
    return await db.fetchrow(
        "select id, org_id, email, name, role from org_user where email = $1::citext", email
    )


async def _pending_invite(email: str):
    return await db.fetchrow(
        """select i.id, i.org_id, i.role, i.expires_at, o.name as org_name
           from org_invite i join org o on o.id = i.org_id
           where i.email = $1::citext and i.accepted_at is null and i.expires_at > now()
           order by i.created_at desc limit 1""",
        email,
    )


async def accept_pending_invite(email: str):
    """Create (or return) the org_user for a pending invite.

    Signing in proves control of the invited inbox, so the emailed OTP is the acceptance
    proof. The token in the invite link is a convenience, not a second secret to protect.
    """
    async with db.transaction() as conn:
        invite = await conn.fetchrow(
            """select id, org_id, role from org_invite
               where email = $1::citext and accepted_at is null and expires_at > now()
               order by created_at desc limit 1
               for update""",
            email,
        )
        if not invite:
            return None
        user = await conn.fetchrow(
            """insert into org_user (org_id, email, name, role)
               values ($1, $2::citext, null, $3)
               on conflict (email) do update
                 set org_id = excluded.org_id, role = excluded.role
               returning id, org_id, email, name, role""",
            invite["org_id"],
            email,
            invite["role"],
        )
        await conn.execute(
            "update org_invite set accepted_at = now(), accepted_by = $2 where id = $1",
            invite["id"],
            user["id"],
        )
        return user


async def issue_otp(email: str, audience: Audience = "candidate") -> None:
    email = valid_email(email)
    if audience == "admin" and email not in settings.admin_email_set:
        return  # silent: no account enumeration
    if audience == "org" and not await _org_user(email) and not await _pending_invite(email):
        return

    recent = await db.fetchval(
        """select count(*) from login_otp
           where email = $1::citext and audience = $2 and created_at > now() - interval '1 hour'""",
        email,
        audience,
    )
    if recent >= 5:
        raise ApiError(429, "otp-rate-limited", "Too many codes requested; try again later")

    code, code_hash = new_otp()
    await db.execute(
        """insert into login_otp (email, code_hash, audience, expires_at)
           values ($1::citext, $2, $3, $4)""",
        email,
        code_hash,
        audience,
        datetime.now(UTC) + OTP_TTL,
    )
    await enqueue_email(
        "otp",
        {
            "email": email,
            "code": code,
            "minutes": settings.otp_ttl_minutes,
            "audience": audience,
        },
    )
    if settings.is_dev and settings.email_backend == "log":
        print(f"[otp] {audience} {email} -> {code} (or DEV_OTP_CODE={settings.dev_otp_code})")


async def authenticate(email: str, code: str, audience: Audience = "candidate") -> dict:
    email = valid_email(email)
    row = await db.fetchrow(
        """select id, code_hash, attempts from login_otp
           where email = $1::citext and audience = $2
             and consumed_at is null and expires_at > now()
           order by created_at desc limit 1""",
        email,
        audience,
    )
    if not row:
        raise ApiError(401, "otp-invalid", "Code is invalid or expired")
    if row["attempts"] >= OTP_MAX_ATTEMPTS:
        raise ApiError(429, "otp-attempts", "Too many attempts for this code")
    dev_ok = settings.is_dev and code == settings.dev_otp_code
    if not dev_ok and not hmac.compare_digest(row["code_hash"], hash_otp(code)):
        await db.execute("update login_otp set attempts = attempts + 1 where id = $1", row["id"])
        raise ApiError(401, "otp-invalid", "Code is invalid or expired")

    await db.execute("update login_otp set consumed_at = now() where id = $1", row["id"])

    if audience == "candidate":
        candidate = await db.fetchrow(
            """insert into candidate (email) values ($1::citext)
               on conflict (email) do update set updated_at = now()
               returning id, name, headline, searching""",
            email,
        )
        token = create_token(str(candidate["id"]), "candidate")
        return {
            "access_token": token,
            "token_type": "bearer",
            "expires_in": settings.jwt_ttl_hours * 3600,
            "candidate": {
                "id": str(candidate["id"]),
                "name": candidate["name"],
                "headline": candidate["headline"],
            },
        }

    if audience == "org":
        user = await _org_user(email) or await accept_pending_invite(email)
        if not user:
            raise ApiError(401, "otp-invalid", "Code is invalid or expired")
        token = create_token(str(user["id"]), "org_user", org_id=str(user["org_id"]))
        return {
            "access_token": token,
            "token_type": "bearer",
            "expires_in": settings.jwt_ttl_hours * 3600,
            "org": {
                "org_id": str(user["org_id"]),
                "org_user_id": str(user["id"]),
                "name": user["name"],
                "role": user["role"],
            },
        }

    if email not in settings.admin_email_set:
        raise ApiError(401, "otp-invalid", "Code is invalid or expired")
    token = create_token(email, "admin")
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": settings.jwt_ttl_hours * 3600,
        "admin": {"email": email},
    }


@router.post("/otp/request", status_code=204)
async def request_otp(body: OtpRequest) -> None:
    await issue_otp(body.email, body.audience)
    # Always 204: never confirm whether the address is known.


@router.post("/otp/verify")
async def verify_otp(body: OtpVerify) -> dict:
    return await authenticate(body.email, body.code, body.audience)


# ---------------------------------------------------------------------- dev helpers


@router.get("/dev-token")
async def dev_token(
    email: str = Query(...), audience: Audience = Query(default="candidate")
) -> dict:
    """Dev-only shortcut so the demo does not need an inbox. Disabled outside dev."""
    if not settings.is_dev:
        raise ApiError(404, "not-found", "Not found")
    email = valid_email(email)
    if audience == "candidate":
        candidate = await db.fetchrow(
            """insert into candidate (email) values ($1::citext)
               on conflict (email) do update set updated_at = now()
               returning id, name""",
            email,
        )
        return {
            "access_token": create_token(str(candidate["id"]), "candidate"),
            "token_type": "bearer",
            "candidate_id": str(candidate["id"]),
        }
    if audience == "org":
        user = await _org_user(email)
        if not user:
            raise ApiError(404, "org-user-not-found", "No company user with that email")
        return {
            "access_token": create_token(
                str(user["id"]), "org_user", org_id=str(user["org_id"])
            ),
            "token_type": "bearer",
            "org_id": str(user["org_id"]),
        }
    if email not in settings.admin_email_set:
        raise ApiError(403, "not-admin", "That email is not an operator")
    return {
        "access_token": create_token(email, "admin"),
        "token_type": "bearer",
        "admin": email,
    }
