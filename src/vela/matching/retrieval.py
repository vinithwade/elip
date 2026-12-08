"""Retrieval: hybrid BM25 + vector with reciprocal rank fusion.

One shared query per candidate. The job index is global; only the query and the filters are
personal. This is the core of the cost model — we never "read every job for every person".
"""

from __future__ import annotations

import uuid
from typing import Any

from .. import db
from ..config import settings
from ..db import vector
from .filters import build_job_filters

JOB_SELECT = """
select j.id, j.title, j.description, j.location_text, j.city, j.country_code, j.remote,
       j.employment_type, j.seniority, j.industry, j.comp_min, j.comp_max, j.currency,
       j.skills, j.posted_at, j.first_seen_at, j.last_seen_at, j.managed,
       coalesce(co.name, 'Unknown') as company_name,
       coalesce(co.domain, '') as company_domain,
       co.id as company_id
from job j
left join company co on co.id = j.company_id
where j.id = any($1::uuid[])
"""


async def retrieve_jobs(
    *,
    candidate_id: str,
    query_text: str,
    query_embedding: list[float],
    preferences: list[dict[str, Any]],
    limit: int | None = None,
) -> list[dict[str, Any]]:
    limit = limit or settings.retrieval_limit
    # $1 query, $2 vector, filters start at $3
    filters = build_job_filters(
        candidate_id=candidate_id,
        preferences=preferences,
        start_index=3,
        freshness_days=settings.job_freshness_days,
    )
    sql = f"""
with kw as (
  select j.id,
         row_number() over (
           order by ts_rank_cd(j.search, websearch_to_tsquery('english', $1)) desc
         ) as r
  from job j
  where {filters.sql}
    and j.search @@ websearch_to_tsquery('english', $1)
  order by ts_rank_cd(j.search, websearch_to_tsquery('english', $1)) desc
  limit 100
),
vec as (
  select j.id,
         row_number() over (order by j.embedding <=> $2::vector) as r
  from job j
  where {filters.sql}
    and j.embedding is not null
  order by j.embedding <=> $2::vector
  limit 100
),
fused as (
  select coalesce(kw.id, vec.id) as id,
         coalesce(1.0 / (60 + kw.r), 0) + coalesce(1.0 / (60 + vec.r), 0) as rrf
  from kw full outer join vec using (id)
)
select f.id, f.rrf,
       j.title, j.description, j.location_text, j.city, j.country_code, j.remote,
       j.employment_type, j.seniority, j.industry, j.comp_min, j.comp_max, j.currency,
       j.skills, j.posted_at, j.managed,
       coalesce(co.name, 'Unknown') as company_name,
       coalesce(co.domain, '') as company_domain,
       co.id as company_id
from fused f
join job j on j.id = f.id
left join company co on co.id = j.company_id
order by f.rrf desc
limit ${len(filters.params) + 3}
"""
    rows = await db.fetch(sql, query_text, vector(query_embedding), *filters.params, limit)
    return [dict(r) for r in rows]


async def retrieve_jobs_by_ids(ids: list[str]) -> list[dict[str, Any]]:
    if not ids:
        return []
    rows = await db.fetch(JOB_SELECT, [uuid.UUID(i) for i in ids])
    return [dict(r) for r in rows]


async def retrieve_candidates_for_role(
    *,
    org_id: str,
    requisition_id: str,
    role_embedding: list[float],
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Candidate pool for a company shortlist.

    v1 rule: only signed-up, actively searching candidates. Sourced profiles are never
    shown to companies before consent (see docs/03 §7).
    """
    sql = """
select c.id, c.name, c.headline, c.location_text, c.country_code,
       pv.version, pv.summary, pv.facts, pv.embedding <=> $1::vector as distance
from candidate c
join lateral (
  select * from profile_version pv
  where pv.candidate_id = c.id
  order by pv.version desc
  limit 1
) pv on true
where c.searching = true
  and c.origin = 'signed_up'
  and c.deleted_at is null
  and pv.embedding is not null
  and pv.confirmed_at is not null
  and not exists (
    select 1 from introduction i
    where i.requisition_id = $2 and i.candidate_id = c.id
  )
order by pv.embedding <=> $1::vector
limit $3
"""
    rows = await db.fetch(sql, vector(role_embedding), requisition_id, limit)
    return [dict(r) for r in rows]
