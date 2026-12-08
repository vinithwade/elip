"""Browser routes. Every POST verifies CSRF and redirects after success."""

from __future__ import annotations

import hashlib
import json
import urllib.parse
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from .. import billing, db, oauth, privacy, queue
from ..api import admin as admin_api
from ..api import candidate as candidate_api
from ..api import company as company_api
from ..api.auth import authenticate, issue_otp
from ..api.company import AtsIn, ClarifyIn, HiredIn, IntroIn, RefundIn, RequisitionIn
from ..config import settings
from ..errors import ApiError
from ..ids import parse_uuid
from ..services.applications import create_application
from ..services.resume import (
    approve_version,
    get_approved_pdf,
    get_original,
    list_resumes,
    store_resume,
    tailor_for_job,
)
from ..session import (
    clear_session,
    new_session_token,
    safe_next,
    session_actor,
    set_session,
    verify_csrf,
)
from ..storage import get_storage
from .render import redirect, render, require_admin_page, require_candidate_page, require_org_page

router = APIRouter(tags=["web"])


async def _form(request: Request) -> Any:
    return await request.form()


def _csrf(request: Request, form: Any) -> dict[str, Any]:
    actor = session_actor(request)
    verify_csrf(actor, str(form.get("csrf_token") or ""))
    return actor or {}


# --------------------------------------------------------------------------- public


@router.get("/")
async def landing(request: Request) -> Response:
    if session_actor(request):
        return redirect(_home_for(session_actor(request)))
    return render(request, "landing.html")


@router.get("/privacy")
async def privacy_page(request: Request) -> Response:
    return render(request, "privacy.html")


@router.get("/terms")
async def terms_page(request: Request) -> Response:
    return render(request, "terms.html")


def _home_for(actor: dict[str, Any] | None) -> str:
    if not actor:
        return "/login"
    return {  # type: ignore[return-value]
        "candidate": "/app",
        "org_user": "/company",
        "admin": "/admin",
    }.get(actor.get("typ"), "/")


# ----------------------------------------------------------------------------- auth


@router.get("/login")
async def login_page(
    request: Request, audience: str = "candidate", next: str = ""
) -> Response:
    audience = audience if audience in {"candidate", "org", "admin"} else "candidate"
    return render(
        request,
        "login.html",
        {"audience": audience, "next_url": safe_next(next, "")},
    )


@router.post("/login")
async def login_submit(request: Request) -> Response:
    form = await _form(request)
    from .render import verify_anon_csrf

    verify_anon_csrf(request, str(form.get("csrf_token") or ""))
    email = str(form.get("email") or "")
    audience = str(form.get("audience") or "candidate")
    audience = audience if audience in {"candidate", "org", "admin"} else "candidate"
    nxt = safe_next(str(form.get("next") or ""), "")
    try:
        await issue_otp(email, audience)  # type: ignore[arg-type]
    except ApiError as exc:
        return render(
            request,
            "login.html",
            {"audience": audience, "next_url": nxt, "flash": exc.detail, "flash_kind": "error"},
            status_code=exc.status,
        )
    query = {"email": email.lower().strip(), "audience": audience}
    if nxt:
        query["next"] = nxt
    return redirect("/login/verify?" + urllib.parse.urlencode(query))


@router.get("/login/verify")
async def verify_page(
    request: Request, email: str = "", audience: str = "candidate", next: str = ""
) -> Response:
    if not email:
        return redirect("/login")
    return render(
        request,
        "verify.html",
        {"email": email, "audience": audience, "next_url": safe_next(next, "")},
    )


@router.post("/login/verify")
async def verify_submit(request: Request) -> Response:
    form = await _form(request)
    from .render import verify_anon_csrf

    verify_anon_csrf(request, str(form.get("csrf_token") or ""))
    email = str(form.get("email") or "")
    audience = str(form.get("audience") or "candidate")
    nxt = safe_next(str(form.get("next") or ""), "")
    try:
        result = await authenticate(email, str(form.get("code") or ""), audience)  # type: ignore[arg-type]
    except ApiError as exc:
        return render(
            request,
            "verify.html",
            {
                "email": email,
                "audience": audience,
                "next_url": nxt,
                "flash": exc.detail,
                "flash_kind": "error",
            },
            status_code=exc.status,
        )
    if audience == "candidate":
        token = new_session_token(
            {"sub": result["candidate"]["id"], "typ": "candidate", "org_id": None}
        )
        target = nxt or "/app"
    elif audience == "org":
        token = new_session_token(
            {
                "sub": result["org"]["org_user_id"],
                "typ": "org_user",
                "org_id": result["org"]["org_id"],
            }
        )
        target = nxt or "/company"
    else:
        token = new_session_token(
            {"sub": result["admin"]["email"], "typ": "admin", "org_id": None}
        )
        target = nxt or "/admin"
    response = RedirectResponse(target, status_code=303)
    set_session(response, token)
    return response


@router.post("/logout")
async def logout(request: Request) -> Response:
    form = await _form(request)
    _csrf(request, form)
    response = RedirectResponse("/", status_code=303)
    clear_session(response)
    return response


