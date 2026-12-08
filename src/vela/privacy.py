"""Data export and irreversible deletion.

Deletion is a two-step process: the candidate asks, the profile is hidden immediately, and
a worker anonymises it after a short grace period. Financial records (invoices) and the
audit trail survive because tax and fraud obligations outlive a job search, but the person's
identity is removed from them.

The export is a plain JSON document containing everything the product holds about the
candidate. It is generated on demand; there is no hidden "download my data" email loop.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

from . import db
from .config import settings
from .notifications import enqueue_email
from .queue import enqueue
from .storage import get_storage


def _jsonable(value: Any) -> Any:
    if isinstance(value, (uuid.UUID,)):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    return value


def anonymized_email(candidate_id: str | uuid.UUID) -> str:
    return f"deleted+{str(candidate_id)[:12]}@invalid.vela"


async def export_candidate(candidate_id: str) -> dict[str, Any]:
    cid = uuid.UUID(str(candidate_id))
    candidate = await db.fetchrow("select * from candidate where id = $1", cid)
    if not candidate:
        raise ValueError("candidate not found")

    async def rows(sql: str) -> list[dict]:
        return [_jsonable(dict(r)) for r in await db.fetch(sql, cid)]

    return {
        "exported_at": datetime.now(UTC).isoformat(),
        "format": "vela.candidate.v1",
        "candidate": _jsonable(dict(candidate)),
        "profile_versions": await rows(
            "select version, facts, summary, source, created_at from profile_version "
            "where candidate_id = $1 order by version"
        ),
        "preferences": await rows(
            "select kind, value, source, confidence, is_hard, confirmed_at, revoked_at, created_at "
            "from preference where candidate_id = $1 order by created_at"
        ),
        "resumes": await rows(
            "select id, filename, mime, sha256, created_at from resume "
            "where candidate_id = $1 order by created_at"
        ),
        "matches": await rows(
            "select direction, job_id, requisition_id, score, reason, feedback, delivered_at "
            "from match_result where candidate_id = $1 order by created_at"
        ),
        "introductions": await rows(
            "select id, requisition_id, state, requested_at, responded_at, released_at, hired_at "
            "from introduction where candidate_id = $1 order by created_at"
        ),
        "applications": await rows(
            "select id, job_id, mode, state, approved_at, sent_at, created_at "
            "from application where candidate_id = $1 order by created_at"
        ),
        "consent_events": await rows(
            "select subject_type, subject_id, action, scope, created_at "
            "from consent_event where candidate_id = $1 order by created_at"
        ),
        "oauth_grants": await rows(
            "select client_id, scopes, granted_at, revoked_at from oauth_consent "
            "where candidate_id = $1"
        ),
    }


async def request_deletion(candidate_id: str, *, ip: str | None = None) -> dict[str, Any]:
    cid = uuid.UUID(str(candidate_id))
    row = await db.fetchrow(
        """update candidate
           set deleted_at = now(), delete_after = (now() + ($2 || ' days')::interval)::date,
               searching = false, digest_enabled = false
           where id = $1 and anonymized_at is null
           returning id, email, name, delete_after""",
        cid,
        str(settings.deletion_grace_days),
    )
    if not row:
        raise ValueError("candidate not found or already deleted")
    await enqueue_email(
        "deletion_scheduled",
        {
            "email": str(row["email"]),
            "name": row["name"],
            "delete_after": row["delete_after"].isoformat(),
        },
    )
    run_at = datetime.now(UTC) + timedelta(days=settings.deletion_grace_days)
    await enqueue(
        "deletion.purge",
        {"candidate_id": str(cid)},
        dedupe_key=f"deletion:{cid}",
        run_at=run_at,
    )
    await db.execute(
        "insert into event (name, candidate_id, props) values ('deletion_requested', $1, $2)",
        cid,
        {"ip": ip or ""},
    )
    return {
        "status": "scheduled",
        "delete_after": row["delete_after"].isoformat(),
        "grace_days": settings.deletion_grace_days,
    }


async def cancel_deletion(candidate_id: str) -> bool:
    result = await db.execute(
        """update candidate set deleted_at = null, delete_after = null, searching = true,
             digest_enabled = true
           where id = $1 and anonymized_at is null and delete_after is not null""",
        uuid.UUID(str(candidate_id)),
    )
    if result.endswith("0"):
        return False
    await db.execute(
        "update job_queue set completed_at = now(), last_error = 'cancelled by candidate' "
        "where kind = 'deletion.purge' and completed_at is null "
        "and payload->>'candidate_id' = $1",
        str(candidate_id),
    )
    return True


async def purge_candidate(candidate_id: str) -> dict[str, Any]:
    """Irreversibly anonymise one candidate. Idempotent."""
    cid = uuid.UUID(str(candidate_id))
    files: list[str] = []
    async with db.transaction() as conn:
        candidate = await conn.fetchrow(
            "select id, email, anonymized_at, delete_after from candidate where id = $1 for update",
            cid,
        )
        if not candidate:
            return {"status": "not_found"}
        if candidate["anonymized_at"]:
            return {"status": "already_anonymized"}

        files = [
            r["s3_key"]
            for r in await conn.fetch(
                "select s3_key from resume where candidate_id = $1 and s3_key <> 'inline/demo'",
                cid,
            )
        ]

        # Break the FK from applications before resume history goes away; the application
        # row itself is retained without the attached document.
        await conn.execute(
            "update application set resume_version_id = null where candidate_id = $1", cid
        )
        await conn.execute("delete from resume where candidate_id = $1", cid)
        await conn.execute("delete from preference where candidate_id = $1", cid)
        await conn.execute("delete from profile_version where candidate_id = $1", cid)
        await conn.execute("delete from candidate_hidden_company where candidate_id = $1", cid)
        await conn.execute("delete from match_result where candidate_id = $1", cid)
        await conn.execute("delete from conversation where candidate_id = $1", cid)
        await conn.execute("delete from oauth_code where candidate_id = $1", cid)
        await conn.execute("delete from oauth_refresh where candidate_id = $1", cid)
        await conn.execute("delete from oauth_consent where candidate_id = $1", cid)
        await conn.execute("delete from login_otp where email = $1", candidate["email"])
        await conn.execute(
            """update candidate set email = $2::citext, name = null, headline = null,
                 location_text = null, country_code = null, claim_token = null,
                 searching = false, digest_enabled = false, anonymized_at = now(),
                 deleted_at = coalesce(deleted_at, now()), delete_after = null
               where id = $1""",
            cid,
            anonymized_email(cid),
        )
        await conn.execute(
            "insert into audit_log (actor_type, action, object_type, object_id, after) "
            "values ('system', 'candidate_anonymized', 'candidate', $1, $2)",
            cid,
            json.dumps({"files_deleted": len(files)}),
        )

    storage = get_storage()
    for key in files:
        try:
            await storage.delete(key)
        except Exception:  # noqa: BLE001 - best effort; S3 lifecycle is the backstop
            pass
    return {"status": "anonymized", "files_deleted": len(files)}


async def purge_due(limit: int = 100) -> list[dict[str, Any]]:
    rows = await db.fetch(
        """select id from candidate
           where delete_after is not null and delete_after <= current_date
             and anonymized_at is null
           order by delete_after limit $1""",
        limit,
    )
    results = []
    for row in rows:
        results.append(await purge_candidate(str(row["id"])))
    return results
