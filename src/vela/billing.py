"""Billing provider boundary.

`fake` mode is the default so the full hire → invoice → paid loop works locally with no
Stripe account. `stripe` mode creates Checkout Sessions and verifies webhook signatures;
the rest of the application only ever sees an invoice row and a hosted URL.

Money is stored as `numeric(12,2)` in Postgres and converted to integer minor units only at
the provider boundary.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode

import httpx

from . import db
from .config import settings
from .notifications import enqueue_email


class BillingError(RuntimeError):
    pass


def _fake_signature(invoice_id: str) -> str:
    return hmac.new(
        settings.jwt_secret.encode(), f"fake-pay|{invoice_id}".encode(), hashlib.sha256
    ).hexdigest()[:40]


def verify_fake_signature(invoice_id: str, signature: str) -> bool:
    return hmac.compare_digest(_fake_signature(invoice_id), signature or "")


def stripe_signature(payload: bytes, header: str, secret: str, tolerance: int = 300) -> bool:
    """Verify `Stripe-Signature: t=...,v1=...` without the Stripe SDK."""
    if not header or not secret:
        return False
    parts = {}
    for item in header.split(","):
        if "=" in item:
            key, value = item.split("=", 1)
            parts.setdefault(key.strip(), []).append(value.strip())
    try:
        timestamp = int(parts["t"][0])
    except (KeyError, ValueError, IndexError):
        return False
    if abs(time.time() - timestamp) > tolerance:
        return False
    signed = f"{timestamp}.".encode() + payload
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, candidate) for candidate in parts.get("v1", []))


async def create_checkout(invoice: dict[str, Any]) -> dict[str, str | None]:
    invoice_id = str(invoice["id"])
    amount = Decimal(str(invoice["amount"]))
    currency = str(invoice["currency"]).upper()
    if settings.billing_provider == "manual":
        # Invoicing without an online payment provider. The invoice stays payable by
        # bank transfer and an operator marks it paid from the admin surface.
        await db.execute(
            "update invoice set provider = 'manual', hosted_url = null where id = $1",
            invoice["id"],
        )
        return {"provider": "manual", "provider_ref": None, "hosted_url": None}
    if settings.billing_provider == "fake":
        url = settings.public_url(f"/billing/fake/{invoice_id}?sig={_fake_signature(invoice_id)}")
        ref = f"fake_{invoice_id[:8]}"
        await db.execute(
            "update invoice set provider = 'fake', provider_ref = $2, hosted_url = $3 where id = $1",
            invoice["id"],
            ref,
            url,
        )
        return {"provider": "fake", "provider_ref": ref, "hosted_url": url}

    if not settings.stripe_secret_key:
        raise BillingError("STRIPE_SECRET_KEY is not configured")
    minor = int((amount * 100).quantize(Decimal("1")))
    data = {
        "mode": "payment",
        "success_url": settings.app_url("/company/invoices?paid=1"),
        "cancel_url": settings.app_url("/company/invoices?cancelled=1"),
        "client_reference_id": invoice_id,
        "metadata[invoice_id]": invoice_id,
        "metadata[org_id]": str(invoice["org_id"]),
        "line_items[0][quantity]": "1",
        "line_items[0][price_data][currency]": currency.lower(),
        "line_items[0][price_data][unit_amount]": str(minor),
        "line_items[0][price_data][product_data][name]": f"Vela placement fee — {currency} {amount:,.2f}",
    }
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            "https://api.stripe.com/v1/checkout/sessions",
            headers={"Authorization": f"Bearer {settings.stripe_secret_key}"},
            data=data,
        )
    if resp.status_code >= 400:
        raise BillingError(f"stripe checkout failed: {resp.status_code} {resp.text[:300]}")
    body = resp.json()
    await db.execute(
        "update invoice set provider = 'stripe', provider_ref = $2, hosted_url = $3 where id = $1",
        invoice["id"],
        body["id"],
        body["url"],
    )
    return {"provider": "stripe", "provider_ref": body["id"], "hosted_url": body["url"]}


async def mark_paid(
    invoice_id: str, *, provider: str, provider_ref: str | None = None, paid_via: str | None = None
) -> dict | None:
    row = await db.fetchrow(
        """update invoice
           set status = 'paid', paid_at = now(), provider = $2,
               provider_ref = coalesce($3, provider_ref), paid_via = coalesce($4, paid_via)
           where id = $1 and status in ('issued', 'draft')
           returning id, org_id, amount, currency, status""",
        invoice_id,
        provider,
        provider_ref,
        paid_via,
    )
    if not row:
        return None
    org_email = await db.fetchval(
        "select email from org_user where org_id = $1 order by created_at limit 1", row["org_id"]
    )
    if org_email:
        await enqueue_email(
            "invoice_paid",
            {"org_email": str(org_email), "invoice_id": str(row["id"])},
        )
    await db.execute(
        "insert into event (name, org_id, props) values ('invoice_paid', $1, $2)",
        row["org_id"],
        {"invoice_id": str(row["id"]), "amount": str(row["amount"])},
    )
    return dict(row)


async def refund(invoice_id: str, reason: str = "guarantee") -> dict:
    invoice = await db.fetchrow(
        "select id, amount, currency, status, provider, paid_via from invoice where id = $1",
        invoice_id,
    )
    if not invoice:
        raise BillingError("invoice not found")
    if invoice["status"] != "paid":
        raise BillingError("only paid invoices can be refunded")
    if settings.billing_provider == "stripe" and invoice["paid_via"]:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                "https://api.stripe.com/v1/refunds",
                headers={"Authorization": f"Bearer {settings.stripe_secret_key}"},
                data={"payment_intent": invoice["paid_via"]},
            )
        if resp.status_code >= 400:
            raise BillingError(f"stripe refund failed: {resp.status_code} {resp.text[:300]}")
    await db.execute(
        "update invoice set status = 'refunded', refunded_at = now() where id = $1", invoice_id
    )
    await db.execute(
        "insert into audit_log (actor_type, action, object_type, object_id, after) "
        "values ('system', 'invoice_refunded', 'invoice', $1, $2)",
        invoice["id"],
        {"reason": reason, "amount": str(invoice["amount"])},
    )
    return {"invoice_id": str(invoice["id"]), "status": "refunded"}


async def handle_stripe_event(event: dict[str, Any]) -> str:
    kind = event.get("type")
    obj = (event.get("data") or {}).get("object") or {}
    if kind == "checkout.session.completed":
        invoice_id = (obj.get("metadata") or {}).get("invoice_id") or obj.get("client_reference_id")
        if invoice_id:
            await mark_paid(
                invoice_id,
                provider="stripe",
                provider_ref=obj.get("id"),
                paid_via=obj.get("payment_intent"),
            )
            return "paid"
    if kind in {"charge.refunded", "refund.updated"}:
        if kind == "refund.updated" and obj.get("status") != "succeeded":
            return "ignored_refund"
        payment_intent = obj.get("payment_intent") or obj.get("id")
        if payment_intent:
            row = await db.fetchrow(
                """update invoice set status = 'refunded', refunded_at = now()
                   where paid_via = $1 and status = 'paid'
                   returning id""",
                str(payment_intent),
            )
            if row:
                await db.execute(
                    "insert into event (name, props) values ('invoice_refunded', $1)",
                    {"invoice_id": str(row["id"]), "source": "stripe"},
                )
                return "refunded"
        return "ignored_refund"
    return "ignored"


def stripe_event_from_body(payload: bytes) -> dict[str, Any]:
    return json.loads(payload.decode() or "{}")


def form_encode(data: dict[str, str]) -> str:
    return urlencode(data)