@router.get("/company/join")
async def company_join(request: Request, token: str = "") -> Response:
    """Landing page for an operator-created company invite.

    The token is looked up by hash. Accepting happens at OTP verification, which proves
    control of the invited inbox even if the link is forwarded.
    """
    invite = None
    if token:
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        invite = await db.fetchrow(
            """select i.email, i.role, i.expires_at, i.accepted_at, o.name as org_name,
                      (i.expires_at > now()) as not_expired
               from org_invite i join org o on o.id = i.org_id
               where i.token_hash = $1""",
            token_hash,
        )
    return render(
        request,
        "company/join.html",
        {
            "invite": dict(invite) if invite else None,
            "token_present": bool(token),
            "active": bool(invite and not invite["accepted_at"] and invite["not_expired"]),
        },
        status_code=200 if invite else 404,
    )


# ------------------------------------------------------------------------ candidate


@router.get("/app")
async def candidate_home(request: Request) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    me = await candidate_api.get_me(actor)
    matches = (await candidate_api.list_matches(limit=20, actor=actor))["items"]
    profile = await candidate_api.get_profile(actor)
    return render(
        request,
        "candidate/home.html",
        {"candidate": me, "matches": matches, "profile_status": profile},
    )


@router.get("/app/jobs/{job_id}")
async def candidate_job(request: Request, job_id: str) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    try:
        job_uuid = parse_uuid(job_id, "job_id")
    except ApiError:
        return redirect("/app", error="That role does not exist.")
    job = await db.fetchrow(
        """select j.id, j.title, j.description, j.location_text, j.remote, j.seniority,
                  j.comp_min, j.comp_max, j.currency, j.employment_type, j.managed,
                  j.canonical_url, coalesce(c.name, '') as company_name, j.company_id
           from job j left join company c on c.id = j.company_id
           where j.id = $1 and j.status = 'active'""",
        job_uuid,
    )
    if not job:
        return redirect("/app", error="That role is no longer available.")
    match = await db.fetchrow(
        """select id, reason from match_result
           where candidate_id = $1 and job_id = $2 and direction = 'candidate_job'
           order by created_at desc limit 1""",
        actor["sub"],
        job_uuid,
    )
    application = await db.fetchrow(
        "select id, state, created_at from application where candidate_id = $1 and job_id = $2",
        actor["sub"],
        job_uuid,
    )
    has_approved = bool(
        await db.fetchval(
            """select 1 from resume_version rv join resume r on r.id = rv.resume_id
               where r.candidate_id = $1 and rv.approved_at is not null limit 1""",
            actor["sub"],
        )
    )
    tailored = bool(
        await db.fetchval(
            """select 1 from resume_version rv join resume r on r.id = rv.resume_id
               where r.candidate_id = $1 and rv.job_id = $2""",
            actor["sub"],
            job_uuid,
        )
    )
    return render(
        request,
        "candidate/job.html",
        {
            "job": dict(job),
            "match": dict(match) if match else None,
            "application": dict(application) if application else None,
            "has_approved": has_approved,
            "tailored": tailored,
        },
    )


@router.post("/app/jobs/{job_id}/tailor")
async def candidate_tailor(request: Request, job_id: str) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        await tailor_for_job(str(actor["sub"]), job_id)
    except ApiError as exc:
        return redirect(f"/app/jobs/{job_id}", error=exc.detail)
    return redirect("/app/resume", ok="Edits proposed. Review and approve them below.")


@router.post("/app/jobs/{job_id}/apply")
async def candidate_apply(request: Request, job_id: str) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        result = await create_application(str(actor["sub"]), job_id)
    except ApiError as exc:
        return redirect(f"/app/jobs/{job_id}", error=exc.detail)
    message = "Application sent." if result.get("state") == "sent" else "Marked as applied."
    return redirect("/app/applications", ok=message)


@router.post("/app/jobs/{job_id}/hide")
async def candidate_hide(request: Request, job_id: str) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    company_id = await db.fetchval("select company_id from job where id = $1", parse_uuid(job_id))
    if company_id:
        await db.execute(
            """insert into candidate_hidden_company (candidate_id, company_id) values ($1, $2)
               on conflict do nothing""",
            actor["sub"],
            company_id,
        )
    return redirect("/app", ok="We will not show roles from that company again.")


@router.post("/app/matches/{match_id}/feedback")
async def match_feedback(request: Request, match_id: str) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    feedback = str(form.get("feedback") or "interesting")
    if feedback not in {"interesting", "not_for_me", "hidden"}:
        return redirect("/app", error="Unknown feedback.")
    await db.execute(
        """update match_result set feedback = $3
           where id = $1 and candidate_id = $2 and direction = 'candidate_job'""",
        parse_uuid(match_id, "match_id"),
        actor["sub"],
        feedback,
    )
    message = {
        "interesting": "Noted. We will look for more like this.",
        "not_for_me": "Noted. We will show fewer like this.",
        "hidden": "Hidden.",
    }[feedback]
    return redirect("/app", ok=message)


@router.get("/app/preferences")
async def preferences_page(request: Request) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    prefs = await candidate_api.list_preferences(actor)
    return render(request, "candidate/preferences.html", {"preferences": prefs["items"]})


@router.post("/app/preferences")
async def preferences_add(request: Request) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        value = json.loads(str(form.get("value") or "{}"))
        if not isinstance(value, dict):
            raise ValueError("value must be a JSON object")
    except ValueError:
        return redirect("/app/preferences", error="Value must be a JSON object.")
    is_hard = form.get("is_hard") is not None
    await candidate_api.add_preference(
        candidate_api.PreferenceIn(
            kind=str(form.get("kind") or "custom"), value=value, is_hard=is_hard
        ),
        actor,
    )
    suffix = " Confirm it to make it a hard filter." if is_hard else ""
    return redirect("/app/preferences", ok="Preference saved." + suffix)


