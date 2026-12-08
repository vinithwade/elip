"""Embeddings.

`hash` is a deterministic local embedder used for demos and tests: it is a hashing
vectoriser over word unigrams + bigrams. It is *not* semantic — it only guarantees
lexical overlap produces similarity, which is enough to exercise retrieval without an
API key. Production sets EMBEDDING_PROVIDER=openai.
"""

from __future__ import annotations

import hashlib
import math
import re

import httpx

from .config import settings

_TOKEN = re.compile(r"[a-z0-9][a-z0-9+#.\-]*")


def _tokens(text: str) -> list[str]:
    words = _TOKEN.findall(text.lower())
    return words + [f"{a}_{b}" for a, b in zip(words, words[1:], strict=False)]


def hash_embed(text: str, dim: int | None = None) -> list[float]:
    dim = dim or settings.embedding_dim
    vec = [0.0] * dim
    for token in _tokens(text):
        digest = hashlib.blake2b(token.encode(), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % dim
        sign = 1.0 if digest[4] & 1 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    if norm:
        vec = [v / norm for v in vec]
    return vec


async def embed(text: str) -> list[float]:
    """Embed one text. Cheap enough to call per job; batch in production if needed."""
    if settings.embedding_provider == "hash":
        return hash_embed(text)
    if not settings.openai_api_key:
        raise RuntimeError("EMBEDDING_PROVIDER=openai requires OPENAI_API_KEY")
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            "https://api.openai.com/v1/embeddings",
            headers={"Authorization": f"Bearer {settings.openai_api_key}"},
            json={"model": settings.embedding_model, "input": text[:8000]},
        )
        resp.raise_for_status()
        return resp.json()["data"][0]["embedding"]


def job_text(title: str, description: str | None, skills: list[str] | None) -> str:
    """What gets embedded for a job: title + skills + a short slice of description.

    Embedding the full description dilutes the signal and costs more. Full text is
    reserved for the rerank stage.
    """
    skills_part = " ".join(skills or [])
    return f"{title}. {skills_part}. {(description or '')[:600]}".strip()


def profile_text(facts: dict, summary: str | None) -> str:
    titles = facts.get("titles") or []
    skills = facts.get("skills") or []
    return f"{summary or ''} Titles: {', '.join(titles)}. Skills: {', '.join(skills)}.".strip()
