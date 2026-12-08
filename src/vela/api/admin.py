"""Admin/ops endpoints. Every route is audited."""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from .. import db
from ..config import settings
from ..errors import ApiError
from ..ids import parse_uuid
from ..ingest.runner import ingest_source
from ..notifications import enqueue_email
from ..security import require_admin

router = APIRouter(prefix="/v1/admin", tags=["admin"])

SOURCE_KINDS = {"ats", "board", "company_site", "partner", "manual"}


class FlagIn(BaseModel):
    reason: str = "manual"


class SourceIn(BaseModel):
    kind: str
    name: str
    config: dict[str, Any] = {}
    ttl_hours: int = 72
    interval_hours: int = 0
    active: bool = True


class SourcePatch(BaseModel):
    kind: str | None = None
    name: str | None = None
    config: dict[str, Any] | None = None
    ttl_hours: int | None = None
    interval_hours: int | None = None
    active: bool | None = None


class OrgIn(BaseModel):
    name: str
    domain: str | None = None


class InviteIn(BaseModel):
    email: str
    role: str = "owner"
    ttl_days: int = 7


def _maybe_uuid(value: str) -> Any | None:
    try:
        return parse_uuid(value, "id")
    except ApiError:
        return None


async def _audit(actor: dict, action: str, object_type: str, object_id: str, after: dict) -> None:
    payload = json.loads(json.dumps(dict(after), default=str))
    parsed = _maybe_uuid(str(object_id))
    if parsed is None:
        payload.setdefault("id_ref", str(object_id))
    await db.execute(
        """insert into audit_log
             (actor_type, actor_id, actor_ref, action, object_type, object_id, after)
           values ('admin', null, $1, $2, $3, $4, $5)""",
        str(actor["sub"]),
        action,
        object_type,
        parsed,
        payload,
    )


def _clean_source(body: SourceIn | SourcePatch) -> dict[str, Any]:
    data = body.model_dump(exclude_none=True)
    if "kind" in data and data["kind"] not in SOURCE_KINDS:
        raise ApiError(422, "source-kind", f"kind must be one of {sorted(SOURCE_KINDS)}")
    if "name" in data:
        data["name"] = str(data["name"]).strip()
        if not data["name"]:
            raise ApiError(422, "source-name", "A source name is required")
    if "ttl_hours" in data and not 1 <= int(data["ttl_hours"]) <= 24 * 30:
        raise ApiError(422, "source-ttl", "ttl_hours must be between 1 and 720")
    if "interval_hours" in data and not 0 <= int(data["interval_hours"]) <= 24 * 30:
        raise ApiError(422, "source-interval", "interval_hours must be between 0 and 720")
    return data


@router.get("/sources")
async def list_sources(actor: dict = Depends(require_admin)) -> dict:
    rows = await db.fetch(
        """select s.id, s.kind, s.name, s.config, s.active, s.ttl_hours, s.interval_hours,
                  (select count(*) from job j where j.source_id = s.id and j.status = 'active') as active_jobs,
                  (select max(finished_at) from source_run r where r.source_id = s.id) as last_run,
                  (select errors from source_run r where r.source_id = s.id
                     order by started_at desc limit 1) as last_errors
           from job_source s order by s.name"""
    )
    return {
        "items": [
            {
                "id": str(r["id"]),
                "kind": r["kind"],
                "name": r["name"],
                "config": r["config"] or {},
                "active": r["active"],
                "ttl_hours": r["ttl_hours"],
                "interval_hours": r["interval_hours"],
                "active_jobs": r["active_jobs"],
                "last_run": r["last_run"].isoformat() if r["last_run"] else None,
                "last_errors": r["last_errors"] or [],
            }
            for r in rows
        ]
    }


