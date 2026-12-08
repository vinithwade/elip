"""Signed file downloads for local storage.

Production uses S3 presigned URLs and never hits this route. Local storage keeps the demo
credential-free while still avoiding "anyone with the URL forever" access: the URL carries
an expiry and an HMAC over the key.
"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response

from ..errors import ApiError
from ..storage import get_storage, verify_signature

router = APIRouter(prefix="/v1/files", tags=["files"])


@router.get("/{key:path}")
async def download(
    key: str,
    request: Request,
    e: int = Query(..., description="Unix expiry"),
    s: str = Query(..., description="HMAC signature"),
    filename: str | None = Query(default=None),
) -> Response:
    if not verify_signature(key, e, s):
        raise ApiError(403, "file-signature", "This download link is invalid or expired")
    try:
        obj = await get_storage().get(key)
    except (FileNotFoundError, ValueError) as exc:
        raise ApiError(404, "file-not-found", "File not found") from exc
    headers = {"Cache-Control": "private, max-age=0, no-store"}
    if filename:
        safe = filename.replace('"', "").replace("\n", "")[:120]
        headers["Content-Disposition"] = f'attachment; filename="{safe}"'
    return Response(obj.data, media_type=obj.content_type, headers=headers)
