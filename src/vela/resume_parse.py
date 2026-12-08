"""Resume text extraction and a deliberately shallow fact extractor.

In production the fact extraction is an LLM call with a schema (and the candidate confirms
the result). The deterministic version here keeps the demo runnable and is honest about
being a proposal.
"""

from __future__ import annotations

import re
from io import BytesIO

from pypdf import PdfReader

from .matching.role_spec import SKILLS

_TITLE = re.compile(
    r"^[A-Z][A-Za-z/&+.\- ]{2,60}(engineer|developer|designer|manager|analyst|scientist|"
    r"architect|lead|director|consultant|intern)\b",
    re.IGNORECASE,
)


def extract_text(filename: str, data: bytes) -> str:
    name = (filename or "").lower()
    if name.endswith(".pdf"):
        reader = PdfReader(BytesIO(data))
        return "\n".join((page.extract_text() or "") for page in reader.pages).strip()
    if name.endswith((".txt", ".md")):
        return data.decode("utf-8", "replace").strip()
    raise ValueError("Only PDF, .txt and .md resumes are supported")


def extract_facts(text: str) -> dict:
    lower = text.lower()
    skills = [
        skill
        for skill in SKILLS
        if re.search(rf"\b{re.escape(skill)}\b", lower)
    ]
    titles: list[str] = []
    for line in text.splitlines()[:40]:
        cleaned = line.strip()
        if 3 <= len(cleaned) <= 80 and _TITLE.match(cleaned) and cleaned not in titles:
            titles.append(cleaned)
    return {
        "skills": skills[:20],
        "titles": titles[:5],
        "excerpt": text[:1800],
    }


def summarize(text: str) -> str:
    first = " ".join(text.split())
    return first[:500]