@router.post("/app/preferences/{preference_id}/confirm")
async def preferences_confirm(request: Request, preference_id: str) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    await candidate_api.confirm_preference(preference_id, actor)
    return redirect("/app/preferences", ok="Confirmed as a hard filter.")


@router.post("/app/preferences/{preference_id}/revoke")
async def preferences_revoke(request: Request, preference_id: str) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    await candidate_api.revoke_preference(preference_id, actor)
    return redirect("/app/preferences", ok="Preference removed.")


def _lines(value: Any) -> list[str]:
    raw = str(value or "")
    return [part.strip() for part in raw.replace(",", "\n").splitlines() if part.strip()]


@router.get("/app/profile")
async def profile_page(request: Request) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    data = await candidate_api.get_profile(actor)
    return render(request, "candidate/profile.html", data)


@router.post("/app/profile/confirm")
async def profile_confirm(request: Request) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        await candidate_api.confirm_profile(
            candidate_api.ProfileConfirm(
                name=str(form.get("name") or "") or None,
                headline=str(form.get("headline") or "") or None,
                location_text=str(form.get("location_text") or "") or None,
                summary=str(form.get("summary") or "") or None,
                titles=_lines(form.get("titles")),
                skills=_lines(form.get("skills")),
            ),
            actor,
        )
    except ApiError as exc:
        return redirect("/app/profile", error=exc.detail)
    return redirect("/app", ok="Profile confirmed. Matches now use the facts you approved.")


@router.get("/app/resume")
async def resume_page(request: Request) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    data = await list_resumes(str(actor["sub"]))
    resumes = data["resumes"]
    latest = resumes[0]["id"] if resumes else None
    return render(
        request,
        "candidate/resume.html",
        {"resumes": resumes, "versions": data["versions"], "latest_resume_id": latest},
    )


@router.post("/app/resume")
async def resume_upload(request: Request) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await request.form()
    _csrf(request, form)
    upload = form.get("file")
    if not hasattr(upload, "read"):
        return redirect("/app/resume", error="Choose a file to upload.")
    data = await upload.read()  # type: ignore[union-attr]
    try:
        await store_resume(
            str(actor["sub"]),
            getattr(upload, "filename", "resume") or "resume",
            getattr(upload, "content_type", None),
            data,
        )
    except ApiError as exc:
        return redirect("/app/resume", error=exc.detail)
    return redirect("/app/resume", ok="Resume parsed. Check your preferences next.")


@router.post("/app/resume/{resume_id}/versions/{version}/approve")
async def resume_approve(request: Request, resume_id: str, version: int) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    op_ids = [str(v) for v in form.getlist("op")]
    try:
        await approve_version(str(actor["sub"]), resume_id, version, op_ids)
    except ApiError as exc:
        return redirect("/app/resume", error=exc.detail)
    return redirect("/app/resume", ok="Resume version approved and rendered.")


