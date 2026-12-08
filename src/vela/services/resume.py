"""Resume ingestion, tailoring, approval, and file access."""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path
from typing import Any

from .. import db
from ..config import settings
from ..embeddings import embed, profile_text
from ..errors import ApiError
from ..matching.retrieval import retrieve_jobs_by_ids
from ..matching.tailor import apply_ops, propose_ops, validate_ops
from ..pdf import render_resume_pdf
from ..resume_parse import extract_facts, extract_text, summarize
from ..storage import get_storage


def _extension(filename: str) -> str:
    return Path(filename or "").suffix.lower()[:10] or ".bin"


async def store_resume(
    candidate_id: str, filename: str, content_type: str | None, data: bytes
) -> dict[str, Any]:
    if len(data) > settings.max_resume_bytes:
        raise ApiError(413, "resume-too-large", "Resume must be under 5 MB")
    if not data:
        raise ApiError(422, "resume-empty", "The uploaded file is empty")
    try:
        text = extract_text(filename or "", data)
    except ValueError as exc:
        raise ApiError(422, "resume-format", str(exc)) from exc
    if len(text) < 50:
        raise ApiError(422, "resume-empty", "Could not read text from that file")

    facts = extract_facts(text)
    summary = summarize(text)
    embedding = await embed(profile_text(facts, summary))
    digest = hashlib.sha256(data).hexdigest()
    key = f"resume/{candidate_id}/{digest[:20]}{_extension(filename)}"
    storage = get_storage()
    await storage.put(key, data, content_type or "application/octet-stream")
    try:
        async with db.transaction() as conn:
            resume = await conn.fetchrow(
                """insert into resume (candidate_id, s3_key, filename, mime, sha256, text_content)
                   values ($1, $2, $3, $4, $5, $6) returning id""",
                candidate_id,
                key,
                filename,
                content_type,
                digest,
                text,
            )
            version = await conn.fetchval(
                "select coalesce(max(version), 0) + 1 from profile_version where candidate_id = $1",
                candidate_id,
            )
            await conn.execute(
                """insert into profile_version
                     (candidate_id, version, facts, summary, embedding, source)
                   values ($1, $2, $3, $4, $5, 'resume')""",
                candidate_id,
                version,
                facts,
                summary,
                db.vector(embedding),
            )
            await conn.execute(
                "update candidate set headline = coalesce(headline, $2) where id = $1",
                candidate_id,
                (facts["titles"] or [None])[0],
            )
    except Exception:
        await storage.delete(key)
        raise

    return {
        "resume_id": str(resume["id"]),
        "profile_version": version,
        "storage": "remote" if settings.storage_backend == "s3" else "local",
        "parsed": {"titles": facts["titles"], "skills": facts["skills"]},
        "needs_confirmation": ["titles", "skills", "summary"],
    }


async def list_resumes(candidate_id: str) -> dict[str, Any]:
    rows = await db.fetch(
        """select id, filename, mime, created_at from resume
           where candidate_id = $1 order by created_at desc""",
        candidate_id,
    )
    versions = await db.fetch(
        """select rv.id, rv.version, rv.job_id, rv.ops, rv.approved_at, rv.created_at,
                  rv.rendered_s3_key
           from resume_version rv join resume r on r.id = rv.resume_id
           where r.candidate_id = $1 order by rv.created_at desc limit 50""",
        candidate_id,
    )
    return {
        "resumes": [
            {
                "id": str(r["id"]),
                "filename": r["filename"],
                "mime": r["mime"],
                "created_at": r["created_at"].isoformat(),
            }
            for r in rows
        ],
        "versions": [
            {
                "id": str(v["id"]),
                "version": v["version"],
                "job_id": str(v["job_id"]) if v["job_id"] else None,
                "ops": v["ops"] or [],
                "approved": v["approved_at"] is not None,
                "created_at": v["created_at"].isoformat(),
            }
            for v in versions
        ],
    }


