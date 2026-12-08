"""End-to-end smoke test against a running API.

    make seed
    make run            # in another terminal
    make smoke

Assumes a freshly seeded database and ENV=dev. Prints one PASS/FAIL line per step.
Set BASE_URL (or SMOKE_URL via make) to point somewhere else.
"""

from __future__ import annotations

import json
import os
import sys
import time

import httpx

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000")
CANDIDATE_EMAIL = os.environ.get("SMOKE_CANDIDATE_EMAIL", "asha@example.com")
RUN_ID = str(time.time_ns())
ok = 0
failed = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global ok, failed
    if condition:
        ok += 1
        print(f"PASS  {name} {detail}")
    else:
        failed += 1
        print(f"FAIL  {name} {detail}")


with httpx.Client(base_url=BASE, timeout=30) as c:
    # ---------------------------------------------------------------- candidate
    r = c.get("/v1/auth/dev-token", params={"email": CANDIDATE_EMAIL})
    check("dev token", r.status_code == 200, r.text[:120])
    cand = r.json()
    ctok = cand["access_token"]
    ch = {"Authorization": f"Bearer {ctok}"}

    r = c.get("/v1/me", headers=ch)
    check("get me", r.status_code == 200 and r.json()["email"] == CANDIDATE_EMAIL)

    r = c.get("/v1/me/matches", headers=ch)
    matches = r.json().get("items", [])
    check("daily matches", r.status_code == 200 and len(matches) >= 1, f"count={len(matches)}")
    if matches:
        check(
            "citations present",
            bool(matches[0]["reason"]["fit"]),
            json.dumps(matches[0]["reason"]["fit"][0]),
        )
        r = c.post(
            f"/v1/me/matches/{matches[0]['match_id']}/feedback",
            headers=ch,
            json={"feedback": "interesting"},
        )
        check("feedback", r.status_code == 204)

    r = c.get("/v1/me/preferences", headers=ch)
    check("preferences", r.status_code == 200 and len(r.json()["items"]) >= 1)

    r = c.post(
        "/v1/me/preferences",
        headers=ch,
        json={"kind": "seniority", "value": {"levels": ["senior"]}, "is_hard": False},
    )
    check("add preference", r.status_code == 201, r.text[:120])

    # ---------------------------------------------------------------- resume
    resume = (
        "Asha Rao\nBackend Engineer at Acme\n"
        "Built the ledger service handling 4M transactions per day.\n"
        "Python, Postgres, Redis, Go.\n"
    )
    r = c.post(
        "/v1/me/resume", headers=ch, files={"file": ("resume.txt", resume, "text/plain")}
    )
    check("resume upload", r.status_code == 200, r.text[:200])
    if r.status_code == 200:
        r = c.get("/v1/me/profile", headers=ch)
        check(
            "parsed profile needs review",
            r.status_code == 200 and r.json().get("confirmed") is False,
            r.text[:200],
        )
        r = c.post("/v1/me/profile/confirm", headers=ch, json={})
        check("confirm parsed profile", r.status_code == 200, r.text[:200])
        r = c.get("/v1/me/profile", headers=ch)
        check("profile is confirmed", r.status_code == 200 and r.json().get("confirmed") is True)
        job_id = matches[0]["job"]["id"] if matches else None
        r = c.post("/v1/me/resume/tailor", headers=ch, json={"job_id": job_id})
        check("tailor preview", r.status_code == 200, r.text[:200])
        if r.status_code == 200:
            t = r.json()
            rv_id = t["resume_version_id"]
            ops = t["ops"]
            listing = c.get("/v1/me/resume", headers=ch).json()
            version = next(v for v in listing["versions"] if v["job_id"] == job_id)
            resume_id = listing["resumes"][0]["id"]
            r = c.post(
                f"/v1/me/resume/{resume_id}/versions/{version['version']}/approve",
                headers=ch,
                json={"approved_op_ids": [op["id"] for op in ops]},
            )
            check("approve tailored resume", r.status_code == 200, r.text[:200])
            r = c.get(
                f"/v1/me/resume/{resume_id}/versions/{version['version']}/pdf", headers=ch
            )
            check("resume pdf", r.status_code == 200 and r.content[:4] == b"%PDF", r.text[:80])
            r = c.post(
                "/v1/me/applications",
                headers=ch,
                json={"job_id": job_id, "resume_version_id": rv_id},
            )
            check("application", r.status_code in {200, 201}, r.text[:200])

    # ---------------------------------------------------------------- public jobs
    r = c.get("/v1/jobs", params={"q": "backend", "limit": 3})
    check("public job search", r.status_code == 200 and len(r.json()["items"]) >= 1)
    r = c.get("/v1/jobs", params={"limit": 1})
    job_id_public = r.json()["items"][0]["id"]
    r = c.get(f"/v1/jobs/{job_id_public}")
    check("public job detail", r.status_code == 200 and "description" in r.json())

    # ---------------------------------------------------------------- company
    r = c.post(
        "/v1/orgs",
        json={
            "name": f"Smoke Co {RUN_ID}",
            "domain": f"smoke-{RUN_ID}.test",
            "email": f"hiring-{RUN_ID}@smoke.test",
        },
    )
    check("org signup (dev)", r.status_code == 201, r.text[:150])
    org = r.json()
    oh = {"Authorization": f"Bearer {org['access_token']}"}
    org_id = org["org_id"]

    r = c.post(
        f"/v1/orgs/{org_id}/requisitions",
        headers=oh,
        json={
            "title": "Senior Backend Engineer",
            "raw_text": (
                "We need a senior backend engineer with python, postgres and redis. "
                "Remote in India. 30 LPA."
            ),
            "location": "Remote (India)",
        },
    )
    check("requisition", r.status_code == 201, r.text[:250])
    req_id = r.json()["requisition_id"]

    r = c.get(f"/v1/orgs/{org_id}/requisitions/{req_id}/shortlist", headers=oh)
    check("shortlist read empty", r.status_code == 200 and r.json()["count"] == 0)

    r = c.post(f"/v1/orgs/{org_id}/requisitions/{req_id}/shortlist", headers=oh)
    check(
        "shortlist generate",
        r.status_code == 202 and r.json().get("status") == "ready",
        r.text[:250],
    )
    shortlist = r.json()

    r = c.post(f"/v1/orgs/{org_id}/requisitions/{req_id}/shortlist", headers=oh)
    check(
        "shortlist regenerate idempotent",
        r.status_code == 202 and r.json().get("count") == shortlist.get("count"),
        r.text[:250],
    )

    r = c.get(f"/v1/orgs/{org_id}/requisitions/{req_id}/shortlist", headers=oh)
    items = r.json()["items"]
    check(
        "shortlist has candidates",
        r.status_code == 200 and len(items) >= 1,
        f"count={len(items)}",
    )
    if items:
        check("contact hidden before consent", all(i["contact"] is None for i in items))
        target = items[0]["candidate_id"]
        r = c.post(
            f"/v1/orgs/{org_id}/requisitions/{req_id}/introductions",
            headers=oh,
            json={"candidate_id": target},
        )
        check("intro requested", r.status_code == 201, r.text[:200])
        intro_id = r.json()["introduction_id"]

        r = c.get(f"/v1/orgs/{org_id}/introductions", headers=oh)
        check("contact hidden to company", all(i["contact"] is None for i in r.json()["items"]))

        r = c.get("/v1/me/introductions", headers=ch)
        check(
            "candidate sees intro",
            any(i["id"] == intro_id for i in r.json()["items"]),
            r.text[:200],
        )
        r = c.post(
            f"/v1/me/introductions/{intro_id}/respond", headers=ch, json={"accept": True}
        )
        check(
            "candidate accepts",
            r.status_code == 200 and r.json()["state"] == "contact_released",
            r.text[:200],
        )

        r = c.get(f"/v1/orgs/{org_id}/introductions", headers=oh)
        row = next(i for i in r.json()["items"] if i["introduction_id"] == intro_id)
        check(
            "contact released after consent",
            row["contact"] == CANDIDATE_EMAIL,
            row["contact"],
        )

        r = c.post(
            f"/v1/orgs/{org_id}/introductions/{intro_id}/hired",
            headers=oh,
            json={"base_salary": 3000000, "currency": "INR"},
        )
        check(
            "hire + invoice",
            r.status_code == 200 and r.json()["amount"] == 300000.0,
            r.text[:200],
        )
        r = c.get(f"/v1/orgs/{org_id}/invoices", headers=oh)
        check("invoice list", r.status_code == 200 and len(r.json()["items"]) == 1)

    # ---------------------------------------------------------------- mcp
    r = c.post("/mcp", headers=ch, json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    check(
        "mcp initialize",
        r.status_code == 200 and r.json()["result"]["serverInfo"]["name"] == "vela-jobs",
    )
    r = c.post("/mcp", headers=ch, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = [t["name"] for t in r.json()["result"]["tools"]]
    check("mcp tools", "search_jobs" in tools and "apply" not in tools, str(tools))
    r = c.post(
        "/mcp",
        headers=ch,
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "search_jobs", "arguments": {"query": "python"}},
        },
    )
    check(
        "mcp search",
        r.status_code == 200 and r.json()["result"]["structuredContent"]["items"],
        r.text[:120],
    )
    r = c.post(
        "/mcp",
        headers=ch,
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "apply", "arguments": {"job_id": job_id_public}},
        },
    )
    check("mcp refuses apply", "error" in r.json(), r.text[:120])

    # A candidate token is not an admin token.
    r = c.get("/v1/admin/sources", headers=ch)
    check("admin requires admin token", r.status_code == 403, r.text[:120])

print(f"\n{ok} passed, {failed} failed")
sys.exit(1 if failed else 0)