@router.post("/sources", status_code=201)
async def create_source(body: SourceIn, actor: dict = Depends(require_admin)) -> dict:
    data = _clean_source(body)
    if "kind" not in data:
        raise ApiError(422, "source-kind", "kind is required")
    try:
        row = await db.fetchrow(
            """insert into job_source (kind, name, config, ttl_hours, interval_hours, active)
               values ($1::source_kind, $2, $3, $4, $5, $6)
               returning id, kind, name, config, ttl_hours, interval_hours, active""",
            data["kind"],
            data["name"],
            data.get("config") or {},
            data.get("ttl_hours", 72),
            data.get("interval_hours", 0),
            data.get("active", True),
        )
    except Exception as exc:  # noqa: BLE001 - unique name surfaces as a clean 409
        if "job_source_name_key" in str(exc) or "duplicate key" in str(exc):
            raise ApiError(409, "source-exists", "A source with that name already exists") from exc
        raise
    result = {**dict(row), "id": str(row["id"])}
    await _audit(actor, "source_created", "job_source", str(row["id"]), result)
    return result


@router.patch("/sources/{source_id}")
async def update_source(
    source_id: str, body: SourcePatch, actor: dict = Depends(require_admin)
) -> dict:
    source_id = str(parse_uuid(source_id, "source_id"))
    data = _clean_source(body)
    if not data:
        raise ApiError(422, "source-empty", "Nothing to update")
    sets: list[str] = []
    params: list[Any] = [source_id]
    for key, value in data.items():
        params.append(value)
        cast = "::source_kind" if key == "kind" else ""
        sets.append(f"{key} = ${len(params)}{cast}")
    try:
        row = await db.fetchrow(
            f"""update job_source set {', '.join(sets)} where id = $1
                returning id, kind, name, config, ttl_hours, interval_hours, active""",
            *params,
        )
    except Exception as exc:  # noqa: BLE001 - unique name surfaces as a clean 409
        if "duplicate key" in str(exc):
            raise ApiError(409, "source-exists", "A source with that name already exists") from exc
        raise
    if not row:
        raise ApiError(404, "source-not-found", "Source not found")
    result = {**dict(row), "id": str(row["id"])}
    await _audit(actor, "source_updated", "job_source", source_id, result)
    return result


@router.post("/sources/{source_id}/pause")
async def pause_source(source_id: str, actor: dict = Depends(require_admin)) -> dict:
    return await _set_source_active(source_id, False, actor)


@router.post("/sources/{source_id}/resume")
async def resume_source(source_id: str, actor: dict = Depends(require_admin)) -> dict:
    return await _set_source_active(source_id, True, actor)


async def _set_source_active(source_id: str, active: bool, actor: dict) -> dict:
    source_id = str(parse_uuid(source_id, "source_id"))
    row = await db.fetchrow(
        "update job_source set active = $2 where id = $1 returning id, name, active",
        source_id,
        active,
    )
    if not row:
        raise ApiError(404, "source-not-found", "Source not found")
    await _audit(
        actor, "source_resumed" if active else "source_paused", "job_source", source_id, dict(row)
    )
    return {**dict(row), "id": str(row["id"])}


@router.post("/sources/{source_id}/run")
async def run_source(source_id: str, actor: dict = Depends(require_admin)) -> dict:
    result = await ingest_source(str(parse_uuid(source_id, "source_id")))
    await _audit(actor, "ingest_run", "job_source", source_id, result)
    return result


@router.get("/jobs")
async def admin_jobs(
    status: str = Query(default="flagged"),
    limit: int = Query(default=50, ge=1, le=200),
    actor: dict = Depends(require_admin),
) -> dict:
    rows = await db.fetch(
        """select j.id, j.title, j.status, j.canonical_url, j.last_seen_at,
                  coalesce(c.name, '') as company
           from job j left join company c on c.id = j.company_id
           where j.status = $1 order by j.last_seen_at desc limit $2""",
        status,
        limit,
    )
    return {
        "items": [
            {
                "id": str(r["id"]),
                "title": r["title"],
                "company": r["company"],
                "status": r["status"],
                "url": r["canonical_url"],
                "last_seen_at": r["last_seen_at"].isoformat(),
            }
            for r in rows
        ]
    }


