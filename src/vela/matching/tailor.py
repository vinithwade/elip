"""Resume tailoring as validated operations.

The model never produces a resume. It produces edits against existing text; a validator
rejects any edit that introduces a named entity (employer, title, date, number, degree,
certification, tool) not present in the base resume.
"""

from __future__ import annotations

from typing import Any

from ..llm import gateway as gateway_module
from ..llm.prompts import RESUME_OPS_V1
from .reasons import introduced_entities

PROMPT_VERSION = "resume.ops.v1"

ALLOWED_OPS = {"replace", "reorder", "tighten", "remove"}
MAX_OPS = 8

OPS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["ops"],
    "properties": {
        "ops": {
            "type": "array",
            "maxItems": MAX_OPS,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["op", "path", "from", "to"],
                "properties": {
                    "op": {"type": "string", "enum": sorted(ALLOWED_OPS)},
                    "path": {"type": "string"},
                    "from": {"type": "string"},
                    "to": {"type": "string"},
                },
            },
        }
    },
}


def validate_ops(
    base_text: str, ops: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (valid_ops, dropped). Dropped carries the reason for the UI."""
    valid: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []

    for op in ops[:MAX_OPS]:
        kind = op.get("op")
        path = str(op.get("path") or "")
        src = str(op.get("from") or "")
        dst = str(op.get("to") or "")

        if kind not in ALLOWED_OPS:
            dropped.append({**op, "reason": f"unknown op {kind!r}"})
            continue
        if not path:
            dropped.append({**op, "reason": "missing path"})
            continue
        if not src or src not in base_text:
            dropped.append({**op, "reason": "source text not found in resume"})
            continue
        if kind == "reorder":
            # reorder is a no-op for text rendering; keep it only if the target exists
            valid.append(op)
            continue
        if kind != "remove" and len(dst) > len(src) * 1.4 + 20:
            dropped.append({**op, "reason": "edit lengthens the bullet by more than 40%"})
            continue
        # Check the entity in the sentence it will actually live in. A replacement
        # fragment can start with a proper noun ("Google payments team") that is not
        # sentence-initial once it is substituted into the resume line, so checking the
        # fragment alone would let an invented employer through.
        new_entities = (
            introduced_entities(apply_ops(base_text, [op]), base_text)
            if kind != "remove"
            else []
        )
        if new_entities:
            dropped.append({**op, "reason": f"introduces {', '.join(new_entities[:3])}, not in base resume"})
            continue
        valid.append(op)

    return valid, dropped


def apply_ops(base_text: str, ops: list[dict[str, Any]]) -> str:
    """Apply replace/tighten/remove by exact match. Reorder is ignored in text rendering."""
    text = base_text
    for op in ops:
        if op.get("op") in {"replace", "tighten", "remove"} and op.get("from") in text:
            text = text.replace(op["from"], op.get("to", ""), 1)
    return text


async def propose_ops(*, base_resume_text: str, job: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], Any]:
    job_text = (
        f"title: {job.get('title')}\ncompany: {job.get('company_name')}\n"
        f"description: {(job.get('description') or '')[:2500]}"
    )
    user = f"RESUME\n{base_resume_text[:6000]}\n\nTARGET JOB\n{job_text}"
    result = await gateway_module.json(
        prompt_version=PROMPT_VERSION,
        system=RESUME_OPS_V1,
        user=user,
        schema=OPS_SCHEMA,
        fake=lambda: {"ops": []},
    )
    valid, dropped = validate_ops(base_resume_text, result.data.get("ops", []))
    return valid, dropped, result
