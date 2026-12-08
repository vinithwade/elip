"""Workers: digest generation and the transactional outbox."""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime

from .. import db
from ..email import send_email
from ..matching.digest import run_for_candidate
from ..matching.digest_email import render_digest


async def run_hour() -> list[dict]:
    """One pass: every candidate whose local digest hour equals the current local hour."""
    rows = await db.fetch(
        """select id from candidate
           where searching = true and digest_enabled = true and deleted_at is null
             and extract(hour from (now() at time zone coalesce(timezone, 'Asia/Kolkata')))
                 = digest_hour"""
    )
    results = []
    for row in rows:
        try:
            results.append(await run_for_candidate(str(row["id"])))
        except Exception as exc:  # noqa: BLE001 - one bad candidate must not stop the batch
            results.append({"candidate_id": str(row["id"]), "status": "error", "error": str(exc)})
    return results


async def process_outbox(limit: int = 50) -> int:
    """Send queued side effects, at-least-once with an attempt counter."""
    rows = await db.fetch(
        """select id, topic, payload, attempts from outbox
           where processed_at is null and attempts < 5
           order by created_at
           limit $1""",
        limit,
    )
    sent = 0
    for row in rows:
        try:
            if row["topic"] == "digest":
                subject, body = render_digest(row["payload"])
                await send_email(row["payload"]["email"], subject, body)
            await db.execute(
                "update outbox set processed_at = now() where id = $1", row["id"]
            )
            sent += 1
        except Exception as exc:  # noqa: BLE001
            await db.execute(
                "update outbox set attempts = attempts + 1, last_error = $2 where id = $1",
                row["id"],
                str(exc)[:500],
            )
    return sent


async def main(argv: list[str]) -> None:
    await db.init_pool()
    try:
        if "--once" in argv:
            results = await run_hour()
            await process_outbox()
            print(f"digest pass: {len(results)} candidates")
            for result in results:
                print(" ", result)
            return
        print("digest worker running; ctrl-c to stop")
        while True:
            started = datetime.now(UTC)
            results = await run_hour()
            await process_outbox()
            print(
                f"{started.isoformat()} digest pass: {len(results)} candidates, "
                f"delivered={sum(r.get('delivered', 0) for r in results)}"
            )
            await asyncio.sleep(900)
    finally:
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
