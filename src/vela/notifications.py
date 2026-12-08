"""Transactional notifications.

Routing rules live here, not in route handlers: a route records an event (or an outbox row)
and the worker renders and sends it. That keeps HTTP latency independent of an email
provider and makes every message replayable.
"""

from __future__ import annotations

import html
from typing import Any

from . import db
from .config import settings


def _link(path: str) -> str:
    return settings.app_url(path)


def _html(text: str) -> str:
    body = "<br>".join(html.escape(line) for line in text.splitlines())
    return (
        "<div style=\"font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;"
        "font-size:15px;line-height:1.55;color:#17201b;max-width:560px\">"
        f"<div style=\"white-space:normal\">{body}</div>"
        "<hr style=\"border:none;border-top:1px solid #e6e3d8;margin:24px 0\">"
        "<p style=\"font-size:12px;color:#6b746f\">Vela matches people to roles with cited "
        "reasons. Companies only see your contact details after you accept an introduction.</p>"
        "</div>"
    )


def render(topic: str, payload: dict[str, Any]) -> tuple[str, str, str, str | None]:
    """Return (to, subject, text, html) for an outbox topic."""
    p = payload
    if topic == "otp":
        to = str(p["email"])
        minutes = p.get("minutes", settings.otp_ttl_minutes)
        subject = f"Your Vela sign-in code: {p['code']}"
        text = (
            f"Your Vela sign-in code is {p['code']}.\n\n"
            f"It expires in {minutes} minutes and can be used once.\n"
            "If you did not request it, ignore this email."
        )
        return to, subject, text, _html(text)

    if topic == "digest":
        from .matching.digest_email import render_digest

        to = str(p["email"])
        subject, text = render_digest(p)
        return to, subject, text, _html(text)

    if topic == "welcome":
        to = str(p["email"])
        subject = "Welcome to Vela"
        text = (
            f"Hi {p.get('name') or 'there'},\n\n"
            "Vela sends one short digest when a role genuinely fits what you asked for. "
            "Every reason is quoted from the posting or your own profile, and nothing is "
            "sent to a company without your approval.\n\n"
            f"Start here: {_link('/app')}\n\n"
            "You can pause or delete your profile at any time."
        )
        return to, subject, text, _html(text)

    if topic == "org_invite":
        to = str(p["email"])
        subject = f"You are invited to {p.get('org_name') or 'Vela'} on Vela"
        text = (
            f"{p.get('inviter') or 'An operator'} invited you to review candidates for "
            f"{p.get('org_name') or 'your company'}.\n\n"
            f"Accept the invite: {p['invite_url']}\n\n"
            "The link expires in 7 days. You will sign in with a one-time email code."
        )
        return to, subject, text, _html(text)

    if topic == "intro_requested":
        to = str(p["candidate_email"])
        subject = f"{p.get('company') or 'A company'} would like an introduction"
        text = (
            f"Hi {str(p.get('candidate_name') or 'there').split()[0]},\n\n"
            f"{p.get('company') or 'A company'} is hiring for {p.get('role') or 'a role'} "
            "and asked to be introduced.\n\n"
            "Your email is not shared until you accept. You can accept or decline here:\n"
            f"{_link('/app/introductions')}\n\n"
            "If you accept, they receive your email address and you can take it from there.")
        return to, subject, text, _html(text)

    if topic == "intro_accepted":
        to = str(p["org_email"])
        subject = f"{p.get('candidate_name') or 'A candidate'} accepted your introduction"
        text = (
            f"{p.get('candidate_name') or 'The candidate'} accepted the introduction for "
            f"{p.get('role') or 'your role'}.\n\n"
            f"Contact: {p.get('candidate_email')}\n\n"
            f"Manage introductions: {_link('/company/introductions')}\n\n"
            "Report a hire from the introduction page so the invoice is generated correctly.")
        return to, subject, text, _html(text)

    if topic == "intro_declined":
        to = str(p["org_email"])
        subject = "An introduction was declined"
        text = (
            f"The candidate declined the introduction for {p.get('role') or 'your role'}.\n\n"
            "Their contact details were not released. You can ask for another introduction "
            f"from the shortlist: {_link('/company')}"
        )
        return to, subject, text, _html(text)

    if topic == "application_sent":
        to = str(p["candidate_email"])
        subject = f"Application sent: {p.get('title') or 'role'}"
        text = (
            f"Your application for {p.get('title') or 'the role'} at "
            f"{p.get('company') or 'the company'} was sent.\n\n"
            f"Track it: {_link('/app/applications')}\n\n"
            "We only send applications you explicitly approved.")
        return to, subject, text, _html(text)

    if topic == "invoice_issued":
        to = str(p["org_email"])
        amount = p.get("amount_text") or p.get("amount")
        subject = f"Invoice for {p.get('candidate_name') or 'your hire'}"
        text = (
            f"An invoice for {amount} has been issued for the hire of "
            f"{p.get('candidate_name') or 'a candidate'} for {p.get('role') or 'your role'}.\n\n"
            f"Pay or download it: {_link('/company/invoices')}\n\n"
            "Terms: 10% of first-year base salary; $3,300 flat for internships or "
            "equity-only roles. A full refund is available for 90 days if the hire does "
            "not start."
        )
        return to, subject, text, _html(text)

    if topic == "invoice_paid":
        to = str(p["org_email"])
        subject = "Payment received"
        text = (
            f"We received payment for invoice {p.get('invoice_id')}.\n\n"
            f"View it: {_link('/company/invoices')}"
        )
        return to, subject, text, _html(text)

    if topic == "deletion_scheduled":
        to = str(p["email"])
        subject = "Your Vela profile is scheduled for deletion"
        text = (
            f"Hi {str(p.get('name') or 'there').split()[0]},\n\n"
            f"Your profile is scheduled for permanent deletion on {p.get('delete_after')}.\n"
            "Until then you can cancel from settings. After deletion we keep only the "
            "minimum records required for tax and fraud prevention, with your identity "
            "removed.\n\n"
            f"{_link('/app/settings')}"
        )
        return to, subject, text, _html(text)

    raise ValueError(f"unknown notification topic {topic!r}")


async def enqueue_email(topic: str, payload: dict[str, Any]) -> None:
    await db.execute(
        "insert into outbox (topic, payload) values ($1, $2)",
        topic,
        payload,
    )


async def is_suppressed(email: str) -> bool:
    try:
        return bool(
            await db.fetchval(
                "select 1 from email_suppression where email = $1::citext", email.lower()
            )
        )
    except Exception:  # noqa: BLE001 - a missing table must not block dev OTPs
        return False


async def send_payload(topic: str, payload: dict[str, Any]) -> None:
    """Render and send one notification, respecting suppression."""
    from .email import send_email

    to, subject, text, html = render(topic, payload)
    if await is_suppressed(to):
        await db.execute(
            "insert into event (name, props) values ('email_suppressed', $1)",
            {"topic": topic},
        )
        return
    await send_email(to, subject, text, html=html, reply_to=settings.email_reply_to or None)
    await db.execute(
        "insert into event (name, props) values ('email_sent', $1)",
        {"topic": topic},
    )
