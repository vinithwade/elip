"""Browser + OAuth smoke test against a running Vela server.

    BASE_URL=http://127.0.0.1:8012 python scripts/web_smoke.py

It drives the real server-rendered surfaces with cookies and CSRF, then completes the
OAuth 2.0 authorization-code + PKCE flow a remote MCP client would use, and calls MCP with
the resulting access token. No database access is needed.

Assumes ENV=dev so the fixed DEV_OTP_CODE (default 000000) is accepted.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets
import sys
import time
import urllib.parse

import httpx

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8012")
EMAIL = os.environ.get("SMOKE_CANDIDATE_EMAIL", "asha@example.com")
ADMIN_EMAIL = os.environ.get("SMOKE_ADMIN_EMAIL", "admin@vela.local")
DEV_CODE = os.environ.get("DEV_OTP_CODE", "000000")
REDIRECT_URI = "http://localhost:33418/callback"

ok = 0
failed = 0
CSRF = re.compile(r'name="csrf_token"\s+value="([^"]+)"')


def check(name: str, condition: bool, detail: str = "") -> None:
    global ok, failed
    if condition:
        ok += 1
        print(f"PASS  {name}")
    else:
        failed += 1
        print(f"FAIL  {name} {detail[:200]}")


def csrf(html: str) -> str:
    match = CSRF.search(html)
    return match.group(1) if match else ""


with httpx.Client(base_url=BASE, timeout=30, follow_redirects=False) as c:
    # ---------------------------------------------------------------- public pages
    r = c.get("/")
    check("landing renders", r.status_code == 200 and "Vela" in r.text)
    check("landing sets anon csrf cookie", "vela_csrf" in c.cookies)

    r = c.get("/privacy")
    check("privacy page", r.status_code == 200 and "What we collect" in r.text)
    r = c.get("/terms")
    check("terms page", r.status_code == 200 and "Candidates" in r.text)

    r = c.get("/app")
    check(
        "protected page redirects to login",
        r.status_code == 303 and r.headers.get("location", "").startswith("/login"),
        r.headers.get("location", ""),
    )

    # --------------------------------------------------------------- email login
    r = c.get("/login")
    token = csrf(r.text)
    check("login page", r.status_code == 200 and "one-time code" in r.text and bool(token))

    r = c.post(
        "/login",
        data={"email": EMAIL, "audience": "candidate", "next": "", "csrf_token": token},
    )
    location = r.headers.get("location", "")
    check("login posts and redirects", r.status_code == 303 and location.startswith("/login/verify"))

    r = c.get(location)
    token = csrf(r.text)
    check("verify page", r.status_code == 200 and "code" in r.text.lower() and bool(token))

    r = c.post(
        "/login/verify",
        data={"email": EMAIL, "audience": "candidate", "code": DEV_CODE, "csrf_token": token},
    )
    check(
        "verify sets a session",
        r.status_code == 303 and "vela_session" in c.cookies,
        r.headers.get("location", ""),
    )

    # ------------------------------------------------------------- candidate pages
    for path, marker in [
        ("/app", "Your matches"),
        ("/app/profile", "What we heard"),
        ("/app/preferences", "Only preferences you explicitly confirm"),
        ("/app/resume", "Tailored versions"),
        ("/app/introductions", "Introductions"),
        ("/app/applications", "Applications"),
        ("/app/settings", "Connected apps"),
    ]:
        r = c.get(path)
        check(f"page {path}", r.status_code == 200 and marker in r.text, f"status={r.status_code}")

    r = c.get("/app/profile")
    token = csrf(r.text)
    r = c.post(
        "/app/profile/confirm",
        data={
            "csrf_token": token,
            "name": "Asha Rao",
            "headline": "Backend engineer",
            "location_text": "Pune, IN",
            "summary": "Backend engineer focused on Python APIs and Postgres.",
            "titles": "Backend Engineer\nSenior Backend Engineer",
            "skills": "Python\nPostgres\nFastAPI",
        },
    )
    check("candidate confirms parsed profile", r.status_code == 303, r.text[:160])
    r = c.get("/app/profile")
    check("confirmed profile is marked", r.status_code == 200 and "confirmed" in r.text.lower())
    r = c.get("/app")
    check("confirmed profile no longer needs review", "Check what we heard" not in r.text)

    r = c.get("/app/settings")
    settings_csrf = csrf(r.text)
    check("settings exposes a csrf token", bool(settings_csrf))

    # ------------------------------------------------------------------- oauth
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )
    r = c.post(
        "/oauth/register",
        json={"client_name": "Smoke MCP", "redirect_uris": [REDIRECT_URI]},
    )
    client = r.json() if r.status_code == 201 else {}
    client_id = client.get("client_id", "")
    check("dynamic client registration", r.status_code == 201 and bool(client_id), r.text)

    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "scope": "jobs:read profile:read",
        "state": "smoke-state",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    r = c.get("/oauth/authorize", params=params)
    consent_csrf = csrf(r.text)
    check(
        "consent page asks the candidate",
        r.status_code == 200 and "Smoke MCP" in r.text and bool(consent_csrf),
        f"status={r.status_code}",
    )

    r = c.post(
        "/oauth/authorize",
        data={**params, "csrf_token": consent_csrf, "decision": "allow"},
    )
    location = r.headers.get("location", "")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)
    code = (query.get("code") or [""])[0]
    check(
        "authorize redirects with code and state",
        r.status_code == 303
        and location.startswith(REDIRECT_URI)
        and bool(code)
        and query.get("state") == ["smoke-state"],
        location,
    )

    r = c.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": verifier,
        },
    )
    tokens = r.json() if r.status_code == 200 else {}
    access = tokens.get("access_token", "")
    refresh = tokens.get("refresh_token", "")
    check(
        "token exchange returns scoped tokens",
        r.status_code == 200
        and bool(access)
        and bool(refresh)
        and tokens.get("scope") == "jobs:read profile:read",
        r.text,
    )

    r = c.post(
        "/mcp",
        headers={"Authorization": f"Bearer {access}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
    )
    check(
        "MCP accepts the OAuth token",
        r.status_code == 200 and r.json()["result"]["serverInfo"]["name"] == "vela-jobs",
        r.text,
    )

    r = c.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id},
    )
    check("refresh token rotates", r.status_code == 200 and bool(r.json().get("access_token")), r.text)

    r = c.get("/app/settings")
    check("connected app appears in settings", "Smoke MCP" in r.text)

    # The exact scope granted is not re-prompted: a second authorize returns a code directly.
    r = c.get("/oauth/authorize", params=params)
    check(
        "consent is remembered for the same scopes",
        r.status_code == 303 and r.headers.get("location", "").startswith(REDIRECT_URI),
        r.headers.get("location", ""),
    )

    # ------------------------------------------------------------- company web
    run_id = str(time.time_ns())
    org_email = f"hiring-{run_id}@smoke.test"
    r = c.post(
        "/v1/orgs",
        json={"name": f"Web Smoke {run_id}", "domain": f"web-{run_id}.test", "email": org_email},
    )
    org = r.json() if r.status_code == 201 else {}
    org_id = org.get("org_id", "")
    org_token = org.get("access_token", "")
    check("company signup (dev)", r.status_code == 201 and bool(org_token), r.text[:150])

    oh = {"Authorization": f"Bearer {org_token}"}
    r = c.post(
        f"/v1/orgs/{org_id}/requisitions",
        headers=oh,
        json={
            "title": "Staff Backend Engineer",
            "raw_text": (
                "We need a staff backend engineer with python, postgres and redis. "
                "Remote in India. 40 LPA."
            ),
            "location": "Remote (India)",
        },
    )
    req_id = r.json().get("requisition_id", "") if r.status_code == 201 else ""
    check("company creates requisition via API", r.status_code == 201 and bool(req_id), r.text[:200])

    r = c.post(f"/v1/orgs/{org_id}/requisitions/{req_id}/shortlist", headers=oh)
    items = r.json().get("items", []) if r.status_code == 202 else []
    shortlisted = items[0]["candidate_id"] if items else ""
    check("company shortlist via API", r.status_code == 202 and bool(shortlisted), r.text[:200])

    with httpx.Client(base_url=BASE, timeout=30, follow_redirects=False) as oc:
        r = oc.get("/login?audience=org")
        token = csrf(r.text)
        r = oc.post(
            "/login",
            data={"email": org_email, "audience": "org", "next": "", "csrf_token": token},
        )
        location = r.headers.get("location", "")
        r = oc.get(location)
        token = csrf(r.text)
        r = oc.post(
            "/login/verify",
            data={"email": org_email, "audience": "org", "code": DEV_CODE, "csrf_token": token},
        )
        check(
            "company web login",
            r.status_code == 303 and "vela_session" in oc.cookies,
            r.headers.get("location", ""),
        )

        r = oc.get("/company")
        check("company home", r.status_code == 200 and "New requisition" in r.text)
        r = oc.get(f"/company/requisitions/{req_id}")
        token = csrf(r.text)
        check(
            "company requisition page",
            r.status_code == 200 and "Staff Backend Engineer" in r.text and bool(token),
            f"status={r.status_code}",
        )

        r = oc.post(
            f"/company/requisitions/{req_id}/introductions",
            data={"csrf_token": token, "candidate_id": shortlisted},
        )
        check("company requests introduction via web", r.status_code == 303, r.text[:120])

        r = c.get("/app/introductions")
        match = re.search(r"/app/introductions/([0-9a-f-]{36})/respond", r.text)
        candidate_intro = match.group(1) if match else ""
        token = csrf(r.text)
        r = c.post(
            f"/app/introductions/{candidate_intro}/respond",
            data={"csrf_token": token, "accept": "1"},
        )
        check("candidate accepts introduction via web", r.status_code == 303, r.text[:120])

        r = oc.get("/company/introductions")
        match = re.search(r"/company/introductions/([0-9a-f-]{36})/hired", r.text)
        company_intro = match.group(1) if match else ""
        check(
            "company sees released contact",
            r.status_code == 200 and EMAIL in r.text and bool(company_intro),
            f"status={r.status_code}",
        )
        token = csrf(r.text)
        r = oc.post(
            f"/company/introductions/{company_intro}/outcome",
            data={"csrf_token": token, "outcome": "interview", "note": "onsite scheduled"},
        )
        check("company records an outcome", r.status_code == 303, r.text[:120])

        r = oc.get("/company/analytics")
        check(
            "company outcome analytics",
            r.status_code == 200 and "Hiring outcomes" in r.text and "Interviews" in r.text,
            f"status={r.status_code}",
        )

        r = oc.post(
            f"/company/introductions/{company_intro}/hired",
            data={"csrf_token": token, "base_salary": "3000000", "currency": "INR"},
        )
        check("company reports a hire via web", r.status_code == 303, r.text[:120])

        r = oc.get("/company/invoices")
        match = re.search(r"/company/invoices/([0-9a-f-]{36})/pdf", r.text)
        invoice_id = match.group(1) if match else ""
        token = csrf(r.text)
        check(
            "invoice appears after hire",
            r.status_code == 200 and bool(invoice_id) and "INR" in r.text,
            f"status={r.status_code}",
        )

        r = oc.get(f"/company/invoices/{invoice_id}/pdf")
        check(
            "invoice PDF downloads",
            r.status_code == 200 and r.content[:4] == b"%PDF",
            f"status={r.status_code}",
        )

        r = oc.post(f"/company/invoices/{invoice_id}/pay", data={"csrf_token": token})
        hosted = r.headers.get("location", "")
        check(
            "pay redirects to fake billing",
            r.status_code == 303 and "/billing/fake/" in hosted,
            hosted,
        )
        r = oc.get(hosted)
        match = re.search(r'name="sig"\s+value="([^"]+)"', r.text)
        sig = match.group(1) if match else ""
        check(
            "fake billing page",
            r.status_code == 200 and "fake billing" in r.text.lower() and bool(sig),
            f"status={r.status_code}",
        )
        r = oc.post(f"/billing/fake/{invoice_id}", data={"sig": sig})
        check("fake payment completes", r.status_code == 303, r.text[:120])
        r = oc.get("/company/invoices")
        check("invoice is paid", "paid" in r.text)
        token = csrf(r.text)
        r = oc.post(f"/company/invoices/{invoice_id}/refund", data={"csrf_token": token})
        check("refund via web", r.status_code == 303, r.text[:120])
        r = oc.get("/company/invoices")
        check("invoice is refunded", "refunded" in r.text)

        r = oc.get("/company/settings")
        check("company settings", r.status_code == 200 and "Delivery" in r.text)

    # ---------------------------------------------------------------- admin web
    with httpx.Client(base_url=BASE, timeout=30, follow_redirects=False) as ac:
        r = ac.get("/login?audience=admin")
        token = csrf(r.text)
        r = ac.post(
            "/login",
            data={"email": ADMIN_EMAIL, "audience": "admin", "next": "", "csrf_token": token},
        )
        location = r.headers.get("location", "")
        r = ac.get(location)
        token = csrf(r.text)
        r = ac.post(
            "/login/verify",
            data={"email": ADMIN_EMAIL, "audience": "admin", "code": DEV_CODE, "csrf_token": token},
        )
        check(
            "admin web login",
            r.status_code == 303 and "vela_session" in ac.cookies,
            r.headers.get("location", ""),
        )
        for path, marker in [
            ("/admin", "Operations"),
            ("/admin/sources", "Sources"),
            ("/admin/jobs", "Jobs"),
            ("/admin/companies", "Create a company"),
            ("/admin/queue", "Queue"),
            ("/admin/audit", "Audit log"),
        ]:
            r = ac.get(path)
            check(f"admin page {path}", r.status_code == 200 and marker in r.text)

        admin_run = str(time.time_ns())
        r = ac.get("/admin/companies")
        token = csrf(r.text)
        r = ac.post(
            "/admin/companies",
            data={"csrf_token": token, "name": f"Smoke Co {admin_run}", "domain": "smoke.test"},
        )
        check("admin creates a company", r.status_code == 303, r.text[:120])

        r = ac.get("/admin/companies")
        token = csrf(r.text)
        match = re.search(r"/admin/companies/([0-9a-f-]{36})/invites", r.text)
        admin_org = match.group(1) if match else ""
        invite_email = f"owner-{admin_run}@smoke.test"
        r = ac.post(
            f"/admin/companies/{admin_org}/invites",
            data={"csrf_token": token, "email": invite_email, "role": "owner", "ttl_days": "7"},
        )
        match = re.search(r'value="([^"]*/company/join\?token=[^"]+)"', r.text)
        invite_url = match.group(1) if match else ""
        check(
            "admin invites a company owner",
            r.status_code == 200 and "Invite created" in r.text and bool(invite_url),
            f"status={r.status_code}",
        )

        r = ac.get("/admin/audit")
        check(
            "audit log records the invite",
            r.status_code == 200 and "org_invited" in r.text,
            f"status={r.status_code}",
        )

        r = ac.get("/admin/sources")
        token = csrf(r.text)
        r = ac.post(
            "/admin/sources",
            data={
                "csrf_token": token,
                "name": f"Smoke Source {admin_run}",
                "kind": "manual",
                "config": "{}",
                "ttl_hours": "72",
                "interval_hours": "24",
                "active": "1",
            },
        )
        check("admin creates a source", r.status_code == 303, r.text[:120])

        r = ac.get("/admin/sources")
        token = csrf(r.text)
        match = re.search(
            rf"Smoke Source {admin_run}.*?/admin/sources/([0-9a-f-]{{36}})/pause", r.text, re.S
        )
        smoke_source = match.group(1) if match else ""
        r = ac.post(f"/admin/sources/{smoke_source}/pause", data={"csrf_token": token})
        check("admin pauses a source", r.status_code == 303 and bool(smoke_source), r.text[:120])
        r = ac.get("/admin/sources")
        token = csrf(r.text)
        r = ac.post(f"/admin/sources/{smoke_source}/resume", data={"csrf_token": token})
        check("admin resumes a source", r.status_code == 303, r.text[:120])

    # An invited owner can reach the join page before they have an account.
    with httpx.Client(base_url=BASE, timeout=30, follow_redirects=False) as jc:
        r = jc.get(invite_url)
        check(
            "company invite landing page",
            r.status_code == 200 and "Email me a sign-in code" in r.text,
            f"status={r.status_code}",
        )
        token = csrf(r.text)
        r = jc.post(
            "/login",
            data={
                "email": invite_email,
                "audience": "org",
                "next": "/company",
                "csrf_token": token,
            },
        )
        r = jc.get(r.headers.get("location", "/login"))
        token = csrf(r.text)
        r = jc.post(
            "/login/verify",
            data={"email": invite_email, "audience": "org", "code": DEV_CODE, "csrf_token": token},
        )
        check(
            "invited owner signs in and is provisioned",
            r.status_code == 303 and "vela_session" in jc.cookies,
            r.headers.get("location", ""),
        )
        r = jc.get("/company")
        check(
            "invited owner lands in their company",
            r.status_code == 200 and "New requisition" in r.text,
            f"status={r.status_code}",
        )

    r = c.get(f"/v1/auth/dev-token?email={urllib.parse.quote(ADMIN_EMAIL)}&audience=admin")
    admin_token = r.json().get("access_token", "") if r.status_code == 200 else ""
    r = c.get("/v1/admin/sources", headers={"Authorization": f"Bearer {admin_token}"})
    check(
        "admin bearer token works",
        r.status_code == 200 and "items" in r.json(),
        r.text[:150],
    )

    # The authorize endpoint must not act as an open redirect for an unknown client.
    r = c.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": "00000000-0000-0000-0000-000000000000",
            "redirect_uri": "https://evil.example/callback",
            "state": "x",
            "code_challenge": "a" * 43,
            "code_challenge_method": "S256",
        },
    )
    check(
        "oauth rejects unregistered clients without redirecting",
        r.status_code == 400 and "location" not in r.headers,
        f"status={r.status_code} location={r.headers.get('location', '')}",
    )

    # ---------------------------------------------------------------- revocation
    r = c.post(f"/app/settings/oauth/{client_id}/revoke", data={"csrf_token": settings_csrf})
    check("revoke connected app", r.status_code == 303, r.text[:120])

    r = c.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id},
    )
    check("revoked refresh token is rejected", r.status_code == 400, r.text[:120])

    # -------------------------------------------------------------------- logout
    r = c.get("/app")
    token = csrf(r.text)
    r = c.post("/logout", data={"csrf_token": token})
    check("logout clears the session", r.status_code == 303 and "vela_session" not in c.cookies)

    r = c.get("/app")
    check("signed-out page redirects", r.status_code == 303)

    # --------------------------------------------------------------- metadata
    r = c.get("/.well-known/oauth-authorization-server")
    meta = r.json() if r.status_code == 200 else {}
    check(
        "authorization-server metadata",
        r.status_code == 200
        and meta.get("issuer")
        and "S256" in meta.get("code_challenge_methods_supported", []),
        r.text,
    )
    r = c.get("/.well-known/oauth-protected-resource")
    check(
        "protected-resource metadata",
        r.status_code == 200 and r.json().get("resource", "").endswith("/mcp"),
        r.text,
    )

print(f"\n{ok} passed, {failed} failed")
sys.exit(1 if failed else 0)