async def tailor_for_job(candidate_id: str, job_id: str) -> dict[str, Any]:
    resume = await db.fetchrow(
        "select id, text_content from resume where candidate_id = $1 order by created_at desc limit 1",
        candidate_id,
    )
    if not resume or not resume["text_content"]:
        raise ApiError(404, "resume-missing", "Upload a resume first")
    try:
        jobs = await retrieve_jobs_by_ids([str(uuid.UUID(job_id))])
    except ValueError as exc:
        raise ApiError(422, "invalid-job_id", "job_id is not a valid id") from exc
    if not jobs:
        raise ApiError(404, "job-not-found", "Job not found or expired")
    valid, dropped, result = await propose_ops(
        base_resume_text=resume["text_content"], job=jobs[0]
    )
    for index, op in enumerate(valid, start=1):
        op["id"] = f"op_{index}"
    version = await db.fetchval(
        "select coalesce(max(version), 0) + 1 from resume_version where resume_id = $1",
        resume["id"],
    )
    row = await db.fetchrow(
        """insert into resume_version
             (resume_id, version, job_id, facts, ops, rendered_text)
           values ($1, $2, $3, $4, $5, $6)
           returning id""",
        resume["id"],
        version,
        jobs[0]["id"],
        {"base_text": resume["text_content"][:20000]},
        valid,
        apply_ops(resume["text_content"], valid),
    )
    return {
        "resume_id": str(resume["id"]),
        "resume_version_id": str(row["id"]),
        "version": version,
        "job": {
            "id": str(jobs[0]["id"]),
            "title": jobs[0]["title"],
            "company": jobs[0].get("company_name"),
        },
        "ops": valid,
        "dropped": dropped,
        "model": result.model,
        "note": "Nothing is exported or sent until you approve.",
    }


async def approve_version(
    candidate_id: str, resume_id: str, version: int, approved_op_ids: list[str]
) -> dict[str, Any]:
    try:
        resume_uuid = uuid.UUID(str(resume_id))
    except ValueError as exc:
        raise ApiError(422, "invalid-resume_id", "resume_id is not a valid id") from exc
    row = await db.fetchrow(
        """select rv.id, rv.ops, rv.rendered_text, rv.job_id, r.text_content
           from resume_version rv join resume r on r.id = rv.resume_id
           where rv.resume_id = $1 and rv.version = $2 and r.candidate_id = $3""",
        resume_uuid,
        version,
        candidate_id,
    )
    if not row:
        raise ApiError(404, "resume-version-not-found", "Resume version not found")
    base_text = row["text_content"] or ""
    ops = [op for op in (row["ops"] or []) if op.get("id") in set(approved_op_ids)]
    valid, dropped = validate_ops(base_text, ops)
    rendered = apply_ops(base_text, valid)

    key = f"resume-versions/{candidate_id}/{resume_uuid}/v{version}.pdf"
    pdf = render_resume_pdf(rendered)
    storage = get_storage()
    await storage.put(key, pdf, "application/pdf")
    await db.execute(
        """update resume_version set ops = $2, rendered_text = $3, rendered_s3_key = $4,
             approved_at = now() where id = $1""",
        row["id"],
        valid,
        rendered,
        key,
    )
    return {
        "resume_id": str(resume_uuid),
        "version": version,
        "approved_ops": len(valid),
        "dropped": dropped,
        "pdf_url": settings.public_url(
            f"/v1/me/resume/{resume_uuid}/versions/{version}/pdf"
        ),
    }


async def get_approved_pdf(candidate_id: str, resume_id: str, version: int) -> bytes:
    try:
        resume_uuid = uuid.UUID(str(resume_id))
    except ValueError as exc:
        raise ApiError(422, "invalid-resume_id", "resume_id is not a valid id") from exc
    row = await db.fetchrow(
        """select rv.rendered_text, rv.rendered_s3_key from resume_version rv
           join resume r on r.id = rv.resume_id
           where rv.resume_id = $1 and rv.version = $2 and r.candidate_id = $3
             and rv.approved_at is not null""",
        resume_uuid,
        version,
        candidate_id,
    )
    if not row:
        raise ApiError(404, "resume-version-not-found", "No approved version to export")
    if row["rendered_s3_key"]:
        try:
            obj = await get_storage().get(row["rendered_s3_key"])
            return obj.data
        except FileNotFoundError:
            pass
    return render_resume_pdf(row["rendered_text"] or "")


async def get_original(candidate_id: str, resume_id: str) -> tuple[bytes, str, str]:
    try:
        resume_uuid = uuid.UUID(str(resume_id))
    except ValueError as exc:
        raise ApiError(422, "invalid-resume_id", "resume_id is not a valid id") from exc
    row = await db.fetchrow(
        """select s3_key, filename, mime, text_content from resume
           where id = $1 and candidate_id = $2""",
        resume_uuid,
        candidate_id,
    )
    if not row:
        raise ApiError(404, "resume-not-found", "Resume not found")
    if row["s3_key"] and row["s3_key"] != "inline/demo":
        try:
            obj = await get_storage().get(row["s3_key"])
            return obj.data, obj.content_type, row["filename"] or "resume"
        except FileNotFoundError:
            pass
    return (
        (row["text_content"] or "").encode(),
        "text/plain; charset=utf-8",
        row["filename"] or "resume.txt",
    )
