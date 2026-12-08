# 01 — Reverse-engineered: how Elip is actually built

> Evidence-based reconstruction. "Observed" = something I could see directly. "Inferred" = a
> reasonable engineering conclusion from observed artifacts. "Claimed" = company marketing.

## 1. Surface map

| Host | Role | Evidence |
|---|---|---|
| `tryelip.ai` | Marketing site. Next.js App Router on Vercel behind Cloudflare. | `x-nextjs-prerender`, `x-vercel-cache`, `/_next/static/...`, fonts Geist + Newsreader. |
| `app.tryelip.ai` | The product SPA (also aliased as `dashboard.tryelip.ai`). Vite + React, hashed `/assets/*.js` chunks. | SPA shell, `index-*.js`, React Query-ish chunk names, `/chat`, `/inbox`, `/hire`, `/resume`, `/jobs/:id`, `/admin`. |
| `alumini-api.tryelip.ai` | Main JSON API. Go. | Go's default `404 page not found`; `/health` returns service name `tejas-alumni-api`. |
| `mcp.tryelip.ai` | Remote MCP server (Streamable HTTP + OAuth 2.0). | `401` with `resource_metadata`, server-card, OAuth protected-resource metadata. |
| `elip.cc` | Short links to public job pages (`elip.cc/PsnWr`). | 403 at edge, redirects into app job page. |
| `e.trytejas.ai` | Self-hosted PostHog reverse proxy. | PostHog `config.js`, session recorder, web-vitals from that host. |

The API hostname (`alumini-*`), the service name (`tejas-alumni-api`), and the analytics host
(`trytejas.ai`) are all from the previous product. **The recruiting platform is a renamed
fintech/college-alumni codebase.**

## 2. Reconstructed architecture

```mermaid
flowchart LR
    subgraph Clients
        WEB[Next.js marketing]
        SPA[React SPA]
        WA[WhatsApp]
        VOICE[Voice agent]
        EXT[Chrome extension]
        MCPC[Claude / ChatGPT / Cursor]
    end

    subgraph Edge
        CF[Cloudflare]
    end

    subgraph App
        API[Go API<br/>alumini-api]
        AGENT[FastAPI agent<br/>router + sub-agents]
        MCP[MCP server<br/>Render]
        JOBSVC[Job indexing<br/>Go fleet]
    end

    subgraph Data
        PG[(Postgres / Supabase)]
        REDIS[(Redis)]
        S3[(S3 resumes)]
        OS[(OpenSearch<br/>BM25 + vector)]
    end

    subgraph External
        SRC[~60 ATS + boards]
        LLM[OpenAI / Anthropic / Google]
        RASEN[Rasen voice]
        PH[PostHog]
    end

    WEB --> CF
    SPA --> CF --> API
    WA --> AGENT
    VOICE --> RASEN --> AGENT
    EXT --> API
    MCPC --> MCP --> API
    SRC --> JOBSVC --> OS
    JOBSVC --> PG
    AGENT --> LLM
    AGENT --> REDIS
    AGENT --> PG
    API --> PG
    API --> REDIS
    API --> S3
    API --> OS
    SPA --> PH
```

## 3. Evidence table

| Observation | Inferred component | Confidence |
|---|---|---|
| `/health` → `{"service":"tejas-alumni-api","tenant_backend":"supabase","resume_s3_configured":true,"email_otp_enabled":true,"jwt_secret_configured":true,"security_observability":{...}}` | Go API, Supabase Postgres, S3 for resumes, email OTP + JWT auth, an outbox/queue for security events | High |
| Former engineer's public portfolio: "FastAPI agent shaped as a router with specialist sub-agents… state across Redis, Postgres and S3… OpenSearch hybrid keyword + vector with Bedrock embeddings… fleet of Go services indexing jobs from ~60 ATS platforms and job boards… Go backend for web and mobile… Chrome extension that autofills and tailors" | Whole ML/agent layer in Python; ingestion in Go; OpenSearch is the retrieval layer | High |
| Company terms name OpenAI, Anthropic, Google, and Rasen usage policies | Multi-vendor LLM gateway; Rasen is an Indian voice-agent vendor used for the voice surface | High |
| `llms.txt`, `ai.txt`, `.md` mirrors, `/.well-known/search`, "Agent view", MCP server | Deliberate answer-engine + agent distribution strategy; site is generated so every page has a Markdown twin | High |
| MCP tools: search jobs, read job, read/change preferences, read/edit resume, export PDF; **cannot apply or contact companies** | Read/write-on-own-data scope; application is intentionally kept human | High |
| Job page at `app.tryelip.ai/jobs/:id` with `job_page_apply`, `job_page_engaged`, `job_page_talk_to_elip` analytics, company logo service `/api/v1/logo?d=domain` | They host public job pages for third-party companies (ATS-lite) and use them as a signup funnel | Medium |
| `robots.txt` comment: "only the sign-in page is meant for search results; every other address answers with `X-Robots-Tag: noindex` (`apps/web/vercel.json`)… `/chat`, `/inbox`, `/hire` and an `/api/v1` address were indexed" | Monorepo layout `apps/web`; app is on Vercel; SEO for jobs is *not* the strategy (content is) | High |
| Sitemap: 126 URLs = 71 blog posts + 37 India-specific tool pages (in-hand salary per LPA, HRA, gratuity, biodata, notice period) | Programmatic SEO targeting Indian job-seeker queries; the acquisition engine is content, not the product | High |
| `tryelip.ai/guides` links 8 exact-match-domain comparison sites (`bestjobsitesinindia.com`, `naukrialternatives.com`, …) that each feature Elip | Owned-media network; disclosed as "publisher's own product" | High |
| Reddit r/vitpune: "they mailed every possible college", batches 2027–2030, no CGPA cutoff | Campus mass-outreach for supply and for intern hiring | Medium (user reports) |
| `16 million job postings a day` in third-party writeups; "millions" on site | Marketing gloss on a shared nightly index, not per-user reading | Low as literal claim |
| Company terms: "We may gather professional information that is already public… this can include people who have not signed up" | Candidate sourcing graph built from public profiles, not only signups | High |

