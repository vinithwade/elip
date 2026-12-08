"""Demo seed + end-to-end digest run. No API keys required.

    python -m vela.demo            # seed jobs, companies, a candidate
    python -m vela.demo --match    # seed, then run one digest and print it
"""

from __future__ import annotations

import asyncio
import hashlib
import sys
from typing import Any

from . import db
from .embeddings import embed, job_text, profile_text
from .matching.digest import run_for_candidate

COMPANIES = [
    ("Acme Pay", "acmepay.com"),
    ("Northwind", "northwind.dev"),
    ("Lattice Labs", "latticelabs.io"),
    ("Fieldnote", "fieldnote.app"),
    ("Cobalt", "cobalt.run"),
]

JOBS: list[dict[str, Any]] = [
    {
        "title": "Senior Backend Engineer",
        "company": "Acme Pay",
        "location": "Remote (US)",
        "city": "San Francisco",
        "country": "US",
        "remote": "remote",
        "seniority": "senior",
        "comp": (150000, 190000, "USD"),
        "skills": ["python", "postgres", "redis", "aws", "payments"],
        "description": "Own the payments ledger service. You will design idempotent billing flows, work with Postgres and Redis, and keep reconciliation correct at 4M transactions per day. We run a small platform team and expect you to ship.",
    },
    {
        "title": "Backend Engineer, Billing",
        "company": "Acme Pay",
        "location": "Hybrid — San Francisco",
        "city": "San Francisco",
        "country": "US",
        "remote": "hybrid",
        "seniority": "mid",
        "comp": (130000, 165000, "USD"),
        "skills": ["go", "postgres", "kafka", "ledger"],
        "description": "Build billing infrastructure in Go. You will work on the ledger, invoicing pipelines, and event streams. Kafka experience helps but we will teach it. Hybrid three days a week in San Francisco.",
    },
    {
        "title": "Founding GTM Engineer",
        "company": "Fieldnote",
        "location": "Remote (US)",
        "city": "New York",
        "country": "US",
        "remote": "remote",
        "seniority": "mid",
        "comp": (120000, 150000, "USD"),
        "skills": ["sql", "python", "hubspot", "gtm", "automation"],
        "description": "Own the GTM data stack end to end: SQL models, enrichment, outbound automation, and dashboards. You will work directly with the founders and turn messy pipeline data into a system that sales trusts.",
    },
    {
        "title": "Product Designer",
        "company": "Lattice Labs",
        "location": "Remote (EU)",
        "city": "Berlin",
        "country": "DE",
        "remote": "remote",
        "seniority": "mid",
        "comp": (75000, 95000, "EUR"),
        "skills": ["figma", "product design", "design systems"],
        "description": "Design the core collaboration surface. You will own discovery, interaction design, and the design system. We care about craft and clear writing. Work closely with two engineers.",
    },
    {
        "title": "Machine Learning Engineer",
        "company": "Northwind",
        "location": "Remote (Worldwide)",
        "city": None,
        "country": "US",
        "remote": "remote",
        "seniority": "senior",
        "comp": (160000, 210000, "USD"),
        "skills": ["python", "pytorch", "llm", "rag", "embeddings"],
        "description": "Build retrieval and ranking systems for a large document corpus. You will own embedding pipelines, evaluation harnesses, and low-latency inference. Experience with RAG and vector search is a strong plus.",
    },
    {
        "title": "Platform Engineer",
        "company": "Cobalt",
        "location": "Remote (India)",
        "city": "Bengaluru",
        "country": "IN",
        "remote": "remote",
        "seniority": "mid",
        "comp": (2800000, 3600000, "INR"),
        "skills": ["kubernetes", "terraform", "aws", "go", "docker"],
        "description": "Run the platform that every product team builds on: Kubernetes, Terraform, CI, and observability. You will reduce deploy times and make on-call boring. Remote within India.",
    },
    {
        "title": "Software Engineer Intern",
        "company": "Northwind",
        "location": "Gurugram, India",
        "city": "Gurugram",
        "country": "IN",
        "remote": "onsite",
        "seniority": "intern",
        "comp": (75000, 75000, "INR"),
        "skills": ["python", "sql", "react"],
        "description": "Twelve-week internship on the core product team. You will ship a real feature with a mentor, write tests, and present your work. Open to pre-final-year students. Stipend 75,000 per month.",
    },
    {
        "title": "Analytics Engineer",
        "company": "Fieldnote",
        "location": "Remote (US)",
        "city": "New York",
        "country": "US",
        "remote": "remote",
        "seniority": "mid",
        "comp": (125000, 155000, "USD"),
        "skills": ["sql", "dbt", "python", "analytics"],
        "description": "Own the warehouse layer: dbt models, tests, and documentation. Partner with GTM and product to make metrics trustworthy. Strong SQL and a bias for correctness matter more than tool trivia.",
    },
    {
        "title": "Backend Engineer",
        "company": "Lattice Labs",
        "location": "Remote (EU)",
        "city": "Berlin",
        "country": "DE",
        "remote": "remote",
        "seniority": "mid",
        "comp": None,
        "skills": ["python", "postgres", "rest", "docker"],
        "description": "Build the API behind a real-time collaboration product. Python and Postgres, deployed on Docker. You will own features end to end and work with the designer daily. Compensation not listed; ask us.",
    },
    {
        "title": "Technical Recruiter",
        "company": "Cobalt",
        "location": "Remote (US)",
        "city": "Austin",
        "country": "US",
        "remote": "remote",
        "seniority": "mid",
        "comp": (90000, 120000, "USD"),
        "skills": ["recruiting", "sourcing", "ats"],
        "description": "Hire engineers for a small infrastructure company. You will own sourcing, screening, and scheduling, and improve the process with data. No agency experience required.",
    },
]

