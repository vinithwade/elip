"""Server-rendered HTML.

One language, one deployable. The browser gets HTML with progressive enhancement; the JSON
API remains the contract for MCP clients and integrations. Both call the same service
functions, so a consent rule cannot drift between surfaces.

Templates are autoescaped. `|safe` is used only for pre-rendered JSON blocks built by the
application, never for user text.
"""

from __future__ import annotations

import hmac
import json
import secrets
import urllib.parse
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from ..config import settings
from ..session import csrf_token, safe_next, session_actor

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATE_DIR))


def _dt(value: Any, fmt: str = "%d %b %Y") -> str:
    if value is None:
        return "—"
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    if isinstance(value, (datetime, date)):
        return value.strftime(fmt)
    return str(value)


def _money(value: Any, currency: str = "USD") -> str:
    if value is None:
        return "—"
    try:
        return f"{currency} {Decimal(str(value)):,.2f}"
    except (TypeError, ValueError):
        return f"{currency} {value}"


def _initials(name: str | None) -> str:
    parts = [p for p in (name or "").split() if p]
    return "".join(p[0].upper() for p in parts[:2]) or "?"


def _json(value: Any) -> str:
    return json.dumps(value, indent=2, default=str)


def _query(d: dict[str, Any]) -> str:
    return urllib.parse.urlencode({k: v for k, v in d.items() if v not in (None, "")})


templates.env.filters["dt"] = _dt
templates.env.filters["money"] = _money
templates.env.filters["initials"] = _initials
templates.env.filters["prettyjson"] = _json
templates.env.filters["query"] = _query


def render(
    request: Request,
    name: str,
    context: dict[str, Any] | None = None,
    *,
    status_code: int = 200,
) -> HTMLResponse:
    actor = session_actor(request)
    anon_csrf = request.cookies.get("vela_csrf") or secrets.token_urlsafe(24)
    data: dict[str, Any] = {
        "request": request,
        "actor": actor,
        "csrf": csrf_token(actor),
        "anon_csrf": anon_csrf,
        "settings": settings,
        "current_path": request.url.path,
        "flash": request.query_params.get("ok") or request.query_params.get("error"),
        "flash_kind": "ok" if request.query_params.get("ok") else "error",
        "now": datetime.now(UTC),
    }
    data.update(context or {})
    response = templates.TemplateResponse(request, name, data, status_code=status_code)
    if not request.cookies.get("vela_csrf"):
        response.set_cookie(
            "vela_csrf",
            anon_csrf,
            httponly=True,
            secure=settings.cookie_is_secure,
            samesite="lax",
            max_age=3600,
            path="/",
        )
    return response


def verify_anon_csrf(request: Request, token: str | None) -> None:
    """Double-submit cookie for forms rendered before a session exists (login)."""
    cookie = request.cookies.get("vela_csrf") or ""
    if not cookie or not token or not hmac.compare_digest(cookie, token):
        from ..errors import ApiError

        raise ApiError(403, "csrf", "This form expired. Refresh the page and try again.")


def redirect(path: str, *, ok: str | None = None, error: str | None = None) -> RedirectResponse:
    """Post/redirect/get with a one-line status message."""
    if ok:
        sep = "&" if "?" in path else "?"
        path = f"{path}{sep}{urllib.parse.urlencode({'ok': ok})}"
    if error:
        sep = "&" if "?" in path else "?"
        path = f"{path}{sep}{urllib.parse.urlencode({'error': error})}"
    return RedirectResponse(path, status_code=303)


def login_redirect(request: Request) -> RedirectResponse:
    target = safe_next(str(request.url.path) + (f"?{request.url.query}" if request.url.query else ""))
    return RedirectResponse(f"/login?next={urllib.parse.quote(target)}", status_code=303)


def require_candidate_page(request: Request) -> dict[str, Any] | RedirectResponse:
    actor = session_actor(request)
    if not actor:
        return login_redirect(request)
    if actor.get("typ") != "candidate":
        return redirect("/company", error="Sign in with a candidate account.")
    return actor


def require_org_page(request: Request) -> dict[str, Any] | RedirectResponse:
    actor = session_actor(request)
    if not actor:
        return login_redirect(request)
    if actor.get("typ") != "org_user":
        return redirect("/app", error="Sign in with a company account.")
    return actor


def require_admin_page(request: Request) -> dict[str, Any] | RedirectResponse:
    actor = session_actor(request)
    if not actor:
        return login_redirect(request)
    if actor.get("typ") != "admin":
        return redirect("/app", error="Sign in with an operator account.")
    return actor
