"""Explanation validation.

The explainability promise is only real if it is mechanically checkable. Every `fit` and
`gaps` bullet must carry a verbatim quote from the context the model was given. Invalid
bullets are dropped; if no `fit` bullets survive, the match is not delivered.

This is a hallucination gate that costs nothing: string containment, no judge model.
"""

from __future__ import annotations

import re
from typing import Any

MIN_QUOTE_WORDS = 2


def normalize(text: str) -> str:
    return " ".join((text or "").lower().split())


def cite_ok(quote: str, context: str) -> bool:
    q = normalize(quote)
    if len(q.split()) < MIN_QUOTE_WORDS:
        return False
    return q in normalize(context)


def profile_context(facts: dict[str, Any] | None, summary: str | None) -> str:
    parts = [summary or ""]
    for value in (facts or {}).values():
        if isinstance(value, list):
            parts.append(" ".join(str(v) for v in value))
        elif isinstance(value, dict):
            parts.extend(str(v) for v in value.values())
        else:
            parts.append(str(value))
    return "\n".join(p for p in parts if p)


def job_context(job: dict[str, Any]) -> str:
    skills = job.get("skills") or []
    return "\n".join(
        filter(
            None,
            [
                str(job.get("title") or ""),
                str(job.get("description") or ""),
                " ".join(str(s) for s in skills),
                str(job.get("company_name") or ""),
                str(job.get("location_text") or ""),
            ],
        )
    )


def validate_reason(
    reason: dict[str, Any],
    *,
    profile_ctx: str,
    job_ctx: str,
    job: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Return (cleaned_reason, errors). Errors are for metrics, not for the user."""
    errors: list[str] = []
    cleaned: dict[str, Any] = {
        "fit": [],
        "gaps": [],
        "verify": [str(v) for v in (reason.get("verify") or [])],
        "why_role_may_appeal": str(reason.get("why_role_may_appeal") or "").strip(),
    }

    for section, ctx_for_source in (("fit", {"profile": profile_ctx, "job": job_ctx}),
                                    ("gaps", {"profile": profile_ctx, "job": job_ctx})):
        for item in reason.get(section) or []:
            if not isinstance(item, dict):
                errors.append(f"{section}:not-an-object")
                continue
            text = str(item.get("text") or "").strip()
            evidence = item.get("evidence") or {}
            source = evidence.get("source")
            quote = str(evidence.get("quote") or "")
            if source not in ctx_for_source:
                errors.append(f"{section}:bad-source:{source}")
                continue
            if not cite_ok(quote, ctx_for_source[source]):
                errors.append(f"{section}:uncited:{quote[:40]}")
                continue
            if not text:
                errors.append(f"{section}:empty-text")
                continue
            cleaned[section].append({"text": text, "evidence": {"source": source, "quote": quote}})

    # Honest uncertainty is mandatory when the job hides key facts.
    if job is not None:
        verify = cleaned["verify"]
        if job.get("comp_max") is None and not any("comp" in v.lower() or "salary" in v.lower() for v in verify):
            verify.append("Compensation is not listed")
        if job.get("remote") in (None, "unknown") and not any("remote" in v.lower() for v in verify):
            verify.append("Remote policy is unclear")
        if job.get("seniority") is None and not any("senior" in v.lower() or "level" in v.lower() for v in verify):
            verify.append("Seniority level is not stated")

    if cleaned["gaps"] and not cleaned["fit"]:
        errors.append("gaps-without-fit")

    return cleaned, errors


def reason_is_deliverable(reason: dict[str, Any]) -> bool:
    return bool(reason.get("fit"))


_ENTITY = re.compile(r"\b(?:[A-Z][A-Za-z0-9+#.&-]{1,}|(?:19|20)\d{2})\b")
_YEAR = re.compile(r"^(?:19|20)\d{2}$")
_STOP = {
    "the", "this", "that", "your", "you", "with", "and", "for", "from", "our", "their",
    "they", "who", "what", "when", "where", "why", "how", "a", "an", "in", "on", "at",
    "to", "of", "as", "is", "are", "be", "by", "or",
}


def introduced_entities(text: str, base_text: str) -> list[str]:
    """Tokens that look like named entities in `text` but do not appear in `base_text`.

    Deliberately strict: a false positive only costs one dropped edit; a false negative
    fabricates experience on a resume. Sentence-initial capitalisation is ignored (it is
    grammar, not an entity); years and mid-sentence proper nouns are not.
    """
    base = normalize(base_text)
    missing: list[str] = []
    for match in _ENTITY.finditer(text or ""):
        token = match.group(0)
        if token.lower() in _STOP:
            continue
        is_year = bool(_YEAR.match(token))
        if not is_year:
            # Strip spaces only: a trailing newline is still a sentence boundary, while a
            # trailing space just means the entity follows a word mid-sentence.
            prefix = (text or "")[: match.start()].rstrip(" \t")
            if not prefix or prefix[-1] in ".!?\n:-—":
                continue
        if normalize(token) not in base:
            missing.append(token)
    return missing