CANDIDATE_EMAIL = "asha@example.com"
CANDIDATE_NAME = "Asha Rao"
CANDIDATE_FACTS = {
    "titles": ["Backend Engineer"],
    "skills": ["python", "postgres", "redis", "go", "docker", "aws"],
    "excerpt": "Backend engineer with four years building payments and billing systems. Python, Postgres, Redis, Go. Led a ledger migration handling four million transactions per day.",
}
CANDIDATE_SUMMARY = "Backend engineer with four years building payments and billing systems. Strong Python, Postgres, Redis, Go. Led a ledger migration handling four million transactions per day."


async def seed() -> dict[str, Any]:
    source = await db.fetchrow(
        """insert into job_source (kind, name, config)
           values ('board', 'demo', '{"adapter":"demo"}')
           on conflict (name) do update set config = excluded.config
           returning id"""
    )
    company_ids: dict[str, Any] = {}
    for name, domain in COMPANIES:
        row = await db.fetchrow(
            """insert into company (name, domain) values ($1, $2)
               on conflict (domain) do update set name = excluded.name
               returning id""",
            name,
            domain,
        )
        company_ids[name] = row["id"]

    inserted = 0
    for index, job in enumerate(JOBS):
        company_id = company_ids[job["company"]]
        canonical = f"https://demo.local/jobs/{index}-{hashlib.sha1(job['title'].encode()).hexdigest()[:8]}"
        comp = job["comp"] or (None, None, None)
        text = job_text(job["title"], job["description"], job["skills"])
        row = await db.fetchrow(
            """insert into job
                 (source_id, company_id, external_id, canonical_url, title, description,
                  location_text, city, country_code, remote, employment_type, seniority, industry,
                  comp_min, comp_max, currency, skills, posted_at, last_seen_at, status,
                  content_hash, embedding)
               values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,
                       now() - ($18 || ' days')::interval, now(), 'active', $19, $20)
               on conflict (canonical_url) do nothing
               returning id""",
            source["id"],
            company_id,
            f"demo-{index}",
            canonical,
            job["title"],
            job["description"],
            job["location"],
            job["city"],
            job["country"],
            job["remote"],
            "intern" if job["seniority"] == "intern" else "full_time",
            job["seniority"],
            "payments" if "Pay" in job["company"] else "software",
            comp[0],
            comp[1],
            comp[2],
            job["skills"],
            str(index % 9),
            hashlib.sha256(canonical.encode()).hexdigest(),
            db.vector(await embed(text)),
        )
        if row:
            inserted += 1

    candidate = await db.fetchrow(
        """insert into candidate (email, name, headline, location_text, country_code, timezone,
                                  digest_hour, digest_enabled, searching)
           values ($1, $2, $3, 'Pune, IN', 'IN', 'Asia/Kolkata', 7, true, true)
           on conflict (email) do update set name = excluded.name, searching = true,
                                             digest_enabled = true
           returning id""",
        CANDIDATE_EMAIL,
        CANDIDATE_NAME,
        "Backend engineer, 4 years",
    )

    has_profile = await db.fetchval(
        "select 1 from profile_version where candidate_id = $1 limit 1", candidate["id"]
    )
    if not has_profile:
        await db.execute(
            """insert into profile_version
                 (candidate_id, version, facts, summary, embedding, source, confirmed_at)
               values ($1, 1, $2, $3, $4, 'resume', now())""",
            candidate["id"],
            CANDIDATE_FACTS,
            CANDIDATE_SUMMARY,
            db.vector(await embed(profile_text(CANDIDATE_FACTS, CANDIDATE_SUMMARY))),
        )

    has_prefs = await db.fetchval(
        "select 1 from preference where candidate_id = $1 and revoked_at is null limit 1",
        candidate["id"],
    )
    if not has_prefs:
        await db.execute(
            """insert into preference (candidate_id, kind, value, source, confidence, is_hard, confirmed_at)
               values ($1, 'location', $2, 'chat', 1.0, true, now()),
                      ($1, 'comp_floor', $3, 'chat', 1.0, true, now())""",
            candidate["id"],
            {"cities": ["Pune", "Bengaluru"], "remote_ok": True},
            {"amount": 1800000, "currency": "INR"},
        )

    return {"jobs_inserted": inserted, "candidate_id": str(candidate["id"])}


async def main(argv: list[str]) -> None:
    await db.init_pool()
    try:
        info = await seed()
        print(f"seeded: {info['jobs_inserted']} new jobs, candidate {info['candidate_id']}")
        if "--match" in argv:
            result = await run_for_candidate(info["candidate_id"])
            print("\ndigest run:", result)
            rows = await db.fetch(
                """select m.rank, m.score, j.title, c.name as company, m.reason
                   from match_result m join job j on j.id = m.job_id
                   left join company c on c.id = j.company_id
                   where m.candidate_id = $1 and m.direction = 'candidate_job'
                   order by m.delivered_on desc, m.rank limit 5""",
                info["candidate_id"],
            )
            for row in rows:
                print(f"\n{row['rank']}. {row['title']} — {row['company']}  (score {float(row['score']):.2f})")
                for item in (row["reason"] or {}).get("fit", []):
                    print(f"   + {item['text']}")
                for item in (row["reason"] or {}).get("verify", []):
                    print(f"   ? {item}")
    finally:
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