@router.post("/jobs/{job_id}/flag")
async def flag_job(job_id: str, body: FlagIn, actor: dict = Depends(require_admin)) -> dict:
    result = await db.execute(
        "update job set status = 'flagged' where id = $1 and status <> 'flagged'",
        parse_uuid(job_id, "job_id"),
    )
    if result.endswith("0"):
        raise ApiError(404, "job-not-found", "Job not found or already flagged")
    await _audit(actor, "job_flagged", "job", job_id, {"reason": body.reason})
    return {"status": "flagged"}


@router.post("/jobs/{job_id}/restore")
async def restore_job(job_id: str, actor: dict = Depends(require_admin)) -> dict:
    result = await db.execute(
        "update job set status = 'active', last_seen_at = now() where id = $1 and status = 'flagged'",
        parse_uuid(job_id, "job_id"),
    )
    if result.endswith("0"):
        raise ApiError(404, "job-not-found", "Job not found or not flagged")
    await _audit(actor, "job_restored", "job", job_id, {})
    return {"status": "active"}


@router.post("/queue/{job_id}/requeue")
async def requeue_job(job_id: int, actor: dict = Depends(require_admin)) -> dict:
    row = await db.fetchrow(
        """update job_queue
           set completed_at = null, locked_at = null, locked_by = null,
               attempts = 0, run_at = now(), last_error = null, dedupe_key = null
           where id = $1
           returning id, kind, attempts, run_at""",
        job_id,
    )
    if not row:
        raise ApiError(404, "job-not-found", "Queue job not found")
    await _audit(actor, "queue_requeued", "job_queue", str(job_id), dict(row))
    return {**dict(row), "status": "queued"}


@router.get("/audit")
async def audit_log(
    limit: int = Query(default=100, ge=1, le=500),
    action: str | None = Query(default=None),
    actor: dict = Depends(require_admin),
) -> dict:
    rows = await db.fetch(
        """select id, actor_type, actor_id, actor_ref, action, object_type, object_id,
                  before, after, created_at
           from audit_log
           where ($2::text is null or action = $2)
           order by created_at desc limit $1""",
        limit,
        action,
    )
    return {
        "items": [
            {
                **{k: r[k] for k in r.keys() if k not in {"actor_id", "object_id", "created_at"}},
                "actor_id": str(r["actor_id"]) if r["actor_id"] else None,
                "object_id": str(r["object_id"]) if r["object_id"] else None,
                "created_at": r["created_at"].isoformat(),
            }
            for r in rows
        ]
    }


@router.get("/orgs")
async def list_orgs(actor: dict = Depends(require_admin)) -> dict:
    rows = await db.fetch(
        """select o.id, o.name, o.domain, o.created_at,
                  (select count(*) from org_user u where u.org_id = o.id) as users,
                  (select count(*) from org_invite i
                     where i.org_id = o.id and i.accepted_at is null
                       and i.expires_at > now()) as pending_invites,
                  (select count(*) from requisition r where r.org_id = o.id) as requisitions
           from org o order by o.created_at desc"""
    )
    return {
        "items": [
            {
                **{k: r[k] for k in r.keys() if k not in {"id", "created_at"}},
                "id": str(r["id"]),
                "created_at": r["created_at"].isoformat(),
            }
            for r in rows
        ]
    }


@router.post("/orgs", status_code=201)
async def create_org(body: OrgIn, actor: dict = Depends(require_admin)) -> dict:
    name = body.name.strip()
    if not name:
        raise ApiError(422, "org-name", "A company name is required")
    domain = (body.domain or "").strip().lower() or None
    row = await db.fetchrow(
        "insert into org (name, domain) values ($1, $2) returning id, name, domain",
        name,
        domain,
    )
    result = {**dict(row), "id": str(row["id"])}
    await _audit(actor, "org_created", "org", str(row["id"]), result)
    return result