@router.get("/app/resume/{resume_id}/original")
async def resume_original(request: Request, resume_id: str) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    data, content_type, filename = await get_original(str(actor["sub"]), resume_id)
    return Response(
        data,
        media_type=content_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/app/resume/{resume_id}/versions/{version}/pdf")
async def resume_pdf(request: Request, resume_id: str, version: int) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    pdf = await get_approved_pdf(str(actor["sub"]), resume_id, version)
    return Response(
        pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="resume-v{version}.pdf"'},
    )


@router.get("/app/introductions")
async def introductions_page(request: Request) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    data = await candidate_api.list_introductions(actor)
    return render(request, "candidate/introductions.html", {"items": data["items"]})


@router.post("/app/introductions/{intro_id}/respond")
async def introduction_respond(request: Request, intro_id: str) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    accept = str(form.get("accept") or "0") == "1"
    try:
        await candidate_api.respond_intro(
            intro_id, candidate_api.IntroResponse(accept=accept), actor
        )
    except ApiError as exc:
        return redirect("/app/introductions", error=exc.detail)
    return redirect(
        "/app/introductions",
        ok="Introduction accepted. Your contact details were shared."
        if accept
        else "Introduction declined.",
    )


@router.get("/app/applications")
async def applications_page(request: Request) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    data = await candidate_api.list_my_applications(actor)
    return render(request, "candidate/applications.html", {"items": data["items"]})


@router.get("/app/settings")
async def settings_page(request: Request) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    me = await candidate_api.get_me(actor)
    grants = await oauth.list_grants(str(actor["sub"]))
    return render(
        request, "candidate/settings.html", {"candidate": me, "grants": grants}
    )


@router.post("/app/settings")
async def settings_save(request: Request) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    payload = candidate_api.ProfilePatch(
        name=str(form.get("name") or "") or None,
        headline=str(form.get("headline") or "") or None,
        timezone=str(form.get("timezone") or "") or None,
        digest_hour=int(form.get("digest_hour") or 7),
        searching=form.get("searching") is not None,
        digest_enabled=form.get("digest_enabled") is not None,
    )
    try:
        await candidate_api.patch_me(payload, actor)
    except ApiError as exc:
        return redirect("/app/settings", error=exc.detail)
    return redirect("/app/settings", ok="Settings saved.")


@router.get("/app/settings/export")
async def settings_export(request: Request) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    try:
        data = await privacy.export_candidate(str(actor["sub"]))
    except ValueError:
        return redirect("/app/settings", error="Profile not found.")
    return JSONResponse(
        data,
        headers={
            "Content-Disposition": 'attachment; filename="vela-export.json"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/app/settings/delete")
async def settings_delete(request: Request) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        result = await privacy.request_deletion(str(actor["sub"]))
    except ValueError:
        return redirect("/app/settings", error="Profile not found.")
    return redirect(
        "/app/settings",
        ok=f"Deletion scheduled for {result['delete_after']}. You can cancel until then.",
    )


@router.post("/app/settings/delete/cancel")
async def settings_delete_cancel(request: Request) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    await privacy.cancel_deletion(str(actor["sub"]))
    return redirect("/app/settings", ok="Deletion cancelled. Your profile is searchable again.")


@router.post("/app/settings/oauth/{client_id}/revoke")
async def settings_revoke_app(request: Request, client_id: str) -> Response:
    actor = require_candidate_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    await oauth.revoke_consent(client_id, str(actor["sub"]))
    return redirect("/app/settings", ok="Connected app revoked.")


# -------------------------------------------------------------------------- company


async def _org_context(actor: dict[str, Any]) -> dict[str, Any] | None:
    return await db.fetchrow(
        "select id, name, domain, ats_kind, webhook_url from org where id = $1", actor["org_id"]
    )


@router.get("/company")
async def company_home(request: Request) -> Response:
    actor = require_org_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    org = await _org_context(actor)
    if not org:
        return redirect("/login", error="Company account not found.")
    rows = await db.fetch(
        """select r.id, r.title, r.created_at, r.spec,
                  (select count(*) from match_result m where m.requisition_id = r.id) as shortlisted
           from requisition r where r.org_id = $1 order by r.created_at desc""",
        actor["org_id"],
    )
    requisitions = [
        {
            **dict(r),
            "needs_clarification": bool((r["spec"] or {}).get("needs_clarification")),
        }
        for r in rows
    ]
    return render(
        request, "company/home.html", {"org": dict(org), "requisitions": requisitions}
    )


@router.post("/company/requisitions")
async def company_create_requisition(request: Request) -> Response:
    actor = require_org_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        result = await company_api.create_requisition(
            str(actor["org_id"]),
            RequisitionIn(
                title=str(form.get("title") or "").strip(),
                raw_text=str(form.get("raw_text") or ""),
                location=str(form.get("location") or "") or None,
            ),
            actor,
        )
    except ApiError as exc:
        return redirect("/company", error=exc.detail)
    return redirect(
        f"/company/requisitions/{result['requisition_id']}",
        ok="Role parsed. Answer any clarifying questions before shortlisting.",
    )


@router.get("/company/requisitions/{requisition_id}")
async def company_requisition(request: Request, requisition_id: str) -> Response:
    actor = require_org_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    req = await db.fetchrow(
        """select id, title, raw_text, spec, created_at,
                  (spec->>'needs_clarification') as needs_clarification
           from requisition where id = $1 and org_id = $2""",
        parse_uuid(requisition_id, "requisition_id"),
        actor["org_id"],
    )
    if not req:
        return redirect("/company", error="Requisition not found.")
    try:
        shortlist = await company_api.get_shortlist(
            str(actor["org_id"]), requisition_id, actor
        )
    except ApiError:
        shortlist = {"items": []}
    need = (req["spec"] or {}).get("needs_clarification") or []
    return render(
        request,
        "company/requisition.html",
        {
            "req": {
                **dict(req),
                "location": (req["spec"] or {}).get("location", {}).get("text")
                if isinstance((req["spec"] or {}).get("location"), dict)
                else None,
            },
            "items": shortlist["items"],
            "needs_clarification": need,
        },
    )


@router.post("/company/requisitions/{requisition_id}/shortlist")
async def company_shortlist(request: Request, requisition_id: str) -> Response:
    actor = require_org_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        result = await company_api.request_shortlist(
            str(actor["org_id"]), requisition_id, actor
        )
    except ApiError as exc:
        return redirect(f"/company/requisitions/{requisition_id}", error=exc.detail)
    if result.get("status") == "pending_clarification":
        return redirect(
            f"/company/requisitions/{requisition_id}",
            error="Answer the clarifying questions first.",
        )
    return redirect(
        f"/company/requisitions/{requisition_id}",
        ok=f"Shortlist generated: {len(result.get('items', []))} candidates.",
    )


@router.post("/company/requisitions/{requisition_id}/clarify")
async def company_clarify(request: Request, requisition_id: str) -> Response:
    actor = require_org_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    answers = {
        key.replace("answer_", ""): str(value)
        for key, value in form.items()
        if key.startswith("answer_") and str(value).strip()
    }
    try:
        await company_api.clarify_requisition(
            str(actor["org_id"]), requisition_id, ClarifyIn(answers=answers), actor
        )
    except ApiError as exc:
        return redirect(f"/company/requisitions/{requisition_id}", error=exc.detail)
    return redirect(f"/company/requisitions/{requisition_id}", ok="Answers saved.")


@router.post("/company/requisitions/{requisition_id}/introductions")
async def company_introduction(request: Request, requisition_id: str) -> Response:
    actor = require_org_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        await company_api.request_introduction(
            str(actor["org_id"]),
            requisition_id,
            IntroIn(candidate_id=str(form.get("candidate_id") or "")),
            actor,
        )
    except ApiError as exc:
        return redirect(f"/company/requisitions/{requisition_id}", error=exc.detail)
    return redirect(
        f"/company/requisitions/{requisition_id}",
        ok="Introduction requested. Contact details stay hidden until the candidate accepts.",
    )


@router.get("/company/introductions")
async def company_introductions(request: Request) -> Response:
    actor = require_org_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    data = await company_api.list_introductions(str(actor["org_id"]), actor)
    return render(request, "company/introductions.html", {"items": data["items"]})


@router.post("/company/introductions/{intro_id}/hired")
async def company_mark_hired(request: Request, intro_id: str) -> Response:
    actor = require_org_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        salary = float(form.get("base_salary") or 0)
    except ValueError:
        salary = 0.0
    try:
        result = await company_api.report_hire(
            str(actor["org_id"]),
            intro_id,
            HiredIn(
                base_salary=salary,
                currency=str(form.get("currency") or "USD").upper(),
            ),
            actor,
        )
    except ApiError as exc:
        return redirect("/company/introductions", error=exc.detail)
    return redirect(
        f"/company/invoices?ok=Invoice+issued+for+{result['amount']:.2f}+{result['currency']}"
    )


@router.post("/company/introductions/{intro_id}/outcome")
async def company_outcome(request: Request, intro_id: str) -> Response:
    actor = require_org_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        await company_api.record_outcome(
            str(actor["org_id"]),
            intro_id,
            company_api.OutcomeIn(
                outcome=str(form.get("outcome") or ""),
                note=str(form.get("note") or "") or None,
            ),
            actor,
        )
    except ApiError as exc:
        return redirect("/company/introductions", error=exc.detail)
    return redirect("/company/introductions", ok="Outcome recorded.")


@router.get("/company/analytics")
async def company_analytics(request: Request) -> Response:
    actor = require_org_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    data = await company_api.analytics(str(actor["org_id"]), actor)
    return render(request, "company/analytics.html", data)


@router.get("/company/invoices")
async def company_invoices(request: Request) -> Response:
    actor = require_org_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    data = await company_api.list_invoices(str(actor["org_id"]), actor)
    return render(request, "company/invoices.html", {"items": data["items"]})


@router.post("/company/invoices/{invoice_id}/pay")
async def company_pay(request: Request, invoice_id: str) -> Response:
    actor = require_org_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        result = await company_api.pay_invoice(str(actor["org_id"]), invoice_id, actor)
    except ApiError as exc:
        return redirect("/company/invoices", error=exc.detail)
    if result.get("hosted_url"):
        return RedirectResponse(result["hosted_url"], status_code=303)
    return redirect("/company/invoices", ok="Payment started.")


@router.post("/company/invoices/{invoice_id}/refund")
async def company_refund(request: Request, invoice_id: str) -> Response:
    actor = require_org_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        await company_api.refund_invoice(
            str(actor["org_id"]), invoice_id, RefundIn(reason="90-day guarantee"), actor
        )
    except ApiError as exc:
        return redirect("/company/invoices", error=exc.detail)
    return redirect("/company/invoices", ok="Invoice refunded.")


@router.get("/company/invoices/{invoice_id}/pdf")
async def company_invoice_pdf(request: Request, invoice_id: str) -> Response:
    actor = require_org_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    return await company_api.invoice_pdf(str(actor["org_id"]), invoice_id, actor)


@router.get("/company/settings")
async def company_settings(request: Request) -> Response:
    actor = require_org_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    org = await _org_context(actor)
    if not org:
        return redirect("/company", error="Company not found.")
    return render(request, "company/settings.html", {"org": dict(org)})


@router.post("/company/settings")
async def company_settings_save(request: Request) -> Response:
    actor = require_org_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    existing = await db.fetchrow(
        "select ats_config from org where id = $1", actor["org_id"]
    )
    config = dict((existing["ats_config"] or {}) if existing else {})
    api_key = str(form.get("api_key") or "")
    if api_key:
        config["api_key"] = api_key
    on_behalf = str(form.get("on_behalf_of") or "")
    if on_behalf:
        config["on_behalf_of"] = on_behalf
    secret = str(form.get("webhook_secret") or "")
    current_secret = await db.fetchval(
        "select webhook_secret from org where id = $1", actor["org_id"]
    )
    try:
        await company_api.set_org_ats(
            str(actor["org_id"]),
            AtsIn(
                kind=str(form.get("kind") or "none"),
                config=config,
                webhook_url=str(form.get("webhook_url") or "") or None,
                webhook_secret=secret or current_secret,
            ),
            actor,
        )
    except ApiError as exc:
        return redirect("/company/settings", error=exc.detail)
    return redirect("/company/settings", ok="Delivery settings saved.")


# ---------------------------------------------------------------------------- admin


@router.get("/admin")
async def admin_home(request: Request) -> Response:
    actor = require_admin_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    metrics = await admin_api.metrics(actor)
    stats = await queue.stats()
    eval_run = await db.fetchrow(
        "select created_at, metrics, passed from eval_run order by created_at desc limit 1"
    )
    storage_health = await get_storage().health()
    return render(
        request,
        "admin/home.html",
        {
            "metrics": metrics,
            "queue": stats,
            "eval_run": dict(eval_run) if eval_run else None,
            "storage_health": storage_health,
        },
    )


@router.get("/admin/sources")
async def admin_sources(request: Request) -> Response:
    actor = require_admin_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    data = await admin_api.list_sources(actor)
    return render(request, "admin/sources.html", {"items": data["items"]})


@router.post("/admin/sources/{source_id}/run")
async def admin_run_source(request: Request, source_id: str) -> Response:
    actor = require_admin_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        result = await admin_api.run_source(source_id, actor)
    except ApiError as exc:
        return redirect("/admin/sources", error=exc.detail)
    return redirect("/admin/sources", ok=f"Ingestion finished: {result}")


@router.get("/admin/jobs")
async def admin_jobs(request: Request, status: str = "flagged") -> Response:
    actor = require_admin_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    data = await admin_api.admin_jobs(status=status, limit=100, actor=actor)
    return render(request, "admin/jobs.html", {"items": data["items"], "status": status})


@router.post("/admin/jobs/{job_id}/flag")
async def admin_flag(request: Request, job_id: str) -> Response:
    actor = require_admin_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        await admin_api.flag_job(job_id, admin_api.FlagIn(reason="manual"), actor)
    except ApiError as exc:
        return redirect("/admin/jobs", error=exc.detail)
    return redirect("/admin/jobs", ok="Job flagged and removed from matching.")


@router.post("/admin/jobs/{job_id}/restore")
async def admin_restore(request: Request, job_id: str) -> Response:
    actor = require_admin_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        await admin_api.restore_job(job_id, actor)
    except ApiError as exc:
        return redirect("/admin/jobs", error=exc.detail)
    return redirect("/admin/jobs", ok="Job restored.")


@router.get("/admin/queue")
async def admin_queue(request: Request) -> Response:
    actor = require_admin_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    return render(
        request,
        "admin/queue.html",
        {"stats": await queue.stats(), "recent": await queue.recent(limit=100)},
    )


@router.post("/admin/queue/{job_id}/requeue")
async def admin_requeue(request: Request, job_id: int) -> Response:
    actor = require_admin_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        await admin_api.requeue_job(job_id, actor)
    except ApiError as exc:
        return redirect("/admin/queue", error=exc.detail)
    return redirect("/admin/queue", ok=f"Job #{job_id} queued for another attempt.")


@router.post("/admin/sources")
async def admin_create_source(request: Request) -> Response:
    actor = require_admin_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        config = json.loads(str(form.get("config") or "{}"))
    except json.JSONDecodeError:
        return redirect("/admin/sources", error="Config must be valid JSON.")
    if not isinstance(config, dict):
        return redirect("/admin/sources", error="Config must be a JSON object.")
    try:
        await admin_api.create_source(
            admin_api.SourceIn(
                kind=str(form.get("kind") or "manual"),
                name=str(form.get("name") or ""),
                config=config,
                ttl_hours=int(form.get("ttl_hours") or 72),
                interval_hours=int(form.get("interval_hours") or 0),
                active=form.get("active") is not None,
            ),
            actor,
        )
    except (ApiError, ValueError) as exc:
        detail = exc.detail if isinstance(exc, ApiError) else str(exc)
        return redirect("/admin/sources", error=detail)
    return redirect("/admin/sources", ok="Source created.")


@router.post("/admin/sources/{source_id}/pause")
async def admin_pause_source(request: Request, source_id: str) -> Response:
    actor = require_admin_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        await admin_api.pause_source(source_id, actor)
    except ApiError as exc:
        return redirect("/admin/sources", error=exc.detail)
    return redirect("/admin/sources", ok="Source paused.")


@router.post("/admin/sources/{source_id}/resume")
async def admin_resume_source(request: Request, source_id: str) -> Response:
    actor = require_admin_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        await admin_api.resume_source(source_id, actor)
    except ApiError as exc:
        return redirect("/admin/sources", error=exc.detail)
    return redirect("/admin/sources", ok="Source resumed.")


@router.get("/admin/audit")
async def admin_audit(request: Request, action: str = "") -> Response:
    actor = require_admin_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    data = await admin_api.audit_log(limit=200, action=action or None, actor=actor)
    return render(request, "admin/audit.html", {"items": data["items"], "action": action})


@router.get("/admin/companies")
async def admin_companies(request: Request) -> Response:
    actor = require_admin_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    orgs = await admin_api.list_orgs(actor)
    invites = await admin_api.list_invites(actor)
    return render(
        request,
        "admin/companies.html",
        {"orgs": orgs["items"], "invites": invites["items"]},
    )


@router.post("/admin/companies")
async def admin_create_company(request: Request) -> Response:
    actor = require_admin_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        await admin_api.create_org(
            admin_api.OrgIn(
                name=str(form.get("name") or ""),
                domain=str(form.get("domain") or "") or None,
            ),
            actor,
        )
    except ApiError as exc:
        return redirect("/admin/companies", error=exc.detail)
    return redirect("/admin/companies", ok="Company created. Invite the first owner.")


@router.post("/admin/companies/{org_id}/invites")
async def admin_create_invite(request: Request, org_id: str) -> Response:
    actor = require_admin_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        result = await admin_api.create_invite(
            org_id,
            admin_api.InviteIn(
                email=str(form.get("email") or ""),
                role=str(form.get("role") or "owner"),
                ttl_days=int(form.get("ttl_days") or 7),
            ),
            actor,
        )
    except (ApiError, ValueError) as exc:
        detail = exc.detail if isinstance(exc, ApiError) else str(exc)
        return redirect("/admin/companies", error=detail)
    return render(request, "admin/invite_created.html", {"invite": result})


@router.post("/admin/invites/{invite_id}/revoke")
async def admin_revoke_invite(request: Request, invite_id: str) -> Response:
    actor = require_admin_page(request)
    if isinstance(actor, RedirectResponse):
        return actor
    form = await _form(request)
    _csrf(request, form)
    try:
        await admin_api.revoke_invite(invite_id, actor)
    except ApiError as exc:
        return redirect("/admin/companies", error=exc.detail)
    return redirect("/admin/companies", ok="Invite revoked.")


# ---------------------------------------------------------------------------- oauth


def _metadata(request: Request) -> dict[str, Any]:
    base = settings.public_base_url.rstrip("/")
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "revocation_endpoint": f"{base}/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": oauth.DEFAULT_SCOPES,
        "resource": f"{base}/mcp",
    }


@router.get("/.well-known/oauth-authorization-server")
async def oauth_metadata(request: Request) -> Response:
    return JSONResponse(_metadata(request))


@router.get("/.well-known/oauth-protected-resource")
async def oauth_resource(request: Request) -> Response:
    base = settings.public_base_url.rstrip("/")
    return JSONResponse(
        {
            "resource": f"{base}/mcp",
            "authorization_servers": [base],
            "scopes_supported": oauth.DEFAULT_SCOPES,
            "bearer_methods_supported": ["header"],
        }
    )


@router.post("/oauth/register")
async def oauth_register(request: Request) -> Response:
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "invalid_client_metadata"}, status_code=400)
    try:
        client = await oauth.create_client(
            str(body.get("client_name") or ""),
            [str(u) for u in body.get("redirect_uris") or []],
        )
    except oauth.OAuthError as exc:
        return JSONResponse(
            {"error": exc.error, "error_description": exc.description}, status_code=400
        )
    return JSONResponse(client, status_code=201)


