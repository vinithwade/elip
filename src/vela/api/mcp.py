"""Minimal MCP server (JSON-RPC 2.0 over HTTP).

Tools are read-only with respect to the outside world: an agent can search jobs, read a
job, read/update the user's own preferences and resume, and preview tailoring. It cannot
apply, contact a company, or delete anything. That boundary is the product's trust
position, not a technical limitation.

Production transport is Streamable HTTP with OAuth 2.0 resource metadata; this endpoint
accepts the same bearer tokens as the REST API and is mounted at /mcp.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from .. import db
from ..errors import ApiError
from ..ids import parse_uuid
from ..matching.reasons import profile_context
from ..matching.tailor import propose_ops
from ..security import require_candidate, require_scope

router = APIRouter(tags=["mcp"])

SERVER_INFO = {"name": "vela-jobs", "version": "0.1.0"}

TOOLS = [
    {
        "name": "search_jobs",
        "description": "Search live job postings. Returns compact job records.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_job",
        "description": "Read one job posting by id.",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
        },
    },
    {
        "name": "get_preferences",
        "description": "Read the user's stated job preferences, with provenance.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "update_preferences",
        "description": "Add an explicit preference for the user. Never inferred from context.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string"},
                "value": {"type": "object"},
                "is_hard": {"type": "boolean"},
            },
            "required": ["kind", "value"],
        },
    },
    {
        "name": "get_resume",
        "description": "Read the user's base resume text (truncated) and latest version.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "tailor_resume",
        "description": "Preview resume edits for a job. Returns operations; does not apply or send.",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
        },
    },
    {
        "name": "export_resume_pdf",
        "description": "Get a download URL for an approved resume version.",
        "inputSchema": {
            "type": "object",
            "properties": {"resume_id": {"type": "string"}, "version": {"type": "integer"}},
            "required": ["resume_id", "version"],
        },
    },
]

FORBIDDEN_TOOLS = {
    "apply",
    "apply_to_job",
    "contact_company",
    "send_email",
    "delete_profile",
    "submit_application",
}


class RpcRequest(BaseModel):
    jsonrpc: str = "2.0"
    id: Any = None
    method: str
    params: dict[str, Any] = {}


def _ok(rpc_id: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": rpc_id, "result": result}


def _err(rpc_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}}


async def _search_jobs(args: dict) -> dict:
    query = str(args.get("query") or "").strip()
    limit = max(1, min(int(args.get("limit", 10)), 20))
    rows = await db.fetch(
        """select j.id, j.title, j.location_text, j.remote, j.comp_min, j.comp_max,
                  j.currency, j.canonical_url, coalesce(c.name, 'Unknown') as company
           from job j left join company c on c.id = j.company_id
           where j.status = 'active'
             and (j.search @@ websearch_to_tsquery('english', $1)
                  or j.title ilike '%' || $1 || '%')
           order by j.last_seen_at desc limit $2""",
        query,
        limit,
    )
    return {
        "items": [
            {
                "job_id": str(r["id"]),
                "title": r["title"],
                "company": r["company"],
                "location": r["location_text"],
                "remote": r["remote"],
                "comp": {"min": r["comp_min"], "max": r["comp_max"], "currency": r["currency"]},
                "url": r["canonical_url"],
            }
            for r in rows
        ]
    }


async def _call_tool(name: str, args: dict, actor: dict) -> dict:
    if name in FORBIDDEN_TOOLS:
        raise ApiError(403, "tool-forbidden", "This tool is intentionally not available to agents")
    cid = actor["sub"]

    if name == "search_jobs":
        return await _search_jobs(args)

    if name == "get_job":
        row = await db.fetchrow(
            """select j.title, j.description, j.location_text, j.remote, j.comp_min, j.comp_max,
                      j.currency, j.skills, j.canonical_url, coalesce(c.name,'Unknown') as company
               from job j left join company c on c.id = j.company_id
               where j.id = $1 and j.status = 'active'""",
            parse_uuid(str(args.get("job_id")), "job_id"),
        )
        if not row:
            raise ApiError(404, "job-not-found", "Job not found or expired")
        return {**{k: row[k] for k in row.keys()}, "id": str(args["job_id"])}

    if name == "get_preferences":
        rows = await db.fetch(
            """select kind, value, source, confidence, is_hard, confirmed_at
               from preference where candidate_id = $1 and revoked_at is null""",
            cid,
        )
        return {"items": [dict(r) for r in rows]}

    if name == "update_preferences":
        require_scope(actor, "profile:write")
        row = await db.fetchrow(
            """insert into preference (candidate_id, kind, value, source, confidence, is_hard, confirmed_at)
               values ($1, $2, $3, 'manual', 1.0, $4, case when $4 then now() else null end)
               returning id, kind, value, is_hard""",
            cid,
            str(args.get("kind")),
            args.get("value") or {},
            bool(args.get("is_hard", False)),
        )
        return {**dict(row), "id": str(row["id"])}

    if name == "get_resume":
        row = await db.fetchrow(
            """select id, text_content from resume where candidate_id = $1
               order by created_at desc limit 1""",
            cid,
        )
        if not row:
            return {"resume": None, "note": "No resume uploaded yet."}
        version = await db.fetchval(
            "select coalesce(max(version), 0) from resume_version where resume_id = $1", row["id"]
        )
        return {
            "resume_id": str(row["id"]),
            "latest_version": version,
            "text": (row["text_content"] or "")[:4000],
        }

    if name == "tailor_resume":
        row = await db.fetchrow(
            "select id, text_content from resume where candidate_id = $1 order by created_at desc limit 1",
            cid,
        )
        if not row:
            raise ApiError(404, "resume-missing", "Upload a resume first")
        job = await db.fetchrow(
            "select title, description, canonical_url from job where id = $1 and status = 'active'",
            parse_uuid(str(args.get("job_id")), "job_id"),
        )
        if not job:
            raise ApiError(404, "job-not-found", "Job not found or expired")
        valid, dropped, _ = await propose_ops(
            base_resume_text=row["text_content"] or "",
            job={"title": job["title"], "description": job["description"], "company_name": ""},
        )
        return {
            "ops": valid,
            "dropped": dropped,
            "note": "Preview only. Nothing is applied or sent; the user must approve.",
        }

    if name == "export_resume_pdf":
        require_scope(actor, "resume:write")
        resume_id = str(parse_uuid(str(args.get("resume_id")), "resume_id"))
        version = int(args.get("version", 0))
        approved = await db.fetchval(
            """select 1 from resume_version rv join resume r on r.id = rv.resume_id
               where rv.resume_id = $1 and rv.version = $2 and r.candidate_id = $3
                 and rv.approved_at is not null""",
            resume_id,
            version,
            cid,
        )
        if not approved:
            raise ApiError(404, "resume-version-not-found", "No approved version")
        from ..config import settings

        return {
            "url": f"{settings.public_base_url}/v1/me/resume/{resume_id}/versions/{version}/pdf",
            "note": "Requires the user's own authentication to download.",
        }

    raise ApiError(404, "tool-not-found", f"Unknown tool {name!r}")


@router.post("/mcp")
async def mcp(body: RpcRequest, actor: dict = Depends(require_candidate)) -> dict:
    if body.method == "initialize":
        return _ok(
            body.id,
            {
                "protocolVersion": "2024-11-05",
                "serverInfo": SERVER_INFO,
                "capabilities": {"tools": {}},
            },
        )
    if body.method == "notifications/initialized":
        return _ok(body.id, {})
    if body.method == "ping":
        return _ok(body.id, {})
    if body.method == "tools/list":
        return _ok(body.id, {"tools": TOOLS})
    if body.method == "tools/call":
        name = str(body.params.get("name") or "")
        args = body.params.get("arguments") or {}
        try:
            result = await _call_tool(name, args, actor)
        except ApiError as exc:
            return _err(body.id, -32000, f"{exc.slug}: {exc.detail}")
        return _ok(body.id, {"content": [{"type": "text", "text": str(result)}], "structuredContent": result})
    return _err(body.id, -32601, f"Method not found: {body.method}")


@router.get("/.well-known/mcp/server-card.json")
async def server_card() -> dict:
    return {
        "serverInfo": SERVER_INFO,
        "transport": {"type": "streamable-http", "url": "/mcp"},
        "authentication": {"type": "oauth2", "scopes": ["jobs:read", "profile:read", "profile:write", "resume:write"]},
        "tools": [t["name"] for t in TOOLS],
        "cannot": sorted(FORBIDDEN_TOOLS),
    }


# Silence "unused import" while keeping the profile helper available for future tools.
_ = profile_context
