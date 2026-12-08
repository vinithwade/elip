"""Generic queue worker.

    python -m vela.workers.runner            # run forever
    python -m vela.workers.runner --once     # drain what is ready and exit
    python -m vela.workers.runner --kinds digest.run,email.outbox

Handlers are registered by kind and must be idempotent: the queue is at-least-once. A
failed job is retried with capped exponential backoff until `max_attempts` is reached,
then left in the table with `last_error` so the admin UI can show it.

The worker also runs a scheduler once per loop. Scheduling inserts `dedupe_key` rows so
several replicas can run the same tick without duplicating work.
"""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import sys
import traceback
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from .. import db, privacy, queue, rate_limit
from ..ats import deliver_application
from ..config import settings
from ..ingest.runner import ingest_source
from ..matching.digest import run_for_candidate
from ..notifications import send_payload
from ..storage import get_storage
from .digest import run_hour

Handler = Callable[[dict[str, Any]], Awaitable[Any]]


async def _handle_digest_run(payload: dict[str, Any]) -> dict[str, Any]:
    return await run_for_candidate(str(payload["candidate_id"]))


async def _handle_digest_hour(payload: dict[str, Any]) -> dict[str, Any]:
    results = await run_hour()
    return {"candidates": len(results), "delivered": sum(r.get("delivered", 0) for r in results)}


async def _handle_email(payload: dict[str, Any]) -> dict[str, Any]:
    await send_payload(str(payload["topic"]), payload.get("payload") or {})
    return {"sent": True}


async def _handle_outbox(_: dict[str, Any]) -> dict[str, Any]:
    rows = await db.fetch(
        """select id, topic, payload, attempts from outbox
           where processed_at is null and attempts < 5
           order by created_at limit 50"""
    )
    sent = 0
    for row in rows:
        try:
            await send_payload(row["topic"], row["payload"])
            await db.execute("update outbox set processed_at = now() where id = $1", row["id"])
            sent += 1
        except Exception as exc:  # noqa: BLE001 - one bad message must not block the rest
            await db.execute(
                "update outbox set attempts = attempts + 1, last_error = $2 where id = $1",
                row["id"],
                str(exc)[:500],
            )
    return {"processed": sent, "seen": len(rows)}


async def _handle_application(payload: dict[str, Any]) -> dict[str, Any]:
    return await deliver_application(str(payload["application_id"]))


async def _handle_deletion(payload: dict[str, Any]) -> dict[str, Any]:
    return await privacy.purge_candidate(str(payload["candidate_id"]))


async def _handle_sweep(_: dict[str, Any]) -> dict[str, Any]:
    purged = await privacy.purge_due(limit=100)
    rate = await rate_limit.purge_old()
    jobs = await queue.purge(older_than_days=30)
    otp = await db.execute("delete from login_otp where expires_at < now() - interval '1 day'")
    codes = await db.execute("delete from oauth_code where expires_at < now() - interval '1 day'")
    refresh = await db.execute(
        "delete from oauth_refresh where expires_at < now() - interval '7 days'"
    )
    outbox = await db.execute(
        "delete from outbox where processed_at < now() - interval '30 days'"
    )
    return {
        "purged_candidates": len(purged),
        "rate_rows": rate,
        "old_jobs": jobs,
        "expired_otp": int(otp.split()[-1]) if otp else 0,
        "expired_oauth_codes": int(codes.split()[-1]) if codes else 0,
        "expired_refresh_tokens": int(refresh.split()[-1]) if refresh else 0,
        "old_outbox": int(outbox.split()[-1]) if outbox else 0,
    }


async def _handle_ingest(payload: dict[str, Any]) -> dict[str, Any]:
    return await ingest_source(str(payload["source_id"]))


async def _handle_storage_check(_: dict[str, Any]) -> dict[str, Any]:
    return {"storage": await get_storage().health()}


HANDLERS: dict[str, Handler] = {
    "digest.run": _handle_digest_run,
    "digest.hour": _handle_digest_hour,
    "email.send": _handle_email,
    "email.outbox": _handle_outbox,
    "application.deliver": _handle_application,
    "deletion.purge": _handle_deletion,
    "maintenance.sweep": _handle_sweep,
    "ingest.run": _handle_ingest,
    "storage.check": _handle_storage_check,
}


def worker_id() -> str:
    return settings.worker_id or f"{socket.gethostname()}:{os.getpid()}"