@router.get("/oauth/authorize")
async def oauth_authorize_page(request: Request) -> Response:
    params = dict(request.query_params)
    try:
        client = await _valid_client(params)
        scopes = oauth.parse_scopes(params.get("scope"))
    except oauth.OAuthError as exc:
        return await _oauth_error_response(params, exc)
    actor = session_actor(request)
    if not actor:
        target = str(request.url)
        return RedirectResponse(
            "/login?next=" + urllib.parse.quote(target), status_code=303
        )
    if actor.get("typ") != "candidate":
        return await _oauth_error_response(
            params, oauth.OAuthError("access_denied", "candidate account required")
        )
    granted = await oauth.consented_scopes(str(client["id"]), str(actor["sub"]))
    if granted and set(scopes).issubset(set(granted)):
        try:
            code = await oauth.issue_code(
                client_id=str(client["id"]),
                candidate_id=str(actor["sub"]),
                redirect_uri=params["redirect_uri"],
                scopes=scopes,
                code_challenge=params.get("code_challenge") or "",
            )
        except oauth.OAuthError as exc:
            return await _oauth_error_response(params, exc)
        return RedirectResponse(
            oauth.redirect_with(
                params["redirect_uri"],
                {"code": code, **({"state": params["state"]} if params.get("state") else {})},
            ),
            status_code=303,
        )
    return render(
        request,
        "oauth/consent.html",
        {"client": client, "scopes": scopes, "params": params},
    )


