"""Nightly candidate digest orchestration."""

from __future__ import annotations

from typing import Any

from .. import db
from ..config import settings
from ..embeddings import embed, profile_text
from .explain import explain_match
from .reasons import reason_is_deliverable
from .rerank import profile_text as rerank_profile_text
from .rerank import rerank_jobs
from .retrieval import retrieve_jobs


def search_query(facts: dict[str, Any], summary: str | None) -> str:
    """BM25 query: OR terms, titles quoted. Not the whole resume."""
    terms: list[str] = []
    titles = facts.get("titles") or []
    if titles:
        terms.append(f'"{titles[0]}"')
    terms.extend(str(s).replace('"', "") for s in (facts.get("skills") or [])[:6])
    return " or ".join(t for t in terms if t) or (summary or "")[:200]


async def run_for_candidate(candidate_id: str) -> dict[str, Any]:
    cand = await db.fetchrow(
        """select id, email, name, searching, digest_enabled, timezone
           from candidate where id = $1 and deleted_at is null""",
        candidate_id,
    )
    if not cand:
        return {"candidate_id": candidate_id, "status": "not_found"}
    if not cand["searching"] or not cand["digest_enabled"]:
        return {"candidate_id": candidate_id, "status": "paused"}

    pv = await db.fetchrow(
        """select version, facts, summary, embedding, confirmed_at from profile_version
           where candidate_id = $1 order by version desc limit 1""",
        candidate_id,
    )
    if not pv:
        return {"candidate_id": candidate_id, "status": "no_profile"}
    if not pv["confirmed_at"]:
        # Parsed facts are a guess until the candidate reviews them. Sending a digest
        # built from an unreviewed resume would make the guess look like a fact.
        return {"candidate_id": candidate_id, "status": "profile_unconfirmed"}

    prefs = [
        dict(r)
        for r in await db.fetch(
            """select kind, value, is_hard, confirmed_at from preference
               where candidate_id = $1 and revoked_at is null""",
            candidate_id,
        )
    ]

    facts = pv["facts"] or {}
    summary = pv["summary"]
    query = search_query(facts, summary)
    stored_embedding = db.from_vector(pv["embedding"])
    embedding = stored_embedding or await embed(profile_text(facts, summary))

    jobs = await retrieve_jobs(
        candidate_id=str(candidate_id),
        query_text=query,
        query_embedding=embedding,
        preferences=prefs,
    )
    if not jobs:
        return {"candidate_id": candidate_id, "status": "no_candidates", "retrieved": 0}

    ranked, rerank_result = await rerank_jobs(
        profile=rerank_profile_text(facts, summary),
        jobs=jobs,
        top_n=10,
    )

    delivered: list[dict[str, Any]] = []
    dropped_reasons = 0
    for rank, (job, score) in enumerate(ranked[: settings.digest_top_k], start=1):
        if score < settings.min_match_score:
            continue
        reason, errors, explain_result = await explain_match(
            facts=facts, summary=summary, job=job, preferences=prefs
        )
        if errors:
            dropped_reasons += 1
        if not reason_is_deliverable(reason):
            continue
        row = await db.fetchrow(
            """insert into match_result
                 (candidate_id, job_id, direction, score, rank, reason,
                  prompt_version, model, delivered_at, delivered_on)
               values ($1, $2, 'candidate_job', $3, $4, $5, $6, $7, now(), current_date)
               on conflict (candidate_id, job_id, delivered_on)
                 where direction = 'candidate_job' and delivered_on is not null
                 do nothing
               returning id""",
            candidate_id,
            job["id"],
            score,
            rank,
            reason,
            explain_result.prompt_version,
            explain_result.model,
        )
        if not row:
            continue
        delivered.append(
            {
                "match_id": str(row["id"]),
                "job_id": str(job["id"]),
                "title": job["title"],
                "company": job.get("company_name"),
                "location": job.get("location_text"),
                "reason": reason,
            }
        )

    if delivered:
        from ..observability import MATCHES_DELIVERED

        MATCHES_DELIVERED.inc(len(delivered))
        await db.execute(
            "insert into outbox (topic, payload) values ('digest', $1)",
            {
                "candidate_id": str(candidate_id),
                "email": cand["email"],
                "name": cand["name"],
                "matches": delivered,
            },
        )

    return {
        "candidate_id": candidate_id,
        "status": "ok",
        "retrieved": len(jobs),
        "ranked": len(ranked),
        "delivered": len(delivered),
        "citation_errors": dropped_reasons,
        "model": getattr(rerank_result, "model", None),
    }
