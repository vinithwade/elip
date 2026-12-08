"""Role parsing: turn a hiring manager's prose into a structured, confidence-scored spec."""

from __future__ import annotations

import re
from typing import Any

from ..llm import gateway as gateway_module
from ..llm.prompts import ROLE_SPEC_V1

PROMPT_VERSION = "role.spec.v1"

ROLE_SPEC_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "must_have", "nice_to_have", "location", "comp", "seniority", "needs_clarification",
    ],
    "properties": {
        "must_have": {
            "type": "array",
            "maxItems": 8,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["text", "confidence"],
                "properties": {
                    "text": {"type": "string"},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                },
            },
        },
        "nice_to_have": {"type": "array", "maxItems": 8, "items": {"type": "string"}},
        "location": {
            "type": "object",
            "additionalProperties": False,
            "required": ["text", "confidence"],
            "properties": {
                "text": {"type": "string"},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            },
        },
        "comp": {
            "type": "object",
            "additionalProperties": False,
            "required": ["min", "max", "currency", "confidence"],
            "properties": {
                "min": {"type": ["number", "null"]},
                "max": {"type": ["number", "null"]},
                "currency": {"type": ["string", "null"]},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            },
        },
        "seniority": {
            "type": "string",
            "enum": ["intern", "junior", "mid", "senior", "staff", "unknown"],
        },
        "needs_clarification": {"type": "array", "maxItems": 5, "items": {"type": "string"}},
    },
}

SKILLS = [
    "python", "go", "rust", "java", "typescript", "javascript", "react", "next.js", "node",
    "sql", "postgres", "postgresql", "mysql", "redis", "kafka", "docker", "kubernetes",
    "aws", "gcp", "azure", "terraform", "graphql", "rest", "fastapi", "django", "flask",
    "pytorch", "tensorflow", "llm", "rag", "embeddings", "openai", "machine learning",
    "ml", "data engineering", "spark", "airflow", "salesforce", "hubspot", "figma",
    "product design", "gtm", "seo", "content", "recruiting", "sales",
]

_SENIORITY = [
    ("intern", ["intern", "internship"]),
    ("junior", ["junior", "new grad", "graduate", "0-2 years", "1+ year"]),
    ("mid", ["mid", "3+ years", "2+ years", "4+ years"]),
    ("senior", ["senior", "5+ years", "6+ years", "staff"]),
    ("staff", ["staff", "principal", "lead"]),
]


def _parse_comp(lower: str) -> dict[str, Any] | None:
    """Parse the two shapes people actually write: '$120k' and '18 LPA'."""
    m = re.search(r"(\$|₹|usd|inr)\s?([\d,.]+)\s?(k|m|lpa|lakhs?|lakh)?", lower)
    unit = ""
    if m:
        symbol, raw, unit = m.group(1), m.group(2), (m.group(3) or "")
    else:
        m = re.search(r"([\d,.]+)\s?(k|m|lpa|lakhs?|lakh)\b", lower)
        if not m:
            return None
        symbol, raw, unit = "", m.group(1), m.group(2)

    try:
        amount = float(raw.replace(",", ""))
    except ValueError:
        return None
    if unit == "k":
        amount *= 1_000
    elif unit == "m":
        amount *= 1_000_000
    elif unit in {"lpa", "lakh", "lakhs"}:
        amount *= 100_000
    is_inr = symbol in {"₹", "inr"} or unit in {"lpa", "lakh", "lakhs"} or ("₹" in m.group(0))
    return {
        "min": None,
        "max": amount,
        "currency": "INR" if is_inr else "USD",
        "confidence": 0.7,
    }


def _fake_spec(raw_text: str) -> dict[str, Any]:
    lower = raw_text.lower()
    must = [
        {"text": skill, "confidence": 0.75}
        for skill in SKILLS
        if re.search(rf"\b{re.escape(skill)}\b", lower)
    ][:6]
    needs: list[str] = []

    comp = _parse_comp(lower)
    if comp is None:
        comp = {"min": None, "max": None, "currency": None, "confidence": 0.1}
        needs.append("compensation range")

    location = {"text": "", "confidence": 0.2}
    for city in ["san francisco", "sf", "new york", "london", "bangalore", "bengaluru", "pune", "gurugram", "remote"]:
        if city in lower:
            location = {"text": "Remote" if city == "remote" else city.title(), "confidence": 0.8}
            break
    if not location["text"]:
        needs.append("location / remote policy")

    seniority = "unknown"
    for band, needles in _SENIORITY:
        if any(n in lower for n in needles):
            seniority = band
            break

    return {
        "must_have": must,
        "nice_to_have": [],
        "location": location,
        "comp": comp,
        "seniority": seniority,
        "needs_clarification": needs[:4],
    }


async def parse_role(raw_text: str) -> tuple[dict[str, Any], Any]:
    result = await gateway_module.json(
        prompt_version=PROMPT_VERSION,
        system=ROLE_SPEC_V1,
        user=raw_text[:6000],
        schema=ROLE_SPEC_SCHEMA,
        fake=lambda: _fake_spec(raw_text),
    )
    spec = result.data
    # Deterministic post-check: low-confidence location or any low-confidence must-have
    # blocks shortlist generation and asks the hiring manager instead of guessing.
    needs = list(spec.get("needs_clarification") or [])
    if (spec.get("location") or {}).get("confidence", 0) < 0.6 and "location / remote policy" not in needs:
        needs.append("location / remote policy")
    for item in spec.get("must_have") or []:
        if item.get("confidence", 0) < 0.6:
            label = f"confirm must-have: {item.get('text')}"
            if label not in needs:
                needs.append(label)
    spec["needs_clarification"] = needs[:5]
    return spec, result
