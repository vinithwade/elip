"""Job ingestion: adapters, normalization, dedupe, expiry."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx


@dataclass
class RawJob:
    external_id: str
    title: str
    description: str = ""
    company_name: str = ""
    company_domain: str = ""
    location_text: str = ""
    city: str | None = None
    country_code: str | None = None
    remote: str = "unknown"
    employment_type: str = "full_time"
    seniority: str | None = None
    industry: str | None = None
    comp_min: float | None = None
    comp_max: float | None = None
    currency: str | None = None
    skills: list[str] = field(default_factory=list)
    posted_at: str | None = None
    canonical_url: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


class SourceAdapter(Protocol):
    name: str

    async def fetch(self, config: dict[str, Any]) -> list[RawJob]: ...


_REMOTE = re.compile(r"\b(remote|anywhere|distributed)\b", re.IGNORECASE)
_SENIORITY = [
    ("intern", r"\bintern(ship)?\b"),
    ("junior", r"\b(junior|new grad|graduate)\b"),
    ("senior", r"\b(senior|staff|principal|lead)\b"),
]


def infer_remote(text: str) -> str:
    if _REMOTE.search(text or ""):
        return "remote"
    if re.search(r"\bhybrid\b", text or "", re.IGNORECASE):
        return "hybrid"
    if re.search(r"\bon-?site\b", text or "", re.IGNORECASE):
        return "onsite"
    return "unknown"


def infer_seniority(text: str) -> str | None:
    for band, pattern in _SENIORITY:
        if re.search(pattern, text or "", re.IGNORECASE):
            return band
    return None


def content_hash(job: RawJob) -> str:
    payload = "|".join(
        [
            job.title.strip(),
            (job.description or "").strip(),
            job.location_text.strip(),
            str(job.comp_min),
            str(job.comp_max),
            job.currency or "",
            job.remote,
        ]
    )
    return hashlib.sha256(payload.encode()).hexdigest()


class GreenhouseAdapter:
    name = "greenhouse"

    async def fetch(self, config: dict[str, Any]) -> list[RawJob]:
        token = config["token"]
        url = f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs"
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(url, params={"content": "true"})
            resp.raise_for_status()
            data = resp.json()
        jobs: list[RawJob] = []
        for item in data.get("jobs", []):
            location = (item.get("location") or {}).get("name") or ""
            description = re.sub(r"<[^>]+>", " ", item.get("content") or "")
            description = re.sub(r"\s+", " ", description).strip()
            jobs.append(
                RawJob(
                    external_id=str(item["id"]),
                    title=item.get("title") or "Untitled",
                    description=description,
                    company_name=config.get("company_name") or token.title(),
                    company_domain=config.get("company_domain") or f"{token}.com",
                    location_text=location,
                    remote=infer_remote(f"{location} {description[:500]}"),
                    seniority=infer_seniority(item.get("title") or ""),
                    canonical_url=item.get("absolute_url") or "",
                    posted_at=item.get("updated_at"),
                    raw=item,
                )
            )
        return jobs


class LeverAdapter:
    name = "lever"

    async def fetch(self, config: dict[str, Any]) -> list[RawJob]:
        token = config["token"]
        url = f"https://api.lever.co/v0/postings/{token}"
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(url, params={"mode": "json"})
            resp.raise_for_status()
            data = resp.json()
        jobs: list[RawJob] = []
        for item in data:
            categories = item.get("categories") or {}
            location = categories.get("location") or ""
            description = re.sub(r"<[^>]+>", " ", item.get("descriptionPlain") or "")
            jobs.append(
                RawJob(
                    external_id=str(item["id"]),
                    title=item.get("text") or "Untitled",
                    description=description.strip(),
                    company_name=config.get("company_name") or token.title(),
                    company_domain=config.get("company_domain") or f"{token}.com",
                    location_text=location,
                    remote=infer_remote(f"{location} {item.get('workplaceType') or ''}"),
                    employment_type="intern" if "intern" in (item.get("text") or "").lower() else "full_time",
                    seniority=infer_seniority(item.get("text") or ""),
                    canonical_url=item.get("hostedUrl") or "",
                    posted_at=str(item.get("createdAt") or ""),
                    raw=item,
                )
            )
        return jobs


ADAPTERS: dict[str, SourceAdapter] = {
    "greenhouse": GreenhouseAdapter(),
    "lever": LeverAdapter(),
}