@router.post("/orgs/{org_id}/invites", status_code=201)
async def create_invite(
    org_id: str, body: InviteIn, actor: dict = Depends(require_admin)
) -> dict:
    org_id = str(parse_uuid(org_id, "org_id"))
    org = await db.fetchrow("select id, name from org where id = $1", org_id)
    if not org:
        raise ApiError(404, "org-not-found", "Company not found")
    email = body.email.strip().lower()
    if "@" not in email or " " in email or email.count("@") != 1:
        raise ApiError(422, "invalid-email", "A valid email address is required")
    if body.role not in {"owner", "member"}:
        raise ApiError(422, "invite-role", "role must be owner or member")
    if not 1 <= body.ttl_days <= 30:
        raise ApiError(422, "invite-ttl", "ttl_days must be between 1 and 30")
    existing = await db.fetchrow(
        "select org_id from org_user where email = $1::citext", email
    )
    if existing:
        raise ApiError(
            409,
            "already-member",
            "That email already has a company account; they can sign in directly",
        )

    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    row = await db.fetchrow(
        """insert into org_invite (org_id, email, role, token_hash, invited_by, expires_at)
           values ($1, $2::citext, $3, $4, null, $5)
           returning id, email, role, expires_at""",
        org_id,
        email,
        body.role,
        token_hash,
        datetime.now(UTC) + timedelta(days=body.ttl_days),
    )
    invite_url = settings.app_url(f"/company/join?token={token}")
    await enqueue_email(
        "org_invite",
        {
            "email": email,
            "org_name": org["name"],
            "inviter": str(actor["sub"]),
            "invite_url": invite_url,
        },
    )
    await _audit(
        actor,
        "org_invited",
        "org_invite",
        str(row["id"]),
        {"org_id": org_id, "email": email, "role": body.role},
    )
    return {
        "id": str(row["id"]),
        "org_id": org_id,
        "email": str(row["email"]),
        "role": row["role"],
        "expires_at": row["expires_at"].isoformat(),
        "invite_url": invite_url,
    }


@router.get("/invites")
async def list_invites(actor: dict = Depends(require_admin)) -> dict:
    rows = await db.fetch(
        """select i.id, i.email, i.role, i.expires_at, i.accepted_at, i.created_at,
                  o.id as org_id, o.name as org_name
           from org_invite i join org o on o.id = i.org_id
           order by i.created_at desc limit 200"""
    )
    return {
        "items": [
            {
                **{k: r[k] for k in r.keys() if k not in {"id", "org_id", "expires_at", "accepted_at", "created_at"}},
                "id": str(r["id"]),
                "org_id": str(r["org_id"]),
                "expires_at": r["expires_at"].isoformat(),
                "accepted_at": r["accepted_at"].isoformat() if r["accepted_at"] else None,
                "created_at": r["created_at"].isoformat(),
            }
            for r in rows
        ]
    }


@router.delete("/invites/{invite_id}", status_code=204)
async def revoke_invite(invite_id: str, actor: dict = Depends(require_admin)) -> None:
    invite_id = str(parse_uuid(invite_id, "invite_id"))
    result = await db.execute(
        "delete from org_invite where id = $1 and accepted_at is null", invite_id
    )
    if result.endswith("0"):
        raise ApiError(404, "invite-not-found", "Invite not found or already accepted")
    await _audit(actor, "org_invite_revoked", "org_invite", invite_id, {})


@router.get("/metrics")
async def metrics(actor: dict = Depends(require_admin)) -> dict:
    """A few numbers that make the product's health legible at a glance."""
    row = await db.fetchrow(
        """select
             (select count(*) from candidate where deleted_at is null) as candidates,
             (select count(*) from candidate where searching and digest_enabled) as active_seekers,
             (select count(*) from job where status = 'active') as active_jobs,
             (select count(*) from match_result where direction = 'candidate_job' and delivered_at > now() - interval '7 days') as matches_7d,
             (select count(*) from introduction where state = 'requested') as intros_pending,
             (select count(*) from introduction where state in ('contact_released','hired')) as intros_accepted,
             (select count(*) from introduction where interview_at is not null) as interviews,
             (select count(*) from introduction where outcome = 'hired') as hires,
             (select count(*) from invoice where status = 'issued') as invoices_open,
             (select coalesce(sum(cost_usd::text::numeric), 0) from (
                select props->>'cost_usd' as cost_usd from event where name = 'llm_usage'
                  and created_at > now() - interval '7 days'
             ) e) as llm_cost_7d"""
    )
    return {k: (float(v) if hasattr(v, "as_tuple") else v) for k, v in dict(row).items()}
