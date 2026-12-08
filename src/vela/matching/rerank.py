"""LLM reranking. Scores are per (candidate, job) and never stored on the person."""

from __future__ import annotations

import hashlib
import re
from typing import Any

from ..llm import gateway as gateway_module
from ..llm.prompts import MATCH_RERANK_V1

PROMPT_VERSION = "match.rerank.v1"

RERANK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["ranked"],
    "properties": {
        "ranked": {
            "type": "array",
            "maxItems": 10,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "job_id", "score", "must_have_hits", "must_have_gaps", "seniority_fit",
                    "comp_fit", "location_fit",
                ],
                "properties": {
                    "job_id": {"type": "string"},
                    "score": {"type": "number", "minimum": 0, "maximum": 1},
                    "must_have_hits": {"type": "array", "items": {"type": "string"}},
                    "must_have_gaps": {"type": "array", "items": {"type": "string"}},
                    "seniority_fit": {"type": "string", "enum": ["under", "match", "stretch"]},
                    "comp_fit": {"type": "string", "enum": ["below", "unknown", "match", "above"]},
                    "location_fit": {"type": "string", "enum": ["ok", "relocation", "remote", "unknown"]},
                },
            },
        }
    },
}

_WORD = re.compile(r"[a-z0-9][a-z0-9+#.\-]{2,}")


def _tokens(text: str) -> set[str]:
    return set(_WORD.findall((text or "").lower()))


def profile_text(facts: dict[str, Any], summary: str | None) -> str:
    titles = " ".join(facts.get("titles") or [])
    skills = " ".join(facts.get("skills") or [])
    return f"{summary or ''} Titles: {titles}. Skills: {skills}."


def job_text(job: dict[str, Any]) -> str:
    return f"{job.get('title','')} {job.get('description','')} {' '.join(job.get('skills') or [])}"


def _job_block(job: dict[str, Any]) -> str:
    comp = "unknown"
    if job.get("comp_min") or job.get("comp_max"):
        comp = f"{job.get('comp_min')}-{job.get('comp_max')} {job.get('currency') or ''}".strip()
    return (
        f"<job id=\"{job['id']}\">\n"
        f"title: {job.get('title')}\n"
        f"company: {job.get('company_name')}\n"
        f"location: {job.get('location_text')} (remote={job.get('remote')})\n"
        f"seniority: {job.get('seniority')}\n"
        f"comp: {comp}\n"
        f"skills: {', '.join(job.get('skills') or [])}\n"
        f"description: {(job.get('description') or '')[:2500]}\n"
        f"</job>"
    )


def _heuristic_rerank(profile: str, jobs: list[dict[str, Any]], top_n: int) -> dict[str, Any]:
    """Deterministic fallback so the pipeline runs without a model.

    It is a lexical overlap score, not a replacement for a reranker.
    """
    p = _tokens(profile)
    ranked = []
    for job in jobs:
        j = _tokens(job_text(job))
        overlap = len(p & j)
        score = min(0.95, 0.25 + overlap / max(12, len(j) * 0.25))
        ranked.append(
            {
                "job_id": str(job["id"]),
                "score": round(score, 4),
                "must_have_hits": sorted(p & set(s.lower() for s in (job.get("skills") or [])))[:5],
                "must_have_gaps": [],
                "seniority_fit": "match",
                "comp_fit": "unknown" if job.get("comp_max") is None else "match",
                "location_fit": "remote" if job.get("remote") == "remote" else "ok",
            }
        )
    ranked.sort(key=lambda r: r["score"], reverse=True)
    return {"ranked": ranked[:top_n]}


async def rerank_jobs(
    *,
    profile: str,
    jobs: list[dict[str, Any]],
    top_n: int | None = None,
) -> tuple[list[tuple[dict[str, Any], float]], Any]:
    """Return [(job, score)] ordered by score, plus the LLMResult for observability."""
    top_n = top_n or 10
    if not jobs:
        return [], None
    by_id = {str(j["id"]): j for j in jobs}
    user = "CANDIDATE PROFILE\n" + profile + "\n\nJOBS\n" + "\n\n".join(_job_block(j) for j in jobs)
    result = await gateway_module.json(
        prompt_version=PROMPT_VERSION,
        system=MATCH_RERANK_V1.format(top_n=top_n),
        user=user,
        schema=RERANK_SCHEMA,
        fake=lambda: _heuristic_rerank(profile, jobs, top_n),
    )
    out: list[tuple[dict[str, Any], float]] = []
    seen: set[str] = set()
    for item in result.data.get("ranked", []):
        job_id = str(item.get("job_id", ""))
        if job_id in seen or job_id not in by_id:
            continue
        seen.add(job_id)
        score = max(0.0, min(1.0, float(item.get("score", 0))))
        out.append((by_id[job_id], score))
    out.sort(key=lambda pair: pair[1], reverse=True)
    return out[:top_n], result


def pool_hash(jobs: list[dict[str, Any]]) -> str:
    digest = hashlib.sha256("".join(sorted(str(j["id"]) for j in jobs)).encode()).hexdigest()
    return digest[:16]
