"""Digest email text. Deliberately plain: the product is the reasons, not the template."""

from __future__ import annotations

from typing import Any

from ..config import settings


def render_digest(payload: dict[str, Any]) -> tuple[str, str]:
    matches = payload.get("matches") or []
    name = (payload.get("name") or "there").split()[0]
    if not matches:
        return "No matches today", "Nothing cleared the bar today. That happens."

    lines = [f"Hi {name},", "", f"{len(matches)} role{'s' if len(matches) != 1 else ''} worth a look:", ""]
    for match in matches:
        reason = match.get("reason") or {}
        lines.append(f"{match['title']} — {match.get('company') or 'Company'}")
        if match.get("location"):
            lines.append(f"  {match['location']}")
        for item in (reason.get("fit") or [])[:2]:
            lines.append(f"  + {item['text']}")
        for item in (reason.get("gaps") or [])[:1]:
            lines.append(f"  - {item['text']}")
        for item in (reason.get("verify") or [])[:2]:
            lines.append(f"  ? {item}")
        lines.append(f"  Open: {settings.app_base_url}/app/jobs/{match['job_id']}")
        lines.append("")

    lines.append("Nothing was sent to any company. You approve every application.")
    lines.append(f"Manage your digest: {settings.app_base_url}/app/settings")
    return f"{len(matches)} role{'s' if len(matches) != 1 else ''} matched what you asked for", "\n".join(lines)
