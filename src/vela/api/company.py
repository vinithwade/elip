"""Company-side endpoints: requisitions, shortlists, introductions, billing, ATS."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel

from .. import billing, db
from ..ats import configure_org_ats
from ..config import settings
from ..errors import ApiError
from ..ids import parse_uuid
from ..matching.role_spec import parse_role
from ..matching.shortlist import generate_shortlist
from ..notifications import enqueue_email
from ..pdf import render_invoice_pdf
from ..security import create_token, require_org

router = APIRouter(prefix="/v1/orgs", tags=["company"])

FLAT_INTERN_FEE = Decimal("3300.00")
FEE_RATE = Decimal("0.10")


class OrgSignup(BaseModel):
    name: str
    domain: str
    email: str


class RequisitionIn(BaseModel):
    title: str
    raw_text: str
    location: str | None = None


class ClarifyIn(BaseModel):
    answers: dict[str, Any]


class IntroIn(BaseModel):
    candidate_id: str


class HiredIn(BaseModel):
    base_salary: float
    currency: str = "USD"
    start_date: str | None = None


class AtsIn(BaseModel):
    kind: str = "none"
    config: dict[str, Any] = {}
    webhook_url: str | None = None
    webhook_secret: str | None = None


class RefundIn(BaseModel):
    reason: str = "3-month guarantee"


class OutcomeIn(BaseModel):
    outcome: str
    note: str | None = None


def _check_org(actor: dict, org_id: str) -> str:
    if str(actor.get("org_id")) != str(org_id):
        raise ApiError(403, "wrong-org", "You do not have access to this organisation")
    return str(parse_uuid(org_id, "org_id"))


async def _require_owner(actor: dict, org_id: str) -> None:
    role = await db.fetchval(
        "select role from org_user where id = $1 and org_id = $2", actor["sub"], org_id
    )
    if role != "owner":
        raise ApiError(403, "owner-only", "Only the organisation owner can do that")


async def _org_contact(org_id: str) -> str | None:
    return await db.fetchval(
        "select email from org_user where org_id = $1 order by created_at limit 1", org_id
    )


@router.post("", status_code=201)
async def create_org(body: OrgSignup) -> dict:
    """Dev-only open onboarding. Production uses operator-created invites."""
    if not settings.is_dev:
        raise ApiError(403, "invite-only", "Company onboarding is invite-only")
    org = await db.fetchrow(
        "insert into org (name, domain) values ($1, $2) returning id", body.name, body.domain
    )
    user = await db.fetchrow(
        """insert into org_user (org_id, email, name, role)
           values ($1, $2::citext, $2::text, 'owner')
           returning id""",
        org["id"],
        body.email.lower(),
    )
    token = create_token(str(user["id"]), "org_user", org_id=str(org["id"]))
    return {"org_id": str(org["id"]), "org_user_id": str(user["id"]), "access_token": token}


@router.get("/{org_id}")
async def get_org(org_id: str, actor: dict = Depends(require_org)) -> dict:
    org_id = _check_org(actor, org_id)
    row = await db.fetchrow(
        """select o.id, o.name, o.domain, o.ats_kind, o.ats_config, ou.email, ou.role
           from org o join org_user ou on ou.id = $2 where o.id = $1""",
        org_id,
        actor["sub"],
    )
    if not row:
        raise ApiError(404, "org-not-found", "Organisation not found")
    return {
        "id": str(row["id"]),
        "name": row["name"],
        "domain": row["domain"],
        "ats_kind": row["ats_kind"],
        "ats_config": {k: ("***" if "key" in k or "secret" in k else v) for k, v in (row["ats_config"] or {}).items()},
        "email": str(row["email"]),
        "role": row["role"],
    }


@router.put("/{org_id}/ats")
async def set_org_ats(
    org_id: str, body: AtsIn, actor: dict = Depends(require_org)
) -> dict:
    org_id = _check_org(actor, org_id)
    await _require_owner(actor, org_id)
    try:
        return await configure_org_ats(
            org_id, body.kind, body.config, body.webhook_url, body.webhook_secret
        )
    except Exception as exc:  # noqa: BLE001
        raise ApiError(422, "ats-config", str(exc)) from exc


@router.post("/{org_id}/requisitions", status_code=201)
async def create_requisition(
    org_id: str, body: RequisitionIn, actor: dict = Depends(require_org)
) -> dict:
    org_id = _check_org(actor, org_id)
    raw = body.raw_text + (f"\nLocation: {body.location}" if body.location else "")
    spec, result = await parse_role(raw)
    row = await db.fetchrow(
        """insert into requisition (org_id, created_by, title, raw_text, spec)
           values ($1, $2, $3, $4, $5) returning id""",
        org_id,
        actor["sub"],
        body.title,
        raw,
        spec,
    )
    return {
        "requisition_id": str(row["id"]),
        "spec": spec,
        "needs_clarification": spec.get("needs_clarification") or [],
        "model": result.model,
    }


@router.post("/{org_id}/requisitions/{requisition_id}/clarify")
async def clarify_requisition(
    org_id: str, requisition_id: str, body: ClarifyIn, actor: dict = Depends(require_org)
) -> dict:
    org_id = _check_org(actor, org_id)
    requisition_id = str(parse_uuid(requisition_id, "requisition_id"))
    req = await db.fetchrow(
        "select id, spec, raw_text from requisition where id = $1 and org_id = $2",
        requisition_id,
        org_id,
    )
    if not req:
        raise ApiError(404, "requisition-not-found", "Requisition not found")
    raw = req["raw_text"] + "\nAnswers:\n" + "\n".join(
        f"- {k}: {v}" for k, v in body.answers.items()
    )
    spec, _ = await parse_role(raw)
    spec["needs_clarification"] = []
    await db.execute(
        "update requisition set spec = $1, raw_text = $2 where id = $3", spec, raw, requisition_id
    )
    return {"requisition_id": requisition_id, "spec": spec}


@router.post("/{org_id}/requisitions/{requisition_id}/shortlist", status_code=202)
async def request_shortlist(
    org_id: str, requisition_id: str, actor: dict = Depends(require_org)
) -> dict:
    org_id = _check_org(actor, org_id)
    requisition_id = str(parse_uuid(requisition_id, "requisition_id"))
    result = await generate_shortlist(org_id=org_id, requisition_id=requisition_id)
    if result["status"] == "not_found":
        raise ApiError(404, "requisition-not-found", "Requisition not found")
    return result


@router.get("/{org_id}/requisitions/{requisition_id}/shortlist")
async def get_shortlist(
    org_id: str, requisition_id: str, actor: dict = Depends(require_org)
) -> dict:
    org_id = _check_org(actor, org_id)
    requisition_id = parse_uuid(requisition_id, "requisition_id")
    exists = await db.fetchval(
        "select 1 from requisition where id = $1 and org_id = $2", requisition_id, org_id
    )
    if not exists:
        raise ApiError(404, "requisition-not-found", "Requisition not found")

    rows = await db.fetch(
        """select m.candidate_id, m.rank, m.score, m.reason,
                  c.name, c.headline, c.location_text, c.email,
                  i.id as intro_id, i.state as intro_state, i.outcome as intro_outcome,
                  i.interview_at
           from match_result m
           join candidate c on c.id = m.candidate_id
           left join introduction i
             on i.requisition_id = m.requisition_id and i.candidate_id = m.candidate_id
           where m.requisition_id = $1 and m.direction = 'role_candidate'
           order by m.rank""",
        requisition_id,
    )
    items = []
    for r in rows:
        released = r["intro_state"] in {"contact_released", "hired"}
        items.append(
            {
                "candidate_id": str(r["candidate_id"]),
                "display_name": r["name"] or "Candidate",
                "headline": r["headline"],
                "score": float(r["score"]) if r["score"] is not None else None,
                "location": r["location_text"],
                "fit": (r["reason"] or {}).get("fit", []),
                "gaps": (r["reason"] or {}).get("gaps", []),
                "verify": (r["reason"] or {}).get("verify", []),
                "why_role_may_appeal": (r["reason"] or {}).get("why_role_may_appeal"),
                "interest": "accepted" if released else "unknown",
                "contact": r["email"] if released else None,
                "intro_state": r["intro_state"],
                "intro_outcome": r["intro_outcome"],
                "interview_at": r["interview_at"].isoformat() if r["interview_at"] else None,
                "introduction_id": str(r["intro_id"]) if r["intro_id"] else None,
            }
        )
    return {"items": items, "count": len(items)}


@router.post("/{org_id}/requisitions/{requisition_id}/introductions", status_code=201)
async def request_introduction(
    org_id: str, requisition_id: str, body: IntroIn, actor: dict = Depends(require_org)
) -> dict:
    org_id = _check_org(actor, org_id)
    requisition_id = parse_uuid(requisition_id, "requisition_id")
    candidate_id = parse_uuid(body.candidate_id, "candidate_id")

    match = await db.fetchrow(
        """select id from match_result
           where requisition_id = $1 and candidate_id = $2 and direction = 'role_candidate'""",
        requisition_id,
        candidate_id,
    )
    if not match:
        raise ApiError(404, "not-shortlisted", "That candidate is not on this shortlist")

    row = await db.fetchrow(
        """insert into introduction (requisition_id, candidate_id, match_id, state, requested_at)
           values ($1, $2, $3, 'requested', now())
           on conflict (requisition_id, candidate_id) do nothing
           returning id, state, requested_at""",
        requisition_id,
        candidate_id,
        match["id"],
    )
    if not row:
        raise ApiError(409, "introduction-exists", "An introduction already exists")

    context = await db.fetchrow(
        """select r.title, o.name as org_name, c.email as candidate_email,
                  c.name as candidate_name
           from requisition r join org o on o.id = r.org_id
           join candidate c on c.id = $2
           where r.id = $1""",
        requisition_id,
        candidate_id,
    )
    if context:
        await enqueue_email(
            "intro_requested",
            {
                "candidate_email": str(context["candidate_email"]),
                "candidate_name": context["candidate_name"],
                "company": context["org_name"],
                "role": context["title"],
            },
        )
    return {
        "introduction_id": str(row["id"]),
        "state": "requested",
        "expires_in_days": 7,
        "note": "Contact details are shared only if the candidate accepts.",
    }


@router.get("/{org_id}/introductions")
async def list_introductions(org_id: str, actor: dict = Depends(require_org)) -> dict:
    org_id = _check_org(actor, org_id)
    rows = await db.fetch(
        """select i.id, i.state, i.requested_at, i.released_at, i.hired_at,
                  i.outcome, i.outcome_at, i.interview_at, r.title, c.name, c.email
           from introduction i
           join requisition r on r.id = i.requisition_id
           join candidate c on c.id = i.candidate_id
           where r.org_id = $1
           order by i.created_at desc""",
        org_id,
    )
    items = []
    for r in rows:
        items.append(
            {
                "introduction_id": str(r["id"]),
                "state": r["state"],
                "role": r["title"],
                "candidate_name": r["name"],
                "contact": r["email"] if r["state"] in {"contact_released", "hired"} else None,
                "requested_at": r["requested_at"].isoformat() if r["requested_at"] else None,
                "released_at": r["released_at"].isoformat() if r["released_at"] else None,
                "hired_at": r["hired_at"].isoformat() if r["hired_at"] else None,
                "outcome": r["outcome"],
                "outcome_at": r["outcome_at"].isoformat() if r["outcome_at"] else None,
                "interview_at": r["interview_at"].isoformat() if r["interview_at"] else None,
            }
        )
    return {"items": items}


@router.post("/{org_id}/introductions/{intro_id}/outcome")
async def record_outcome(
    org_id: str, intro_id: str, body: OutcomeIn, actor: dict = Depends(require_org)
) -> dict:
    """Record what happened after contact release.

    This is the label that tells us whether ranking and reasons are actually working.
    It never changes consent: a rejection does not retract the candidate's released contact.
    """
    org_id = _check_org(actor, org_id)
    intro_id = parse_uuid(intro_id, "intro_id")
    if body.outcome not in {"interview", "rejected", "withdrawn", "hired"}:
        raise ApiError(
            422, "outcome-invalid", "outcome must be interview, rejected, withdrawn, or hired"
        )
    row = await db.fetchrow(
        """update introduction i
           set outcome = $3::text,
               outcome_at = now(),
               outcome_note = $4,
               interview_at = case
                 when $3::text in ('interview', 'hired') then coalesce(i.interview_at, now())
                 else i.interview_at end
           from requisition r
           where i.id = $1 and r.id = i.requisition_id and r.org_id = $2
           returning i.id, i.state, i.outcome, i.outcome_at, i.interview_at""",
        intro_id,
        org_id,
        body.outcome,
        (body.note or "").strip()[:1000] or None,
    )
    if not row:
        raise ApiError(404, "introduction-not-found", "Introduction not found")
    await db.execute(
        "insert into event (name, org_id, props) values ('intro_outcome', $1, $2)",
        org_id,
        {"introduction_id": str(intro_id), "outcome": body.outcome},
    )
    return {
        **{k: row[k] for k in ("state", "outcome")},
        "introduction_id": str(row["id"]),
        "outcome_at": row["outcome_at"].isoformat(),
        "interview_at": row["interview_at"].isoformat() if row["interview_at"] else None,
    }


@router.get("/{org_id}/analytics")
async def analytics(org_id: str, actor: dict = Depends(require_org)) -> dict:
    org_id = _check_org(actor, org_id)
    rows = await db.fetch(
        """select r.id as requisition_id, r.title,
                  (select count(*) from match_result m
                     where m.requisition_id = r.id and m.direction = 'role_candidate') as shortlisted,
                  (select count(*) from introduction i
                     where i.requisition_id = r.id and i.requested_at is not null) as intros_requested,
                  (select count(*) from introduction i
                     where i.requisition_id = r.id
                       and i.state in ('contact_released', 'hired')) as accepted,
                  (select count(*) from introduction i
                     where i.requisition_id = r.id and i.interview_at is not null) as interviews,
                  (select count(*) from introduction i
                     where i.requisition_id = r.id
                       and (i.state = 'hired' or i.outcome = 'hired')) as hires,
                  (select count(*) from introduction i
                     where i.requisition_id = r.id and i.state = 'declined') as declined,
                  (select avg(m.score) from match_result m
                     where m.requisition_id = r.id and m.direction = 'role_candidate') as avg_score
           from requisition r
           where r.org_id = $1
           order by r.created_at desc""",
        org_id,
    )
    totals = {
        "shortlisted": sum(int(r["shortlisted"] or 0) for r in rows),
        "intros_requested": sum(int(r["intros_requested"] or 0) for r in rows),
        "accepted": sum(int(r["accepted"] or 0) for r in rows),
        "interviews": sum(int(r["interviews"] or 0) for r in rows),
        "hires": sum(int(r["hires"] or 0) for r in rows),
        "declined": sum(int(r["declined"] or 0) for r in rows),
    }
    bands = await db.fetch(
        """select case
                    when m.score >= 0.75 then 'high'
                    when m.score >= 0.55 then 'mid'
                    else 'low' end as band,
                  count(*) as shortlisted,
                  count(i.id) filter (where i.interview_at is not null) as interviews,
                  count(i.id) filter (where i.outcome = 'hired' or i.state = 'hired') as hires
           from match_result m
           join requisition r on r.id = m.requisition_id
           left join introduction i
             on i.requisition_id = m.requisition_id and i.candidate_id = m.candidate_id
           where r.org_id = $1 and m.direction = 'role_candidate'
           group by band order by band""",
        org_id,
    )
    totals["accept_rate"] = (
        round(totals["accepted"] / totals["intros_requested"], 4)
        if totals["intros_requested"]
        else None
    )
    totals["hire_rate"] = (
        round(totals["hires"] / totals["accepted"], 4) if totals["accepted"] else None
    )
    return {
        "totals": totals,
        "requisitions": [
            {
                **{k: r[k] for k in r.keys() if k not in {"requisition_id", "avg_score"}},
                "requisition_id": str(r["requisition_id"]),
                "avg_score": round(float(r["avg_score"]), 4) if r["avg_score"] is not None else None,
            }
            for r in rows
        ],
        "score_bands": [dict(b) for b in bands],
    }


@router.post("/{org_id}/introductions/{intro_id}/hired")
async def report_hire(
    org_id: str, intro_id: str, body: HiredIn, actor: dict = Depends(require_org)
) -> dict:
    org_id = _check_org(actor, org_id)
    intro_id = parse_uuid(intro_id, "intro_id")
    async with db.transaction() as conn:
        intro = await conn.fetchrow(
            """select i.id, i.state, r.org_id, r.title, c.name as candidate_name
               from introduction i join requisition r on r.id = i.requisition_id
               join candidate c on c.id = i.candidate_id
               where i.id = $1 and r.org_id = $2 for update""",
            intro_id,
            org_id,
        )
        if not intro:
            raise ApiError(404, "introduction-not-found", "Introduction not found")
        if intro["state"] not in {"contact_released", "hired"}:
            raise ApiError(
                409, "introduction-state", "Contact has not been released for this person"
            )

        existing = await conn.fetchrow(
            "select id, amount, currency, status, hosted_url, provider from invoice "
            "where introduction_id = $1",
            intro_id,
        )
        if existing:
            return {
                "invoice_id": str(existing["id"]),
                "amount": float(existing["amount"]),
                "currency": existing["currency"],
                "status": existing["status"],
                "hosted_url": existing["hosted_url"],
                "provider": existing["provider"],
                "duplicate": True,
            }

        amount = (
            FLAT_INTERN_FEE
            if body.base_salary <= 0
            else (Decimal(str(body.base_salary)) * FEE_RATE).quantize(Decimal("0.01"))
        )
        currency = body.currency.upper()

        await conn.execute(
            "update introduction set state = 'hired', hired_at = now() where id = $1", intro_id
        )
        invoice = await conn.fetchrow(
            """insert into invoice (org_id, introduction_id, amount, currency, status, issued_at, due_at)
               values ($1, $2, $3, $4, 'issued', now(), now() + interval '14 days')
               returning id, org_id, amount, currency, status, due_at""",
            org_id,
            intro_id,
            amount,
            currency,
        )
        await conn.execute(
            "insert into audit_log (actor_type, actor_id, action, object_type, object_id, after) "
            "values ('company', $1, 'hire_reported', 'introduction', $2, $3)",
            actor["sub"],
            intro_id,
            {"amount": str(amount), "currency": currency},
        )

    checkout = await billing.create_checkout(dict(invoice))
    org_email = await _org_contact(org_id)
    if org_email:
        await enqueue_email(
            "invoice_issued",
            {
                "org_email": org_email,
                "candidate_name": intro["candidate_name"],
                "role": intro["title"],
                "amount_text": f"{currency} {amount:,.2f}",
                "amount": float(amount),
            },
        )
    return {
        "invoice_id": str(invoice["id"]),
        "amount": float(invoice["amount"]),
        "currency": invoice["currency"],
        "status": invoice["status"],
        "due_at": invoice["due_at"].isoformat(),
        "hosted_url": checkout["hosted_url"],
        "provider": checkout["provider"],
        "terms": "10% of first-year base salary; $3,300 flat for internships/equity-only. "
        "Full refund for 90 days if the hire does not start.",
    }


@router.get("/{org_id}/invoices")
async def list_invoices(org_id: str, actor: dict = Depends(require_org)) -> dict:
    org_id = _check_org(actor, org_id)
    rows = await db.fetch(
        """select id, introduction_id, amount, currency, status, issued_at, due_at, paid_at,
                  hosted_url, provider, refunded_at
           from invoice where org_id = $1 order by created_at desc""",
        org_id,
    )
    return {
        "items": [
            {
                "invoice_id": str(r["id"]),
                "introduction_id": str(r["introduction_id"]) if r["introduction_id"] else None,
                "amount": float(r["amount"]),
                "currency": r["currency"],
                "status": r["status"],
                "issued_at": r["issued_at"].isoformat() if r["issued_at"] else None,
                "due_at": r["due_at"].isoformat() if r["due_at"] else None,
                "paid_at": r["paid_at"].isoformat() if r["paid_at"] else None,
                "refunded_at": r["refunded_at"].isoformat() if r["refunded_at"] else None,
                "hosted_url": r["hosted_url"],
                "provider": r["provider"],
            }
            for r in rows
        ]
    }


@router.post("/{org_id}/invoices/{invoice_id}/pay")
async def pay_invoice(
    org_id: str, invoice_id: str, actor: dict = Depends(require_org)
) -> dict:
    org_id = _check_org(actor, org_id)
    invoice = await db.fetchrow(
        "select id, org_id, amount, currency, status from invoice where id = $1 and org_id = $2",
        parse_uuid(invoice_id, "invoice_id"),
        org_id,
    )
    if not invoice:
        raise ApiError(404, "invoice-not-found", "Invoice not found")
    if invoice["status"] != "issued":
        raise ApiError(409, "invoice-status", f"Invoice is already {invoice['status']}")
    if settings.billing_provider == "manual":
        raise ApiError(
            409,
            "payment-manual",
            "Online payment is not enabled; settle this invoice by bank transfer",
        )
    checkout = await billing.create_checkout(dict(invoice))
    return {"invoice_id": str(invoice["id"]), **checkout}


@router.post("/{org_id}/invoices/{invoice_id}/refund")
async def refund_invoice(
    org_id: str, invoice_id: str, body: RefundIn, actor: dict = Depends(require_org)
) -> dict:
    org_id = _check_org(actor, org_id)
    await _require_owner(actor, org_id)
    invoice = await db.fetchrow(
        """select id, status, paid_at from invoice where id = $1 and org_id = $2""",
        parse_uuid(invoice_id, "invoice_id"),
        org_id,
    )
    if not invoice:
        raise ApiError(404, "invoice-not-found", "Invoice not found")
    if invoice["status"] != "paid":
        raise ApiError(409, "invoice-status", "Only a paid invoice can be refunded")
    if invoice["paid_at"] and (await db.fetchval("select now() - $1 < interval '90 days'", invoice["paid_at"])) is False:
        raise ApiError(409, "refund-window", "The 90-day guarantee window has closed")
    try:
        return await billing.refund(str(invoice["id"]), body.reason)
    except billing.BillingError as exc:
        raise ApiError(422, "refund-failed", str(exc)) from exc


@router.get("/{org_id}/invoices/{invoice_id}/pdf")
async def invoice_pdf(
    org_id: str, invoice_id: str, actor: dict = Depends(require_org)
) -> Response:
    org_id = _check_org(actor, org_id)
    row = await db.fetchrow(
        """select i.id, i.amount, i.currency, i.status, i.issued_at, i.due_at, i.paid_at,
                  o.name as org_name, r.title as role, c.name as candidate_name
           from invoice i join org o on o.id = i.org_id
           left join introduction intro on intro.id = i.introduction_id
           left join requisition r on r.id = intro.requisition_id
           left join candidate c on c.id = intro.candidate_id
           where i.id = $1 and i.org_id = $2""",
        parse_uuid(invoice_id, "invoice_id"),
        org_id,
    )
    if not row:
        raise ApiError(404, "invoice-not-found", "Invoice not found")
    pdf = render_invoice_pdf(dict(row))
    return Response(
        pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="invoice-{row["id"]}.pdf"'},
    )
