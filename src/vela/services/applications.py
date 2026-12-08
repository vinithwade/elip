"""Application creation and delivery hand-off."""

from __future__ import annotations

import uuid
from typing import Any

from .. import db
from ..errors import ApiError
from ..notifications import enqueue_email
from ..queue import enqueue


async def create_application(
    candidate_id: str, job_id: str, resume_version_id: str | None = None
) -> dict[str, Any]:
    try:
        job_uuid = uuid.UUID(str(job_id))
    except ValueError as exc:
        raise ApiError(422, "invalid-job_id", "job_id is not a valid id") from exc
    job = await db.fetchrow(
        "select id, title, managed, canonical_url from job where id = $1 and status = 'active'",
        job_uuid,
    )
    if not job:
        raise ApiError(404, "job-not-found", "Job not found or expired")

    if resume_version_id:
        try:
            version_uuid = uuid.UUID(str(resume_version_id))
        except ValueError as exc:
            raise ApiError(422, "invalid-resume_version_id", "Not a valid resume version") from exc
        version = await db.fetchrow(
            """select rv.id, rv.approved_at from resume_version rv
               join resume r on r.id = rv.resume_id
               where rv.id = $1 and r.candidate_id = $2""",
            version_uuid,
            candidate_id,
        )
    else:
        version = await db.fetchrow(
            """select rv.id, rv.approved_at from resume_version rv
               join resume r on r.id = rv.resume_id
               where r.candidate_id = $1 and rv.approved_at is not null
               order by rv.approved_at desc limit 1""",
            candidate_id,
        )
    if not version or not version["approved_at"]:
        raise ApiError(422, "resume-not-approved", "Approve a tailored resume before applying")

    state = "sent" if job["managed"] else "closed"
    row = await db.fetchrow(
        """insert into application
             (candidate_id, job_id, resume_version_id, mode, state, approved_at, sent_at)
           values ($1, $2, $3, $4, $5::app_state, now(),
                   case when $5::app_state = 'sent' then now() else null end)
           on conflict (candidate_id, job_id) do nothing
           returning id, state""",
        candidate_id,
        job_uuid,
        version["id"],
        "elip" if job["managed"] else "self",
        state,
    )
    if not row:
        existing = await db.fetchrow(
            "select id, state from application where candidate_id = $1 and job_id = $2",
            candidate_id,
            job_uuid,
        )
        return {"application_id": str(existing["id"]), "state": existing["state"], "duplicate": True}

    candidate = await db.fetchrow("select email from candidate where id = $1", candidate_id)
    if candidate:
        await enqueue_email(
            "application_sent",
            {
                "candidate_email": str(candidate["email"]),
                "title": job["title"],
                "company": "",
            },
        )
    if job["managed"]:
        await enqueue(
            "application.deliver",
            {"application_id": str(row["id"])},
            dedupe_key=f"application:{row['id']}",
        )
    await db.execute(
        "insert into audit_log (actor_type, actor_id, action, object_type, object_id, after) "
        "values ('candidate', $1, 'application_created', 'application', $2, $3)",
        candidate_id,
        row["id"],
        {"job_id": str(job_uuid), "mode": "elip" if job["managed"] else "self"},
    )
    return {
        "application_id": str(row["id"]),
        "state": row["state"],
        "apply_url": job["canonical_url"] if not job["managed"] else None,
        "duplicate": False,
    }


async def list_applications(candidate_id: str) -> list[dict[str, Any]]:
    rows = await db.fetch(
        """select a.id, a.state, a.mode, a.created_at, a.sent_at, a.delivered_at,
                  a.delivery_error, j.id as job_id, j.title, j.canonical_url,
                  coalesce(c.name, 'Company') as company
           from application a join job j on j.id = a.job_id
           left join company c on c.id = j.company_id
           where a.candidate_id = $1 order by a.created_at desc""",
        candidate_id,
    )
    return [
        {
            "id": str(r["id"]),
            "state": r["state"],
            "mode": r["mode"],
            "job_id": str(r["job_id"]),
            "title": r["title"],
            "company": r["company"],
            "url": r["canonical_url"],
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
            "sent_at": r["sent_at"].isoformat() if r["sent_at"] else None,
            "delivered_at": r["delivered_at"].isoformat() if r["delivered_at"] else None,
            "delivery_error": r["delivery_error"],
        }
        for r in rows
    ]
