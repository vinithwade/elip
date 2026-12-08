"""Ingestion runner: fetch → normalize → dedupe → embed → expire."""

from __future__ import annotations

import json
from typing import Any

from .. import db
from ..embeddings import embed, job_text
from .base import ADAPTERS, RawJob, content_hash


async def upsert_company(name: str, domain: str) -> str | None:
    if not name:
        return None
    row = await db.fetchrow(
        """insert into company (name, domain) values ($1, nullif($2, ''))
           on conflict (domain) do update set name = excluded.name
           returning id""",
        name,
        domain or "",
    )
    return str(row["id"]) if row else None


async def upsert_job(source_id: str, job: RawJob) -> str:
    company_id = await upsert_company(job.company_name, job.company_domain)
    digest = content_hash(job)
    embedding = None
    existing = await db.fetchrow(
        "select id, content_hash from job where source_id = $1 and external_id = $2",
        source_id,
        job.external_id,
    )
    if existing and existing["content_hash"] == digest:
        await db.execute("update job set last_seen_at = now() where id = $1", existing["id"])
        return "unchanged"
    if not existing or existing["content_hash"] != digest:
        embedding = db.vector(await embed(job_text(job.title, job.description, job.skills)))

    await db.execute(
        """insert into job
             (source_id, company_id, external_id, canonical_url, title, description,
              location_text, city, country_code, remote, employment_type, seniority, industry,
              comp_min, comp_max, currency, skills, posted_at, last_seen_at, status,
              content_hash, embedding)
           values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,
                   case when $18 = '' then null else $18::timestamptz end,
                   now(), 'active', $19, $20)
           on conflict (source_id, external_id) do update set
             company_id = excluded.company_id, canonical_url = excluded.canonical_url,
             title = excluded.title, description = excluded.description,
             location_text = excluded.location_text, city = excluded.city,
             country_code = excluded.country_code, remote = excluded.remote,
             employment_type = excluded.employment_type, seniority = excluded.seniority,
             industry = excluded.industry, comp_min = excluded.comp_min,
             comp_max = excluded.comp_max, currency = excluded.currency,
             skills = excluded.skills, posted_at = excluded.posted_at,
             last_seen_at = now(), status = 'active',
             content_hash = excluded.content_hash, embedding = excluded.embedding""",
        source_id,
        company_id,
        job.external_id,
        job.canonical_url,
        job.title,
        job.description,
        job.location_text,
        job.city,
        job.country_code,
        job.remote,
        job.employment_type,
        job.seniority,
        job.industry,
        job.comp_min,
        job.comp_max,
        job.currency,
        job.skills,
        job.posted_at or "",
        digest,
        embedding,
    )
    return "inserted" if not existing else "updated"


async def ingest_source(source_id: str) -> dict[str, Any]:
    source = await db.fetchrow(
        "select id, kind, name, config, ttl_hours from job_source where id = $1", source_id
    )
    if not source:
        return {"status": "not_found"}
    config = source["config"] or {}
    adapter_name = config.get("adapter") or source["kind"]
    adapter = ADAPTERS.get(adapter_name)
    if not adapter:
        return {"status": "no_adapter", "adapter": adapter_name}

    run = await db.fetchrow(
        "insert into source_run (source_id) values ($1) returning id", source_id
    )
    counters = {"fetched": 0, "inserted": 0, "updated": 0, "unchanged": 0, "expired": 0}
    errors: list[str] = []
    try:
        jobs = await adapter.fetch(config)
        counters["fetched"] = len(jobs)
        for job in jobs:
            try:
                result = await upsert_job(str(source["id"]), job)
                if result in counters:
                    counters[result] += 1
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{job.external_id}: {exc}"[:300])
        expired = await db.execute(
            """update job set status = 'expired'
               where source_id = $1 and status = 'active'
                 and last_seen_at < now() - ($2 || ' hours')::interval""",
            source_id,
            str(source["ttl_hours"]),
        )
        counters["expired"] = int(expired.split()[-1]) if expired else 0
    except Exception as exc:  # noqa: BLE001
        errors.append(str(exc)[:500])

    await db.execute(
        """update source_run set finished_at = now(), fetched = $2, inserted = $3,
             updated = $4, expired = $5, errors = $6 where id = $1""",
        run["id"],
        counters["fetched"],
        counters["inserted"],
        counters["updated"],
        counters["expired"],
        json.dumps(errors),
    )
    return {"status": "ok" if not errors else "partial", **counters, "errors": errors[:5]}