async def schedule_tick() -> dict[str, int]:
    """Insert recurring work. Dedupe keys make this safe across replicas."""
    now = datetime.now(UTC)
    enqueued = 0
    tickets: list[tuple[str, dict[str, Any], str, datetime]] = []

    # Hourly digest pass. Anchor to the hour so all replicas agree on the key.
    hour_key = now.strftime("%Y%m%d%H")
    tickets.append(("digest.hour", {}, f"digest.hour:{hour_key}", now))

    # Outbox sweep every minute.
    minute_key = now.strftime("%Y%m%d%H%M")
    tickets.append(("email.outbox", {}, f"email.outbox:{minute_key}", now))

    # Daily maintenance.
    day_key = now.strftime("%Y%m%d")
    tickets.append(
        ("maintenance.sweep", {}, f"maintenance.sweep:{day_key}", now + timedelta(hours=2))
    )
    tickets.append(("storage.check", {}, f"storage.check:{day_key}", now + timedelta(hours=3)))

    # Sources opt into automatic ingestion with interval_hours > 0. Bucket the key by the
    # interval so replicas agree and a 24h source is not fetched every scheduler tick.
    sources = await db.fetch(
        "select id, interval_hours from job_source where active and interval_hours > 0"
    )
    for source in sources:
        interval = int(source["interval_hours"])
        slot = int(now.timestamp() // (interval * 3600))
        tickets.append(
            (
                "ingest.run",
                {"source_id": str(source["id"])},
                f"ingest:{source['id']}:{slot}",
                now,
            )
        )

    for kind, payload, dedupe, run_at in tickets:
        job = await queue.enqueue(kind, payload, dedupe_key=dedupe, run_at=run_at)
        if job:
            enqueued += 1
    return {"enqueued": enqueued}


async def run_once(limit: int = 20, kinds: list[str] | None = None) -> dict[str, int]:
    me = worker_id()
    summary = {"claimed": 0, "completed": 0, "failed": 0, "skipped": 0}
    while True:
        jobs = await queue.claim(me, limit=1, kinds=kinds)
        if not jobs:
            break
        for job in jobs:
            summary["claimed"] += 1
            handler = HANDLERS.get(job["kind"])
            if handler is None:
                await queue.fail(
                    job["id"],
                    f"no handler for kind {job['kind']!r}",
                    job["attempts"],
                    job["max_attempts"],
                )
                summary["skipped"] += 1
                continue
            try:
                await handler(job["payload"] or {})
                await queue.complete(job["id"])
                summary["completed"] += 1
            except Exception as exc:  # noqa: BLE001 - the queue records the failure
                await queue.fail(job["id"], str(exc), job["attempts"], job["max_attempts"])
                print(f"[worker] {job['kind']} #{job['id']} failed: {exc}")
                traceback.print_exc()
                summary["failed"] += 1
        if summary["claimed"] >= limit:
            break
    return summary


async def _loop(kinds: list[str] | None) -> None:
    me = worker_id()
    stop = asyncio.Event()

    def _stop(*_: Any) -> None:
        stop.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _stop)
        except NotImplementedError:  # pragma: no cover - Windows
            pass

    print(f"[worker] {me} polling every {settings.worker_poll_seconds}s")
    last_schedule = 0.0
    while not stop.is_set():
        now = loop.time()
        if now - last_schedule > 30:
            try:
                await schedule_tick()
            except Exception as exc:  # noqa: BLE001
                print(f"[worker] schedule failed: {exc}")
            last_schedule = now
        try:
            result = await run_once(limit=settings.worker_concurrency * 4, kinds=kinds)
            if result["completed"] or result["failed"]:
                print(f"[worker] {result}")
            if not result["claimed"]:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=settings.worker_poll_seconds)
                except TimeoutError:
                    pass
        except Exception as exc:  # noqa: BLE001 - keep the worker alive
            print(f"[worker] loop error: {exc}")
            await asyncio.sleep(settings.worker_poll_seconds)


async def main(argv: list[str]) -> int:
    kinds = None
    if "--kinds" in argv:
        kinds = [k.strip() for k in argv[argv.index("--kinds") + 1].split(",") if k.strip()]
    await db.init_pool()
    try:
        if "--once" in argv:
            await schedule_tick()
            result = await run_once(limit=200, kinds=kinds)
            print(f"[worker] once: {result}")
            return 0
        await _loop(kinds)
        return 0
    finally:
        await db.close_pool()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
