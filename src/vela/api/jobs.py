"""Public job reads. No candidate context, no auth, no PII."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query

from .. import db
from ..errors import ApiError
from ..ids import parse_uuid

router = APIRouter(prefix="/v1/jobs", tags=["jobs"])


def _row(row: Any) -> dict:
    return {
        "id": str(row["id"]),
        "title": row["title"],
        "company": {"name": row["company_name"], "domain": row["company_domain"]},
        "location": row["location_text"],
        "remote": row["remote"],
        "employment_type": row["employment_type"],
        "seniority": row["seniority"],
        "comp": {"min": row["comp_min"], "max": row["comp_max"], "currency": row["currency"]},
        "skills": row["skills"],
        "posted_at": row["posted_at"].isoformat() if row["posted_at"] else None,
        "url": row["canonical_url"],
    }


@router.get("")
async def list_jobs(
    q: str | None = Query(default=None, max_length=200),
    country: str | None = Query(default=None, max_length=2),
    remote: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=50),
) -> dict:
    clauses = ["j.status = 'active'", "j.last_seen_at > now() - interval '14 days'"]
    params: list[Any] = []
    if q:
        params.append(q)
        clauses.append(
            f"(j.search @@ websearch_to_tsquery('english', ${len(params)}) "
            f"or j.title ilike '%' || ${len(params)} || '%')"
        )
    if country:
        params.append(country.upper())
        clauses.append(f"j.country_code = ${len(params)}")
    if remote in {"remote", "hybrid", "onsite"}:
        params.append(remote)
        clauses.append(f"j.remote = ${len(params)}")
    params.append(limit)
    rows = await db.fetch(
        f"""select j.id, j.title, j.location_text, j.remote, j.employment_type, j.seniority,
                   j.comp_min, j.comp_max, j.currency, j.skills, j.posted_at, j.canonical_url,
                   coalesce(c.name, 'Unknown') as company_name,
                   coalesce(c.domain, '') as company_domain
            from job j left join company c on c.id = j.company_id
            where {' and '.join(clauses)}
            order by j.posted_at desc nulls last, j.last_seen_at desc
            limit ${len(params)}""",
        *params,
    )
    return {"items": [_row(r) for r in rows]}


@router.get("/{job_id}")
async def get_job(job_id: str) -> dict:
    row = await db.fetchrow(
        """select j.id, j.title, j.description, j.location_text, j.remote, j.employment_type,
                  j.seniority, j.comp_min, j.comp_max, j.currency, j.skills, j.posted_at,
                  j.canonical_url, j.managed,
                  coalesce(c.name, 'Unknown') as company_name,
                  coalesce(c.domain, '') as company_domain
           from job j left join company c on c.id = j.company_id
           where j.id = $1 and j.status = 'active'""",
        parse_uuid(job_id, "job_id"),
    )
    if not row:
        raise ApiError(404, "job-not-found", "Job not found or expired")
    data = _row(row)
    data["description"] = row["description"]
    data["managed"] = row["managed"]
    return data
