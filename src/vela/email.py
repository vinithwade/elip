"""Email delivery providers.

`log` is the offline default: it prints the message to the process log so a developer can
complete an OTP flow with no inbox. Production selects `postmark`, `smtp` (Mailpit, SES
SMTP, Postmark SMTP) or `ses`.
"""

from __future__ import annotations

import asyncio
import smtplib
from email.message import EmailMessage

import httpx

from .config import settings


class EmailError(RuntimeError):
    pass


async def send_email(
    to: str,
    subject: str,
    text: str,
    *,
    html: str | None = None,
    reply_to: str | None = None,
) -> bool:
    if settings.email_backend == "log":
        print(f"[email] to={to} subject={subject!r}\n{text}\n")
        return True
    if settings.email_backend == "postmark":
        if not settings.postmark_token:
            raise EmailError("EMAIL_BACKEND=postmark requires POSTMARK_TOKEN")
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                "https://api.postmarkapp.com/email",
                headers={
                    "X-Postmark-Server-Token": settings.postmark_token,
                    "Accept": "application/json",
                },
                json={
                    "From": settings.email_from,
                    "To": to,
                    "Subject": subject,
                    "TextBody": text,
                    "HtmlBody": html or "",
                    "MessageStream": "outbound",
                    **({"ReplyTo": reply_to} if reply_to else {}),
                },
            )
            if resp.status_code >= 400:
                raise EmailError(f"postmark {resp.status_code}: {resp.text[:300]}")
            return True
    if settings.email_backend == "smtp":
        return await _send_smtp(to, subject, text, html=html, reply_to=reply_to)
    if settings.email_backend == "ses":
        return await _send_ses(to, subject, text, html=html, reply_to=reply_to)
    raise EmailError(f"unknown EMAIL_BACKEND {settings.email_backend!r}")


def _message(
    to: str, subject: str, text: str, *, html: str | None, reply_to: str | None
) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = settings.email_from
    msg["To"] = to
    msg["Subject"] = subject
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    return msg


async def _send_smtp(
    to: str, subject: str, text: str, *, html: str | None, reply_to: str | None
) -> bool:
    msg = _message(to, subject, text, html=html, reply_to=reply_to)

    def _send() -> None:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20) as smtp:
            if settings.smtp_starttls:
                smtp.starttls()
            if settings.smtp_user:
                smtp.login(settings.smtp_user, settings.smtp_password)
            smtp.send_message(msg)

    await asyncio.to_thread(_send)
    return True


async def _send_ses(
    to: str, subject: str, text: str, *, html: str | None, reply_to: str | None
) -> bool:
    def _send() -> None:
        import boto3

        client = boto3.client("ses", region_name=settings.ses_region)
        body: dict = {"Text": {"Data": text}}
        if html:
            body["Html"] = {"Data": html}
        kwargs: dict = {
            "Source": settings.email_from,
            "Destination": {"ToAddresses": [to]},
            "Message": {"Subject": {"Data": subject}, "Body": body},
        }
        if reply_to:
            kwargs["ReplyToAddresses"] = [reply_to]
        client.send_email(**kwargs)

    await asyncio.to_thread(_send)
    return True
