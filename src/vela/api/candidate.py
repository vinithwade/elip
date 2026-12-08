"""Candidate-facing endpoints: profile, resume, preferences, matches, introductions, apply."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .. import db
from ..embeddings import embed, profile_text
from ..errors import ApiError
from ..ids import parse_uuid
from ..notifications import enqueue_email
from ..privacy import cancel_deletion, export_candidate, request_deletion
from ..security import require_candidate, require_scope
from ..services.applications import create_application, list_applications
from ..services.resume import (
    approve_version,
    get_approved_pdf,
    get_original,
    list_resumes,
    store_resume,
    tailor_for_job,
)

router = APIRouter(prefix="/v1/me", tags=["candidate"])


class ProfilePatch(BaseModel):
    name: str | None = None
    headline: str | None = None
    searching: bool | None = None
    digest_enabled: bool | None = None
    digest_hour: int | None = None
    timezone: str | None = None


class ProfileConfirm(BaseModel):
    """Corrections plus an explicit confirmation of the latest parsed snapshot."""

    name: str | None = None
    headline: str | None = None
    location_text: str | None = None
    summary: str | None = None
    titles: list[str] | None = None
    skills: list[str] | None = None


class PreferenceIn(BaseModel):
    kind: str
    value: dict[str, Any]
    is_hard: bool = False


class FeedbackIn(BaseModel):
    feedback: Literal["interesting", "not_for_me", "hidden"]


class IntroResponse(BaseModel):
    accept: bool


class ApplicationIn(BaseModel):
    job_id: str
    resume_version_id: str | None = None


class HiddenCompanyIn(BaseModel):
    company_id: str


class TailorIn(BaseModel):
    job_id: str


class ApproveOpsIn(BaseModel):
    approved_op_ids: list[str]


@router.get("")
async def get_me(actor: dict = Depends(require_candidate)) -> dict:
    row = await db.fetchrow(
        """select c.id, c.email, c.name, c.headline, c.location_text, c.country_code,
                  c.searching, c.digest_enabled, c.digest_hour, c.timezone, c.origin,
                  c.delete_after, c.profile_reviewed_at,
                  coalesce((select max(version) from profile_version p where p.candidate_id = c.id), 0) as profile_version
           from candidate c where c.id = $1 and c.deleted_at is null""",
        actor["sub"],
    )
    if not row:
        raise ApiError(404, "candidate-not-found", "Candidate not found")
    data = dict(row)
    data["id"] = str(data["id"])
    if data.get("delete_after"):
        data["delete_after"] = data["delete_after"].isoformat()
    return data


@router.patch("")
async def patch_me(body: ProfilePatch, actor: dict = Depends(require_candidate)) -> dict:
    fields = body.model_dump(exclude_none=True)
    if not fields:
        return await get_me(actor)
    if "digest_hour" in fields and not 0 <= fields["digest_hour"] <= 23:
        raise ApiError(422, "invalid-digest-hour", "digest_hour must be 0-23")
    allowed = {"name", "headline", "searching", "digest_enabled", "digest_hour", "timezone"}
    sets: list[str] = []
    params: list[Any] = [actor["sub"]]
    for key, value in fields.items():
        if key not in allowed:
            continue
        params.append(value)
        sets.append(f"{key} = ${len(params)}")
    if sets:
        await db.execute(f"update candidate set {', '.join(sets)} where id = $1", *params)
    return await get_me(actor)


def _clean_list(values: list[str] | None, limit: int = 30) -> list[str]:
    seen: list[str] = []
    for value in values or []:
        item = str(value).strip()
        if item and item.lower() not in {v.lower() for v in seen}:
            seen.append(item[:120])
        if len(seen) >= limit:
            break
    return seen


@router.get("/profile")
async def get_profile(actor: dict = Depends(require_candidate)) -> dict:
    """What we heard, so the candidate can correct it before it affects matching."""
    me = await get_me(actor)
    pv = await db.fetchrow(
        """select id, version, facts, summary, source, confirmed_at, created_at
           from profile_version where candidate_id = $1
           order by version desc limit 1""",
        actor["sub"],
    )
    pending = await db.fetchval(
        """select count(*) from preference
           where candidate_id = $1 and revoked_at is null and confirmed_at is null""",
        actor["sub"],
    )
    return {
        "candidate": {
            "name": me.get("name"),
            "headline": me.get("headline"),
            "location_text": me.get("location_text"),
            "profile_reviewed_at": me.get("profile_reviewed_at"),
        },
        "profile": (
            {
                "id": str(pv["id"]),
                "version": pv["version"],
                "facts": pv["facts"],
                "summary": pv["summary"],
                "source": pv["source"],
                "confirmed_at": pv["confirmed_at"].isoformat() if pv["confirmed_at"] else None,
                "created_at": pv["created_at"].isoformat(),
            }
            if pv
            else None
        ),
        "unconfirmed_preferences": pending,
        "confirmed": bool(pv and pv["confirmed_at"]),
    }


@router.post("/profile/confirm")
async def confirm_profile(
    body: ProfileConfirm, actor: dict = Depends(require_candidate)
) -> dict:
    """Apply corrections and mark the snapshot reviewed.

    Corrections create a new immutable `profile_version` with a fresh embedding. Without
    corrections the existing snapshot is confirmed in place. Either way, only confirmed
    snapshots are visible to company shortlists.
    """
    latest = await db.fetchrow(
        """select id, version, facts, summary from profile_version
           where candidate_id = $1 order by version desc limit 1""",
        actor["sub"],
    )
    if latest is None and not (body.titles or body.skills or body.summary):
        raise ApiError(
            422, "profile-empty", "Add a resume or enter at least a title, skill, or summary"
        )
    facts: dict[str, Any] = dict(latest["facts"] or {}) if latest else {}
    summary = body.summary if body.summary is not None else (latest["summary"] if latest else "")
    changed = (
        body.summary is not None
        or body.titles is not None
        or body.skills is not None
        or latest is None
    )
    if body.titles is not None:
        facts["titles"] = _clean_list(body.titles, limit=8)
        changed = True
    if body.skills is not None:
        facts["skills"] = _clean_list(body.skills, limit=40)
        changed = True

    if changed:
        version = await db.fetchval(
            "select coalesce(max(version), 0) + 1 from profile_version where candidate_id = $1",
            actor["sub"],
        )
        vector = await embed(profile_text(facts, summary))
        pv = await db.fetchrow(
            """insert into profile_version
                 (candidate_id, version, facts, summary, embedding, source, confirmed_at)
               values ($1, $2, $3, $4, $5, 'manual', now())
               returning id, version, facts, summary, confirmed_at""",
            actor["sub"],
            version,
            facts,
            summary,
            db.vector(vector),
        )
    else:
        pv = await db.fetchrow(
            """update profile_version set confirmed_at = coalesce(confirmed_at, now())
               where id = $1
               returning id, version, facts, summary, confirmed_at""",
            latest["id"],
        )

    fields: list[str] = ["profile_reviewed_at = now()"]
    params: list[Any] = [actor["sub"]]
    for key in ("name", "headline", "location_text"):
        value = getattr(body, key)
        if value is not None:
            params.append(value.strip() or None)
            fields.append(f"{key} = ${len(params)}")
    await db.execute(
        f"update candidate set {', '.join(fields)} where id = $1", *params
    )
    return {
        "profile_version": pv["version"],
        "confirmed_at": pv["confirmed_at"].isoformat(),
        "facts": pv["facts"],
        "summary": pv["summary"],
        "note": "Confirmed facts can now influence matches. You can revise them any time.",
    }


@router.delete("", status_code=202)
async def delete_me(request: Request, actor: dict = Depends(require_candidate)) -> dict:
    try:
        return await request_deletion(
            str(actor["sub"]), ip=request.client.host if request.client else None
        )
    except ValueError as exc:
        raise ApiError(404, "candidate-not-found", "Candidate not found") from exc


@router.post("/delete/cancel")
async def cancel_my_deletion(actor: dict = Depends(require_candidate)) -> dict:
    if not await cancel_deletion(str(actor["sub"])):
        raise ApiError(404, "deletion-not-found", "No scheduled deletion to cancel")
    return {"status": "cancelled"}


@router.get("/export")
async def export_me(actor: dict = Depends(require_candidate)) -> JSONResponse:
    try:
        data = await export_candidate(str(actor["sub"]))
    except ValueError as exc:
        raise ApiError(404, "candidate-not-found", "Candidate not found") from exc
    return JSONResponse(
        data,
        headers={
            "Content-Disposition": 'attachment; filename="vela-export.json"',
            "Cache-Control": "no-store",
        },
    )


# --------------------------------------------------------------------------- resume


@router.post("/resume")
async def upload_resume(
    file: UploadFile = File(...), actor: dict = Depends(require_candidate)
) -> dict:
    require_scope(actor, "resume:write")
    data = await file.read()
    return await store_resume(
        str(actor["sub"]), file.filename or "resume", file.content_type, data
    )


@router.get("/resume")
async def list_my_resumes(actor: dict = Depends(require_candidate)) -> dict:
    return await list_resumes(str(actor["sub"]))


@router.get("/resume/{resume_id}/original")
async def resume_original(
    resume_id: str, actor: dict = Depends(require_candidate)
) -> Response:
    data, content_type, filename = await get_original(str(actor["sub"]), resume_id)
    return Response(
        data,
        media_type=content_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/resume/tailor")
async def tailor_resume(body: TailorIn, actor: dict = Depends(require_candidate)) -> dict:
    require_scope(actor, "resume:write")
    return await tailor_for_job(str(actor["sub"]), body.job_id)


@router.post("/resume/{resume_id}/versions/{version}/approve")
async def approve_ops(
    resume_id: str, version: int, body: ApproveOpsIn, actor: dict = Depends(require_candidate)
) -> dict:
    return await approve_version(str(actor["sub"]), resume_id, version, body.approved_op_ids)


@router.get("/resume/{resume_id}/versions/{version}/pdf")
async def resume_pdf(
    resume_id: str, version: int, actor: dict = Depends(require_candidate)
) -> Response:
    pdf = await get_approved_pdf(str(actor["sub"]), resume_id, version)
    return Response(
        pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="resume-v{version}.pdf"'},
    )


# ---------------------------------------------------------------------- preferences


@router.get("/preferences")
async def list_preferences(actor: dict = Depends(require_candidate)) -> dict:
    rows = await db.fetch(
        """select id, kind, value, source, confidence, is_hard, confirmed_at, created_at
           from preference where candidate_id = $1 and revoked_at is null
           order by created_at""",
        actor["sub"],
    )
    return {
        "items": [
            {
                **dict(r),
                "id": str(r["id"]),
                "confirmed_at": r["confirmed_at"].isoformat() if r["confirmed_at"] else None,
            }
            for r in rows
        ]
    }


@router.post("/preferences", status_code=201)
async def add_preference(body: PreferenceIn, actor: dict = Depends(require_candidate)) -> dict:
    row = await db.fetchrow(
        """insert into preference (candidate_id, kind, value, source, confidence, is_hard, confirmed_at)
           values ($1, $2, $3, 'manual', 1.0, $4, case when $4 then now() else null end)
           returning id, kind, value, is_hard, confirmed_at""",
        actor["sub"],
        body.kind,
        body.value,
        body.is_hard,
    )
    return {**dict(row), "id": str(row["id"])}


@router.post("/preferences/{preference_id}/confirm")
async def confirm_preference(
    preference_id: str, actor: dict = Depends(require_candidate)
) -> dict:
    preference_id = parse_uuid(preference_id, "preference_id")
    row = await db.fetchrow(
        """update preference set confirmed_at = coalesce(confirmed_at, now())
           where id = $1 and candidate_id = $2 and revoked_at is null
           returning id, kind, is_hard, confirmed_at""",
        preference_id,
        actor["sub"],
    )
    if not row:
        raise ApiError(404, "preference-not-found", "Preference not found")
    return {**dict(row), "id": str(row["id"])}


@router.delete("/preferences/{preference_id}", status_code=204)
async def revoke_preference(
    preference_id: str, actor: dict = Depends(require_candidate)
) -> None:
    preference_id = parse_uuid(preference_id, "preference_id")
    result = await db.execute(
        """update preference set revoked_at = now()
           where id = $1 and candidate_id = $2 and revoked_at is null""",
        preference_id,
        actor["sub"],
    )
    if result.endswith("0"):
        raise ApiError(404, "preference-not-found", "Preference not found")


# --------------------------------------------------------------------------- matches


@router.get("/matches")
async def list_matches(limit: int = 20, actor: dict = Depends(require_candidate)) -> dict:
    limit = max(1, min(limit, 50))
    rows = await db.fetch(
        """select m.id as match_id, m.score, m.reason, m.feedback, m.delivered_at,
                  j.id as job_id, j.title, j.location_text, j.remote, j.comp_min, j.comp_max,
                  j.currency, j.employment_type, j.managed, j.canonical_url,
                  coalesce(co.name, 'Unknown') as company_name, co.domain as company_domain
           from match_result m
           join job j on j.id = m.job_id
           left join company co on co.id = j.company_id
           where m.candidate_id = $1 and m.direction = 'candidate_job'
             and m.delivered_at is not null
           order by m.delivered_at desc, m.rank
           limit $2""",
        actor["sub"],
        limit,
    )
    items = []
    for r in rows:
        items.append(
            {
                "match_id": str(r["match_id"]),
                "score": float(r["score"]),
                "delivered_at": r["delivered_at"].isoformat(),
                "feedback": r["feedback"],
                "job": {
                    "id": str(r["job_id"]),
                    "title": r["title"],
                    "company": {"name": r["company_name"], "domain": r["company_domain"]},
                    "location": r["location_text"],
                    "remote": r["remote"],
                    "employment_type": r["employment_type"],
                    "comp": {"min": r["comp_min"], "max": r["comp_max"], "currency": r["currency"]},
                    "managed": r["managed"],
                },
                "reason": r["reason"],
            }
        )
    return {"items": items}


@router.post("/matches/{match_id}/feedback", status_code=204)
async def match_feedback(
    match_id: str, body: FeedbackIn, actor: dict = Depends(require_candidate)
) -> None:
    match_id = parse_uuid(match_id, "match_id")
    result = await db.execute(
        """update match_result set feedback = $3
           where id = $1 and candidate_id = $2 and direction = 'candidate_job'""",
        match_id,
        actor["sub"],
        body.feedback,
    )
    if result.endswith("0"):
        raise ApiError(404, "match-not-found", "Match not found")


# --------------------------------------------------------------------- introductions


@router.get("/introductions")
async def list_introductions(actor: dict = Depends(require_candidate)) -> dict:
    rows = await db.fetch(
        """select i.id, i.state, i.requested_at, i.released_at,
                  r.title as role, o.name as company
           from introduction i
           join requisition r on r.id = i.requisition_id
           join org o on o.id = r.org_id
           where i.candidate_id = $1
           order by i.created_at desc""",
        actor["sub"],
    )
    return {
        "items": [
            {
                **{k: (r[k].isoformat() if hasattr(r[k], "isoformat") else r[k]) for k in r.keys()},
                "id": str(r["id"]),
            }
            for r in rows
        ]
    }


@router.post("/introductions/{intro_id}/respond")
async def respond_intro(
    intro_id: str, body: IntroResponse, actor: dict = Depends(require_candidate)
) -> dict:
    intro_id = parse_uuid(intro_id, "intro_id")
    async with db.transaction() as conn:
        row = await conn.fetchrow(
            "select id, state from introduction where id = $1 and candidate_id = $2 for update",
            intro_id,
            actor["sub"],
        )
        if not row:
            raise ApiError(404, "introduction-not-found", "Introduction not found")
        if row["state"] not in {"requested", "suggested"}:
            raise ApiError(409, "introduction-state", f"Introduction is already {row['state']}")

        context = await conn.fetchrow(
            """select r.title, o.name as company,
                      (select email from org_user where org_id = o.id order by created_at limit 1)
                        as org_email,
                      c.name as candidate_name
               from introduction i join requisition r on r.id = i.requisition_id
               join org o on o.id = r.org_id
               join candidate c on c.id = i.candidate_id
               where i.id = $1""",
            intro_id,
        )

        if not body.accept:
            await conn.execute(
                "update introduction set state = 'declined', responded_at = now() where id = $1",
                intro_id,
            )
            if context and context["org_email"]:
                await enqueue_email(
                    "intro_declined",
                    {"org_email": str(context["org_email"]), "role": context["title"]},
                )
            return {"state": "declined"}

        await conn.execute(
            """update introduction
               set state = 'contact_released', responded_at = now(), released_at = now()
               where id = $1""",
            intro_id,
        )
        await conn.execute(
            """insert into consent_event (candidate_id, subject_type, subject_id, action, scope)
               values ($1, 'introduction', $2, 'granted', $3)""",
            actor["sub"],
            intro_id,
            {"contact": True, "purpose": "hiring"},
        )
        if context and context["org_email"]:
            candidate = await conn.fetchrow(
                "select email, name from candidate where id = $1", actor["sub"]
            )
            await enqueue_email(
                "intro_accepted",
                {
                    "org_email": str(context["org_email"]),
                    "role": context["title"],
                    "candidate_name": context["candidate_name"],
                    "candidate_email": str(candidate["email"]) if candidate else "",
                },
            )
    from ..observability import INTROS_ACCEPTED

    INTROS_ACCEPTED.inc()
    return {"state": "contact_released", "note": "Your contact details were shared with this company."}


# ---------------------------------------------------------------------- applications


@router.post("/applications", status_code=201)
async def create_my_application(
    body: ApplicationIn, actor: dict = Depends(require_candidate)
) -> dict:
    require_scope(actor, "apply")
    return await create_application(str(actor["sub"]), body.job_id, body.resume_version_id)


@router.get("/applications")
async def list_my_applications(actor: dict = Depends(require_candidate)) -> dict:
    return {"items": await list_applications(str(actor["sub"]))}


@router.post("/hidden-companies", status_code=204)
async def hide_company(body: HiddenCompanyIn, actor: dict = Depends(require_candidate)) -> None:
    await db.execute(
        """insert into candidate_hidden_company (candidate_id, company_id) values ($1, $2)
           on conflict do nothing""",
        actor["sub"],
        parse_uuid(body.company_id, "company_id"),
    )