## 4. The four core flows (as reconstructed)

### A. Daily candidate digest
```mermaid
sequenceDiagram
    participant C as Candidate
    participant A as API
    participant R as Retrieval
    participant L as LLM
    participant E as Email/Inbox

    Note over A: nightly
    A->>A: profile + preferences version snapshot
    A->>R: hard filters (location, comp, remote, dealbreakers, freshness)
    R->>R: hybrid BM25 + vector over active jobs
    R-->>A: top ~50
    A->>L: rerank + explain (structured JSON)
    L-->>A: top 3–5 with reasons + open questions
    A->>A: dedupe vs last 14 days, novelty, save match rows
    A->>E: morning digest
    E-->>C: "3 roles, with why"
```

### B. Company shortlist
```mermaid
sequenceDiagram
    participant Co as Company
    participant A as API
    participant R as Candidate index
    participant L as LLM
    participant C as Candidate

    Co->>A: role in plain words
    A->>L: extract structured role spec
    A->>R: filters (must-haves, location, comp overlap)
    R-->>A: candidates
    A->>L: rerank + "why they fit / why the role may appeal"
    L-->>A: shortlist with reasons + questions to ask
    A-->>Co: shortlist (not confirmed interest)
    Co->>A: request introduction
    A->>C: "Company X wants to talk — accept?"
    C-->>A: accept
    A-->>Co: contact details released
```

### C. Apply
Public listing → candidate applies themselves with the tailored resume. Company hiring through Elip →
Elip sends the approved resume. **Nothing is sent without approval.** The MCP surface deliberately
cannot apply.

### D. Resume tailoring
Role-aware rewrite constrained to existing facts → diff shown → per-edit approval → export PDF. The
hard constraint is "never claim skills, titles or dates the candidate did not provide."

## 5. Inferred data model

Even without DB access, the product surface implies these entities:

- `candidate`, `candidate_profile_version`, `preference` (typed, with provenance), `resume`, `resume_version`
- `conversation`, `message`, `voice_recording`, `transcript`
- `job`, `job_source`, `job_embedding`, `company`
- `role` (company requisition), `match` (candidate↔job and role↔candidate), `match_reason`
- `introduction`, `application`, `consent_event`
- `event` (analytics), `audit_log`, `invoice`, `fee_claim`

The interesting design choice is **preference provenance**: preferences come from a resume, a
conversation, or an inference. They must carry `source` + `confidence`, or the system will silently
filter jobs on a guess.

## 6. Engineering decisions worth copying

1. **Router in code, specialists in prompts.** Deterministic orchestration; the model never decides
   which pipeline runs.
2. **Hard constraints are filters, not similarity.** Visa, location, comp floor, "no fintech" must be
   SQL/OpenSearch predicates. Vectors are for the fuzzy part only.
3. **Hybrid retrieval.** BM25 catches exact requirements (titles, tools, certifications); vectors
   catch paraphrase. Neither alone is enough.
4. **State outside the context window.** Redis/Postgres/S3 for durable memory; the prompt is a view,
   not the database.
5. **Explain only the top-k.** Reason generation is the expensive part; run it on 3–5 items, not 5,000.
6. **Read-only agent surface.** MCP can search and edit the user's own data; it cannot apply. Trust is
   the feature.
7. **Public job pages as an ATS-lite wedge.** Hosting `jobs/:id` for companies creates a apply flow,
   attribution, and a funnel without asking them to integrate.
8. **Agent-readable distribution.** `.md` twins, `llms.txt`, `ai.txt`, a search API for agents. Cheap
   now, valuable if agent-mediated search wins.

## 7. Gaps and unknowns

- No public evidence of an **eval harness** (golden sets, reason-faithfulness checks, regression gates).
  Their engineer mentions "evaluating LLM output quality" as a job responsibility, so it likely exists
  but is not documented.
- No public evidence of **billing enforcement** beyond contract language. Attribution is the hardest
  operational problem in contingency recruiting.
- No public **customer list, case studies, or reviews** (G2: 0). Pre-PMF.
- The "16M/day" claim is inconsistent with a 4-person team unless most processing is cheap
  crawl/embed and the LLM only sees a tiny rerank set.
- **Sourcing non-users from public profiles** is disclosed but legally exposed (GDPR/CCPA/India DPDP).

## 8. Where our build diverges

| Elip choice | Our choice | Why |
|---|---|---|
| Go ingestion + Python agents from day one | Python everywhere first; extract Go only if ingestion throughput demands it | 4-person team; premature polyglot is a tax |
| OpenSearch | Postgres + pgvector for MVP, OpenSearch when >5M active jobs or faceting needs it | One less system to run; hybrid via `tsvector` + pgvector |
| Multi-vendor LLM from day one | One primary + one fallback behind a gateway interface | Cost and eval simplicity; swap later |
| Scraped public profiles for sourcing | Opt-in candidates + explicit "sourced, not signed up" state | Trust is the product; legal risk is not worth it |
| Campus mass email | Content + referrals + community | The backlash is a case study in what not to do |
| Owned comparison sites | Transparent comparison content on the main domain | Same SEO upside, no trust debt |