@router.post("/oauth/authorize")
async def oauth_authorize_submit(request: Request) -> Response:
    form = await _form(request)
    actor = _csrf(request, form)
    params = {k: str(v) for k, v in form.items() if k not in {"csrf_token", "decision"}}
    if actor.get("typ") != "candidate":
        return await _oauth_error_response(
            params, oauth.OAuthError("access_denied", "candidate account required")
        )
    try:
        client = await _valid_client(params)
    except oauth.OAuthError as exc:
        return await _oauth_error_response(params, exc)
    if str(form.get("decision") or "") != "allow":
        return await _oauth_error_response(
            params, oauth.OAuthError("access_denied", "the user denied the request")
        )
    try:
        scopes = oauth.parse_scopes(params.get("scope"))
        code = await oauth.issue_code(
            client_id=str(client["id"]),
            candidate_id=str(actor["sub"]),
            redirect_uri=params["redirect_uri"],
            scopes=scopes,
            code_challenge=params.get("code_challenge") or "",
        )
        await oauth.remember_consent(str(client["id"]), str(actor["sub"]), scopes)
    except oauth.OAuthError as exc:
        return await _oauth_error_response(params, exc)
    return RedirectResponse(
        oauth.redirect_with(
            params["redirect_uri"],
            {"code": code, **({"state": params["state"]} if params.get("state") else {})},
        ),
        status_code=303,
    )


