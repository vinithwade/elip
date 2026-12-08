"""Postgres-backed job queue.

`SELECT ... FOR UPDATE SKIP LOCKED` gives at-least-once execution without Redis or a
separate broker. Handlers must therefore be idempotent; the ones in `workers/runner.py`
either upsert or check state before acting.

Dedupe keys keep recurring work from piling up when several replicas schedule it, and
retries use capped exponential backoff.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from . import db


def backoff_seconds(attempts: int) -> int:
    return min(900, 5 * (2 ** max(0, attempts)))


async def enqueue(
    kind: str,
    payload: dict[str, Any] | None = None,
    *,
    dedupe_key: str | None = None,
    run_at: datetime | None = None,
    max_attempts: int = 5,
) -> int | None:
    run_at = run_at or datetime.now(UTC)
    if dedupe_key:
        row = await db.fetchrow(
            """insert into job_queue (kind, payload, dedupe_key, run_at, max_attempts)
               values ($1, $2, $3, $4, $5)
               on conflict (dedupe_key) where dedupe_key is not null and completed_at is null
               do nothing
               returning id""",
            kind,
            payload or {},
            dedupe_key,
            run_at,
            max_attempts,
        )
        if row:
            return int(row["id"])
        existing = await db.fetchval(
            "select id from job_queue where dedupe_key = $1 and completed_at is null", dedupe_key
        )
        return int(existing) if existing else None
    row = await db.fetchrow(
        """insert into job_queue (kind, payload, run_at, max_attempts)
           values ($1, $2, $3, $4) returning id""",
        kind,
        payload or {},
        run_at,
        max_attempts,
    )
    return int(row["id"]) if row else None


async def claim(worker_id: str, limit: int = 1, kinds: list[str] | None = None) -> list[dict]:
    kind_clause = "and kind = any($3::text[])" if kinds else ""
    args: list[Any] = [limit, worker_id]
    if kinds:
        args.append(kinds)
    rows = await db.fetch(
        f"""
        with picked as (
          select id from job_queue
          where completed_at is null
            and run_at <= now()
            and attempts < max_attempts
            and (locked_at is null or locked_at < now() - interval '10 minutes')
            {kind_clause}
          order by run_at, id
          for update skip locked
          limit $1
        )
        update job_queue q
        set locked_at = now(), locked_by = $2, attempts = q.attempts + 1
        from picked p
        where q.id = p.id
        returning q.id, q.kind, q.payload, q.attempts, q.max_attempts
        """,
        *args,
    )
    return [dict(r) for r in rows]


async def complete(job_id: int) -> None:
    await db.execute(
        """update job_queue set completed_at = now(), locked_at = null, locked_by = null,
             last_error = null where id = $1""",
        job_id,
    )


async def fail(job_id: int, error: str, attempts: int, max_attempts: int) -> None:
    if attempts >= max_attempts:
        await db.execute(
            """update job_queue set completed_at = now(), locked_at = null, locked_by = null,
                 last_error = $2 where id = $1""",
            job_id,
            error[:1000],
        )
        return
    delay = backoff_seconds(attempts)
    await db.execute(
        """update job_queue set locked_at = null, locked_by = null, last_error = $2,
             run_at = now() + ($3 || ' seconds')::interval where id = $1""",
        job_id,
        error[:1000],
        str(delay),
    )


async def stats() -> dict[str, Any]:
    row = await db.fetchrow(
        """select
             count(*) filter (where completed_at is null) as pending,
             count(*) filter (where completed_at is null and run_at <= now()) as ready,
             count(*) filter (where completed_at is null and attempts >= max_attempts) as exhausted,
             count(*) filter (where completed_at is not null and last_error is not null
                              and completed_at > now() - interval '24 hours') as failed_24h,
             coalesce(max(extract(epoch from (now() - run_at)))
                      filter (where completed_at is null and run_at <= now()), 0) as oldest_ready_seconds
           from job_queue"""
    )
    return {k: (float(v) if isinstance(v, (int, float)) else v) for k, v in dict(row).items()}


async def recent(limit: int = 50) -> list[dict]:
    rows = await db.fetch(
        """select id, kind, payload, attempts, max_attempts, run_at, completed_at,
                  last_error, created_at
           from job_queue order by id desc limit $1""",
        limit,
    )
    return [
        {
            **{k: r[k] for k in r.keys() if k not in {"payload"}},
            "payload": json.loads(json.dumps(r["payload"], default=str)),
            "run_at": r["run_at"].isoformat(),
            "completed_at": r["completed_at"].isoformat() if r["completed_at"] else None,
            "created_at": r["created_at"].isoformat(),
        }
        for r in rows
    ]


async def purge(older_than_days: int = 30) -> int:
    result = await db.execute(
        "delete from job_queue where completed_at < now() - ($1 || ' days')::interval",
        str(older_than_days),
    )
    return int(result.split()[-1]) if result else 0


def next_run(delay_seconds: float) -> datetime:
    return datetime.now(UTC) + timedelta(seconds=delay_seconds)
