"""ATS / webhook write-back for applications.

A candidate applying to a managed role expects the company to receive it. This module
delivers the application to the company's ATS (Greenhouse Harvest) or a signed webhook,
with SSRF protection and a durable retry through the job queue.

Delivery is deliberately separate from the candidate's action: the application is stored
first, then delivered at least once. A provider outage never loses an application.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import socket
from typing import Any
from urllib.parse import urlsplit

import httpcore
import httpx

from . import db
from .config import settings


class DeliveryError(RuntimeError):
    pass


def _is_public_ip(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


async def assert_public_url(url: str) -> None:
    if settings.webhook_allow_private:
        return
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise DeliveryError("webhook URL must be http(s)")
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, parts.hostname, None)
    except OSError as exc:
        raise DeliveryError(f"could not resolve webhook host: {exc}") from exc
    addresses = {info[4][0] for info in infos}
    if not addresses or not all(_is_public_ip(addr) for addr in addresses):
        raise DeliveryError("webhook URL resolves to a private address")


class _PinnedStream(httpcore.AsyncNetworkStream):
    """Delegate a stream while remembering the address it actually connected to."""

    def __init__(self, inner: httpcore.AsyncNetworkStream) -> None:
        self._inner = inner

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return await self._inner.read(max_bytes, timeout)

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        await self._inner.write(buffer, timeout)

    async def aclose(self) -> None:
        await self._inner.aclose()

    async def start_tls(
        self,
        ssl_context: Any,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        inner = await self._inner.start_tls(ssl_context, server_hostname, timeout)
        return _PinnedStream(inner)

    def get_extra_info(self, info: str) -> Any:
        return self._inner.get_extra_info(info)


class PublicOnlyBackend(httpcore.AsyncNetworkBackend):
    """Reject connections whose *peer* address is not public.

    Resolving DNS before the request and trusting that answer leaves a rebinding window:
    the second lookup performed by the socket layer can return a different address. This
    backend checks the address the socket actually connected to, so the check cannot be
    raced.
    """

    def __init__(
        self,
        inner: httpcore.AsyncNetworkBackend | None = None,
        *,
        allow_private: bool | None = None,
    ) -> None:
        self._inner = inner or httpcore.AnyIOBackend()
        self._allow_private = (
            settings.webhook_allow_private if allow_private is None else allow_private
        )

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        stream = await self._inner.connect_tcp(
            host,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )
        peer = stream.get_extra_info("server_addr")
        address = str(peer[0]) if peer else ""
        if not self._allow_private and not _is_public_ip(address):
            await stream.aclose()
            raise DeliveryError("webhook connection resolved to a private address")
        return _PinnedStream(stream)

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        raise DeliveryError("webhook connections cannot use unix sockets")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def outbound_client(*, follow_redirects: bool = False) -> httpx.AsyncClient:
    """An HTTP client whose TCP connects are pinned to public peer addresses."""
    transport = httpx.AsyncHTTPTransport(retries=0)
    if not settings.webhook_allow_private:
        # httpx does not expose the network backend, but its pool is the documented seam.
        transport._pool._network_backend = PublicOnlyBackend()  # type: ignore[attr-defined]
    return httpx.AsyncClient(
        transport=transport,
        timeout=settings.webhook_timeout_seconds,
        follow_redirects=follow_redirects,
    )


def sign_body(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


async def _load_application(application_id: str) -> dict[str, Any] | None:
    return await db.fetchrow(
        """select a.id, a.state, a.sent_at, a.candidate_id, a.job_id,
                  c.name, c.email, c.headline, c.location_text,
                  j.title, j.external_id, j.canonical_url, j.description,
                  co.name as company_name, co.domain as company_domain,
                  o.id as org_id, o.ats_kind, o.ats_config, o.webhook_url,
                  o.webhook_secret,
                  rv.rendered_text
           from application a
           join candidate c on c.id = a.candidate_id
           join job j on j.id = a.job_id
           left join company co on co.id = j.company_id
           left join resume_version rv on rv.id = a.resume_version_id
           left join org o on o.domain is not null and co.domain is not null
                          and lower(o.domain) = lower(co.domain)
           where a.id = $1""",
        application_id,
    )


def _payload(app: dict[str, Any]) -> dict[str, Any]:
    first, _, last = (app["name"] or "Candidate").partition(" ")
    return {
        "source": "vela",
        "application_id": str(app["id"]),
        "submitted_at": app["sent_at"].isoformat() if app["sent_at"] else None,
        "candidate": {
            "first_name": first or "Candidate",
            "last_name": last,
            "email": str(app["email"]),
            "headline": app["headline"],
            "location": app["location_text"],
            "resume_text": (app["rendered_text"] or "")[:20000],
        },
        "job": {
            "title": app["title"],
            "external_id": app["external_id"],
            "url": app["canonical_url"],
            "company": app["company_name"],
        },
    }


async def _deliver_webhook(app: dict[str, Any], url: str, secret: str) -> None:
    await assert_public_url(url)
    body = json.dumps(_payload(app), default=str).encode()
    headers = {"content-type": "application/json", "user-agent": "Vela/1.0"}
    if secret:
        headers["x-vela-signature"] = sign_body(secret, body)
    async with outbound_client() as client:
        resp = await client.post(url, content=body, headers=headers)
    if resp.status_code >= 300:
        raise DeliveryError(f"webhook responded {resp.status_code}: {resp.text[:200]}")


async def _deliver_greenhouse(app: dict[str, Any], config: dict[str, Any]) -> None:
    api_key = config.get("api_key") or ""
    if not api_key:
        raise DeliveryError("greenhouse api_key is not configured")
    payload = _payload(app)
    body = {
        "first_name": payload["candidate"]["first_name"],
        "last_name": payload["candidate"]["last_name"] or " ",
        "email": payload["candidate"]["email"],
        "applications": [{"job_id": int(app["external_id"])}],
    }
    async with httpx.AsyncClient(timeout=settings.webhook_timeout_seconds) as client:
        resp = await client.post(
            "https://harvest.greenhouse.io/v1/candidates",
            auth=(api_key, ""),
            json=body,
            headers={"On-Behalf-Of": str(config.get("on_behalf_of") or "")},
        )
    if resp.status_code >= 300:
        raise DeliveryError(f"greenhouse responded {resp.status_code}: {resp.text[:200]}")


async def deliver_application(application_id: str) -> dict[str, Any]:
    app = await _load_application(application_id)
    if not app:
        return {"status": "not_found"}
    kind = (app["ats_kind"] or "none").lower()
    config = app["ats_config"] or {}
    try:
        if kind == "greenhouse":
            await _deliver_greenhouse(app, config)
        elif app["webhook_url"]:
            await _deliver_webhook(app, app["webhook_url"], app["webhook_secret"] or "")
        else:
            return {"status": "no_destination"}
    except Exception as exc:  # noqa: BLE001 - recorded and retried by the queue
        await db.execute(
            "update application set delivery_error = $2 where id = $1",
            app["id"],
            str(exc)[:500],
        )
        await db.execute(
            "insert into event (name, org_id, props) values ('application_delivery_failed', $1, $2)",
            app["org_id"],
            {"application_id": str(app["id"]), "error": str(exc)[:200]},
        )
        raise

    await db.execute(
        """update application set delivered_at = now(), delivery_error = null, state = 'sent'
           where id = $1""",
        app["id"],
    )
    await db.execute(
        "insert into event (name, org_id, props) values ('application_delivered', $1, $2)",
        app["org_id"],
        {"application_id": str(app["id"]), "kind": kind or "webhook"},
    )
    return {"status": "delivered", "kind": kind or "webhook"}


async def configure_org_ats(
    org_id: str, kind: str, config: dict[str, Any], webhook_url: str | None, webhook_secret: str | None
) -> dict[str, Any]:
    if kind not in {"none", "webhook", "greenhouse"}:
        raise DeliveryError("ats kind must be none, webhook, or greenhouse")
    if webhook_url:
        await assert_public_url(webhook_url)
    await db.execute(
        """update org set ats_kind = $2, ats_config = $3, webhook_url = $4,
             webhook_secret = $5 where id = $1""",
        org_id,
        kind,
        config,
        webhook_url,
        webhook_secret,
    )
    return {"kind": kind}
