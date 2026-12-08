"""RFC 7807 problem+json errors. One exception type, one handler."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .observability import log


class ApiError(Exception):
    def __init__(
        self,
        status: int,
        slug: str,
        detail: str,
        *,
        title: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        self.status = status
        self.slug = slug
        self.detail = detail
        self.title = title or slug.replace("-", " ").capitalize()
        self.extra = extra or {}
        super().__init__(detail)


def _wants_html(request: Request) -> bool:
    if request.url.path.startswith(("/v1/", "/mcp", "/.well-known/", "/oauth/", "/webhooks/")):
        return False
    accept = request.headers.get("accept") or ""
    return "text/html" in accept


def _html_page(title: str, detail: str, status: int) -> HTMLResponse:
    body = (
        "<!doctype html><html lang=en><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>{title} · Vela</title>"
        "<style>body{font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;"
        "background:#fbfaf5;color:#17201b;max-width:34rem;margin:12vh auto;padding:1.2rem;line-height:1.55}"
        "a{color:#0f6b4f}</style>"
        f"<h1>{title}</h1><p>{detail}</p><p><a href='/'>Go home</a></p></html>"
    )
    return HTMLResponse(body, status_code=status)


def install(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _handler(request: Request, exc: ApiError) -> JSONResponse | HTMLResponse:
        if _wants_html(request):
            return _html_page(exc.title, exc.detail, exc.status)
        body = {
            "type": f"https://vela.example/problems/{exc.slug}",
            "title": exc.title,
            "status": exc.status,
            "detail": exc.detail,
            **exc.extra,
        }
        return JSONResponse(body, status_code=exc.status, media_type="application/problem+json")

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse | HTMLResponse:
        log().error(
            "unhandled_error",
            path=request.url.path,
            error=f"{type(exc).__name__}: {exc}",
            exc_info=True,
        )
        if _wants_html(request):
            return _html_page(
                "Something went wrong",
                "That request failed. Try again, and contact support if it keeps happening.",
                500,
            )
        return JSONResponse(
            {
                "type": "https://vela.example/problems/internal",
                "title": "Internal error",
                "status": 500,
                "detail": "Something went wrong.",
            },
            status_code=500,
            media_type="application/problem+json",
        )