async def _valid_client(params: dict[str, Any]) -> dict[str, Any]:
    if params.get("response_type") != "code":
        raise oauth.OAuthError("unsupported_response_type", "response_type must be code")
    client = await oauth.get_client(str(params.get("client_id") or ""))
    if not client:
        raise oauth.OAuthError("invalid_client", "unknown client_id")
    redirect_uri = str(params.get("redirect_uri") or "")
    if redirect_uri not in client["redirect_uris"]:
        raise oauth.OAuthError("invalid_request", "redirect_uri is not registered")
    if params.get("code_challenge_method") != "S256":
        raise oauth.OAuthError("invalid_request", "code_challenge_method must be S256")
    if not params.get("code_challenge"):
        raise oauth.OAuthError("invalid_request", "code_challenge is required")
    return client


async def _oauth_error_response(
    params: dict[str, Any], exc: oauth.OAuthError, status: int = 400
) -> Response:
    redirect_uri = str(params.get("redirect_uri") or "")
    # Never redirect to an unvalidated URI: an attacker could otherwise use the
    # authorization endpoint as an open redirect by sending a bogus client_id.
    client = await oauth.get_client(str(params.get("client_id") or ""))
    safe_to_redirect = bool(
        client
        and redirect_uri in client["redirect_uris"]
        and params.get("state") is not None
    )
    if safe_to_redirect:
        return RedirectResponse(
            oauth.redirect_with(
                redirect_uri,
                {"error": exc.error, "error_description": exc.description, "state": params["state"]},
            ),
            status_code=303,
        )
    return JSONResponse(
        {"error": exc.error, "error_description": exc.description}, status_code=status
    )


