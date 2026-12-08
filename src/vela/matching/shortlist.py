"""Company-side shortlist generation."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from .. import db
from ..embeddings import embed
from ..llm import gateway as gateway_module
from ..llm.prompts import SHORTLIST_EXPLAIN_V1
from .explain import EXPLAIN_SCHEMA
from .reasons import profile_context, validate_reason
from .retrieval import retrieve_candidates_for_role
from .role_spec import parse_role

PROMPT_VERSION = "role.explain.v1"


def score_candidate(role_text: str, cand: dict[str, Any]) -> float:
    """Deterministic baseline score: semantic distance plus exact term overlap.

    Kept pure so the offline eval gate can measure it against labelled recruiter
    outcomes. Production can replace it with an LLM reranker without changing the
    contract: a score in [0, 1] and a cited explanation for every shortlisted person.
    """
    role_tokens = set(role_text.lower().split())
    text = f"{cand.get('headline') or ''} {cand.get('summary') or ''}".lower()
    overlap = len(role_tokens & set(text.split()))
    base = 1.0 - float(cand.get("distance") or 1.0)
    return round(max(0.0, min(0.99, 0.5 * base + 0.5 * min(1.0, overlap / 25))), 4)


async def _rerank_candidates(
    role_text: str, candidates: list[dict[str, Any]], top_n: int = 10
) -> list[tuple[dict[str, Any], float]]:
    """Cheap deterministic ranking for the demo; swap for an LLM rerank in production."""
    scored = [(cand, score_candidate(role_text, cand)) for cand in candidates]
    scored.sort(key=lambda pair: pair[1], reverse=True)
    return scored[:top_n]


async def generate_shortlist(*, org_id: str, requisition_id: str) -> dict[str, Any]:
    req = await db.fetchrow(
        """select r.*, o.name as org_name from requisition r
           join org o on o.id = r.org_id
           where r.id = $1 and r.org_id = $2""",
        requisition_id,
        org_id,
    )
    if not req:
        return {"status": "not_found"}

    spec = req["spec"] or {}
    if not spec:
        spec, _ = await parse_role(req["raw_text"])
        await db.execute("update requisition set spec = $1 where id = $2", spec, requisition_id)

    if spec.get("needs_clarification"):
        return {"status": "pending_clarification", "needs_clarification": spec["needs_clarification"]}

    role_embedding = await embed(req["raw_text"])
    pool = await retrieve_candidates_for_role(
        org_id=org_id,
        requisition_id=requisition_id,
        role_embedding=role_embedding,
        limit=200,
    )
    if not pool:
        return {"status": "ready", "items": [], "note": "No matching candidates in the pool today."}

    ranked = await _rerank_candidates(req["raw_text"], pool, top_n=10)

    synthetic_job = {
        "title": req["title"],
        "company_name": req["org_name"],
        "description": req["raw_text"],
        "location_text": (spec.get("location") or {}).get("text") or "",
        "remote": "remote" if "remote" in req["raw_text"].lower() else "unknown",
        "seniority": spec.get("seniority"),
        "comp_min": (spec.get("comp") or {}).get("min"),
        "comp_max": (spec.get("comp") or {}).get("max"),
        "currency": (spec.get("comp") or {}).get("currency"),
        "skills": [m["text"] for m in spec.get("must_have") or []],
    }

    items: list[dict[str, Any]] = []
    kept_ids: list[Any] = []
    for rank, (cand, score) in enumerate(ranked, start=1):
        p_ctx = profile_context(cand.get("facts"), cand.get("summary"))
        j_ctx = req["raw_text"]
        user = (
            f"ROLE\n<job>\n{req['raw_text'][:3000]}\n</job>\n\n"
            f"CANDIDATE\n<candidate>\n{p_ctx[:3000]}\n</candidate>"
        )
        result = await gateway_module.json(
            prompt_version=PROMPT_VERSION,
            system=SHORTLIST_EXPLAIN_V1,
            user=user,
            schema=EXPLAIN_SCHEMA,
            fake=lambda p=p_ctx, j=j_ctx: _fake_role_reason(p, j, synthetic_job),
        )
        reason, errors = validate_reason(result.data, profile_ctx=p_ctx, job_ctx=j_ctx, job=synthetic_job)
        if not reason["fit"]:
            continue

        await db.execute(
            """insert into match_result
                 (candidate_id, requisition_id, direction, score, rank, reason,
                  prompt_version, model)
               values ($1, $2, 'role_candidate', $3, $4, $5, $6, $7)
               on conflict (requisition_id, candidate_id) where direction = 'role_candidate'
               do update set score = excluded.score, rank = excluded.rank,
                             reason = excluded.reason, prompt_version = excluded.prompt_version,
                             model = excluded.model""",
            cand["id"],
            requisition_id,
            score,
            rank,
            reason,
            result.prompt_version,
            result.model,
        )
        items.append(
            {
                "candidate_id": str(cand["id"]),
                "display_name": cand.get("name") or "Candidate",
                "headline": cand.get("headline"),
                "location": cand.get("location_text"),
                "fit": reason["fit"],
                "gaps": reason["gaps"],
                "verify": reason["verify"],
                "why_role_may_appeal": reason["why_role_may_appeal"],
                "interest": "unknown",
                "citation_errors": len(errors),
            }
        )
        kept_ids.append(cand["id"])

    # Drop candidates that fell out of the new shortlist, unless an introduction already
    # points at the old row (billing and history must survive a regeneration).
    if kept_ids:
        await db.execute(
            """delete from match_result m
               where m.requisition_id = $1 and m.direction = 'role_candidate'
                 and not (m.candidate_id = any($2::uuid[]))
                 and not exists (select 1 from introduction i where i.match_id = m.id)""",
            requisition_id,
            kept_ids,
        )

    return {
        "status": "ready",
        "items": items,
        "generated_at": datetime.now(UTC).isoformat(),
        "count": len(items),
    }


def _fake_role_reason(profile_ctx: str, role_ctx: str, job: dict[str, Any]) -> dict[str, Any]:
    """Deterministic explanation for demo mode; same citation contract as the LLM path."""
    from .explain import _heuristic_reason

    # The heuristic explainer cites from the job context; for the shortlist the role text
    # is the job context, which is exactly what we want.
    return _heuristic_reason(profile_ctx, role_ctx, job)
