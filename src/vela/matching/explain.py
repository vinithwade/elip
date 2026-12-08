"""Explanation stage: the expensive, user-visible part. Runs on 3-5 items only."""

from __future__ import annotations

import re
from typing import Any

from ..llm import gateway as gateway_module
from ..llm.prompts import MATCH_EXPLAIN_V1
from .reasons import job_context, profile_context, validate_reason

PROMPT_VERSION = "match.explain.v1"

EXPLAIN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["fit", "gaps", "verify", "why_role_may_appeal"],
    "properties": {
        "fit": {
            "type": "array",
            "minItems": 1,
            "maxItems": 3,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["text", "evidence"],
                "properties": {
                    "text": {"type": "string"},
                    "evidence": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["source", "quote"],
                        "properties": {
                            "source": {"type": "string", "enum": ["profile", "job"]},
                            "quote": {"type": "string"},
                        },
                    },
                },
            },
        },
        "gaps": {
            "type": "array",
            "maxItems": 3,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["text", "evidence"],
                "properties": {
                    "text": {"type": "string"},
                    "evidence": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["source", "quote"],
                        "properties": {
                            "source": {"type": "string", "enum": ["profile", "job"]},
                            "quote": {"type": "string"},
                        },
                    },
                },
            },
        },
        "verify": {"type": "array", "maxItems": 4, "items": {"type": "string"}},
        "why_role_may_appeal": {"type": "string"},
    },
}

_WORD = re.compile(r"[a-z0-9][a-z0-9+#.\-]{2,}")
_STOP = {
    "the", "and", "for", "with", "you", "your", "our", "are", "will", "have", "has", "this",
    "that", "from", "they", "their", "who", "what", "when", "where", "why", "how", "all",
    "not", "but", "can", "any", "use", "using", "work", "working", "team", "role", "job",
    "about", "into", "over", "more", "than", "years", "year", "experience", "strong",
    "engineer", "engineering", "software", "product", "company", "build", "building",
    "design", "systems", "data", "own", "you'll", "we're", "day", "days",
}


def _tokens(text: str) -> set[str]:
    return {t for t in _WORD.findall((text or "").lower()) if t not in _STOP}


def _window(text: str, needle: str, max_words: int = 4) -> str | None:
    """A contiguous word window starting at `needle`, safe to cite verbatim."""
    idx = text.lower().find(needle.lower())
    if idx < 0:
        return None
    start = text.rfind(" ", 0, max(0, idx - 1)) + 1
    return " ".join(text[start:].split()[:max_words])


def _heuristic_reason(profile_ctx: str, job_ctx: str, job: dict[str, Any]) -> dict[str, Any]:
    profile_tokens = _tokens(profile_ctx)
    job_skills = [str(s).lower() for s in (job.get("skills") or [])]
    # Skills are the strongest honest signal; fall back to any non-generic shared token.
    shared_skills = [
        skill
        for skill in job_skills
        if skill in profile_tokens or (skill and all(part in profile_tokens for part in _tokens(skill)))
    ]
    shared = shared_skills or list(_tokens(job_ctx) & profile_tokens)

    fit: list[dict[str, Any]] = []
    for token in shared:
        quote = _window(job_ctx, token, max_words=4)
        if quote:
            fit.append(
                {
                    "text": f"The role uses {token}, which is already in your background.",
                    "evidence": {"source": "job", "quote": quote},
                }
            )
        if len(fit) == 2:
            break

    if len(fit) < 2:
        title = str(job.get("title") or "")
        words = title.split()
        if len(words) >= 3:
            fit.append(
                {
                    "text": "The title sits close to your recent experience.",
                    "evidence": {"source": "job", "quote": " ".join(words[:3])},
                }
            )

    job_only = [s for s in job_skills if s not in profile_tokens] or list(
        _tokens(job_ctx) - profile_tokens
    )
    gaps: list[dict[str, Any]] = []
    for token in job_only:
        quote = _window(job_ctx, token, max_words=4)
        if quote:
            gaps.append(
                {
                    "text": f"The posting mentions {token}; your profile does not show it.",
                    "evidence": {"source": "job", "quote": quote},
                }
            )
        if len(gaps) == 2:
            break

    verify: list[str] = []
    if job.get("comp_max") is None:
        verify.append("Compensation is not listed")
    if job.get("remote") in (None, "unknown"):
        verify.append("Remote policy is unclear")

    title = job.get("title") or "This role"
    company = job.get("company_name") or "the company"
    location = job.get("location_text") or ("remote" if job.get("remote") == "remote" else "location unspecified")
    why = f"{title} at {company} is {location}, and the posting overlaps with the work you have already done."

    return {"fit": fit, "gaps": gaps, "verify": verify, "why_role_may_appeal": why}


async def explain_match(
    *,
    facts: dict[str, Any],
    summary: str | None,
    job: dict[str, Any],
    preferences: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[str], Any]:
    p_ctx = profile_context(facts, summary)
    j_ctx = job_context(job)
    pref_text = "\n".join(
        f"- {p['kind']}: {p['value']}" for p in (preferences or []) if p.get("is_hard")
    )
    user = (
        "CANDIDATE PROFILE\n"
        f"{p_ctx}\n\n"
        "STATED PREFERENCES\n"
        f"{pref_text or '- none stated'}\n\n"
        "JOB\n"
        "<job>\n"
        f"title: {job.get('title')}\n"
        f"company: {job.get('company_name')}\n"
        f"location: {job.get('location_text')}\n"
        f"remote: {job.get('remote')}\n"
        f"seniority: {job.get('seniority')}\n"
        f"comp: {job.get('comp_min')}-{job.get('comp_max')} {job.get('currency') or ''}\n"
        f"skills: {', '.join(job.get('skills') or [])}\n"
        f"description: {(job.get('description') or '')[:3000]}\n"
        "</job>"
    )
    result = await gateway_module.json(
        prompt_version=PROMPT_VERSION,
        system=MATCH_EXPLAIN_V1,
        user=user,
        schema=EXPLAIN_SCHEMA,
        fake=lambda: _heuristic_reason(p_ctx, j_ctx, job),
    )
    cleaned, errors = validate_reason(
        result.data, profile_ctx=p_ctx, job_ctx=j_ctx, job=job
    )
    return cleaned, errors, result