@router.post("/oauth/token")
async def oauth_token(request: Request) -> Response:
    content_type = request.headers.get("content-type") or ""
    if "application/json" in content_type:
        body: dict[str, Any] = await request.json()
    else:
        form = await request.form()
        body = dict(form)
    grant = str(body.get("grant_type") or "")
    try:
        if grant == "authorization_code":
            tokens = await oauth.exchange_code(
                code=str(body.get("code") or ""),
                client_id=str(body.get("client_id") or ""),
                redirect_uri=str(body.get("redirect_uri") or ""),
                code_verifier=str(body.get("code_verifier") or ""),
            )
        elif grant == "refresh_token":
            tokens = await oauth.exchange_refresh(
                refresh_token=str(body.get("refresh_token") or ""),
                client_id=str(body.get("client_id") or ""),
            )
        else:
            raise oauth.OAuthError("unsupported_grant_type", "unknown grant_type")
    except oauth.OAuthError as exc:
        return JSONResponse(
            {"error": exc.error, "error_description": exc.description},
            status_code=400,
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(tokens, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


@router.post("/oauth/revoke")
async def oauth_revoke(request: Request) -> Response:
    content_type = request.headers.get("content-type") or ""
    body: dict[str, Any]
    if "application/json" in content_type:
        body = await request.json()
    else:
        body = dict(await request.form())
    token = str(body.get("token") or "")
    if token:
        digest = hashlib.sha256(token.encode()).hexdigest()
        await db.execute(
            "update oauth_refresh set revoked_at = now() where token_hash = $1 "
            "and revoked_at is null",
            digest,
        )
    return Response(status_code=200)


# --------------------------------------------------------------------------- billing


@router.get("/billing/fake/{invoice_id}")
async def fake_billing_page(request: Request, invoice_id: str, sig: str = "") -> Response:
    if settings.billing_provider != "fake":
        return render(
            request,
            "error.html",
            {"title": "Not found", "detail": "That payment page is not available."},
            status_code=404,
        )
    if not billing.verify_fake_signature(invoice_id, sig):
        return render(
            request,
            "error.html",
            {"title": "Link expired", "detail": "This payment link is invalid."},
            status_code=403,
        )
    invoice = await db.fetchrow(
        "select id, amount, currency, status from invoice where id = $1",
        parse_uuid(invoice_id, "invoice_id"),
    )
    if not invoice:
        return render(
            request,
            "error.html",
            {"title": "Invoice not found", "detail": "That invoice does not exist."},
            status_code=404,
        )
    return render(
        request, "billing/fake.html", {"invoice": dict(invoice), "sig": sig}
    )


@router.post("/billing/fake/{invoice_id}")
async def fake_billing_pay(request: Request, invoice_id: str) -> Response:
    if settings.billing_provider != "fake":
        return render(
            request,
            "error.html",
            {"title": "Not found", "detail": "That payment page is not available."},
            status_code=404,
        )
    form = await _form(request)
    sig = str(form.get("sig") or "")
    if not billing.verify_fake_signature(invoice_id, sig):
        return render(
            request,
            "error.html",
            {"title": "Link expired", "detail": "This payment link is invalid."},
            status_code=403,
        )
    await billing.mark_paid(invoice_id, provider="fake", paid_via="fake")
    return RedirectResponse(
        f"/billing/fake/{invoice_id}?sig={sig}&ok=Paid", status_code=303
    )


@router.post("/webhooks/stripe")
async def stripe_webhook(request: Request) -> Response:
    body = await request.body()
    signature = request.headers.get("stripe-signature") or ""
    if not billing.stripe_signature(body, signature, settings.stripe_webhook_secret):
        return JSONResponse({"error": "invalid signature"}, status_code=400)
    event = billing.stripe_event_from_body(body)
    result = await billing.handle_stripe_event(event)
    await db.execute(
        "insert into event (name, props) values ('stripe_webhook', $1)",
        {"type": event.get("type"), "result": result},
    )
    return JSONResponse({"received": True, "result": result})
