# 02 — Target system architecture

Codename: **Vela** (rename freely). A two-sided, explainable matching platform with a human-consent
application workflow and an agent-facing read/write surface.

## 1. Goals and constraints

**Product goals**
1. A candidate gets a small, explained set of roles each morning — and can be silent when nothing fits.
2. A company gets a shortlist with reasons within minutes of describing a role.
3. Nothing is sent, shared, or applied without the candidate's explicit approval.
4. Every recommendation is auditable and correctable by the person it is about.

**Engineering constraints**
- Small team (2–5 engineers). Minimize moving parts; one language until forced.
- LLM spend must scale sub-linearly with candidates.
- Hard requirements must be deterministic and testable.
- PII is a liability: minimize, encrypt, expire, delete.

**Non-goals (v1)**
- Auto-apply at volume.
- Scraping LinkedIn or gated boards.
- Interview scheduling, payroll, background checks.
- A mobile app (responsive web + email first).

## 2. Principles

1. **Filters are code; judgment is a model.** Location, comp floor, visa, dealbreakers, recency →
   deterministic predicates. Fit, seniority nuance, "why" → LLM.
2. **Stated ≠ inferred.** Every preference has `source` (`resume|chat|inference|import`) and
   `confidence`. Inferred constraints are never hard filters without confirmation.
3. **Explain top-k only.** Retrieve 50, rerank 50 → 10, explain 3–5.
4. **The index is shared; the view is personal.** One job index refreshed nightly, one candidate
   index, per-user retrieval. Never "read millions of jobs for each person."
5. **Consent is a state machine, not a checkbox.** Contact release is an event with an audit trail.
6. **Idempotent everything.** Crawl, embed, match, notify, bill. Re-running must not duplicate.
7. **Evals are part of the product.** A prompt change ships with a score, not a vibe.
8. **Degrade to less, not to wrong.** If the LLM fails, send fewer matches (or none), never
   unexplained or stale ones.

## 3. Context diagram

```mermaid
flowchart TB
    CAND([Candidate])
    COMP([Company / hiring manager])
    AGENT([External AI agent<br/>Claude · ChatGPT · Cursor])
    OPS([Ops / admin])

    subgraph VELA[Vela platform]
        WEB[Web app<br/>Next.js]
        MAIL[Email + inbox]
        API[Core API]
        MATCH[Matching workers]
        ING[Ingestion workers]
        MCP[MCP gateway]
        ADMIN[Admin console]
    end

    JOBS[(Job index)]
    PEOPLE[(Candidate graph)]
    OBJ[(Object storage<br/>resumes, PDFs)]
    EV[(Event + eval store)]

    CAND --> WEB
    CAND --> MAIL
    COMP --> WEB
    AGENT --> MCP
    OPS --> ADMIN

    WEB --> API
    MAIL --> API
    MCP --> API
    ADMIN --> API

    API --> PEOPLE
    API --> JOBS
    API --> OBJ
    ING --> JOBS
    MATCH --> JOBS
    MATCH --> PEOPLE
    MATCH --> EV
    API --> EV
```

## 4. Container architecture

```mermaid
flowchart LR
    subgraph Edge
        CF[Cloudflare<br/>WAF, DNS, cache]
    end

    subgraph Vercel
        NEXT[Next.js marketing + app shell]
    end

    subgraph Runtime
        API[api<br/>FastAPI · REST]
        WORKER[match-worker<br/>cron + queue]
        INGEST[ingest-worker<br/>sources → normalize]
        NOTIFY[notify-worker<br/>digest, intro, reminders]
        MCP[mcp<br/>OAuth resource server]
        LLMGW[llm-gateway<br/>provider abstraction + cache]
    end

    subgraph Data
        PG[(Postgres 16<br/>+ pgvector)]
        REDIS[(Redis<br/>queues, locks, cache)]
        S3[(S3<br/>resumes, exports)]
        OS[(OpenSearch — optional<br/>at scale)]
    end

    subgraph Vendors
        LLM[(LLM providers)]
        EMAIL[(Email: Postmark/SES)]
        PAY[(Stripe / invoicing)]
    end

    CF --> NEXT
    CF --> API
    CF --> MCP
    NEXT --> API
    API --> PG
    API --> REDIS
    API --> S3
    API --> LLMGW
    MCP --> API
    WORKER --> PG
    WORKER --> REDIS
    WORKER --> LLMGW
    INGEST --> PG
    NOTIFY --> EMAIL
    API --> PAY
    LLMGW --> LLM
    WORKER -. optional .-> OS
```

### Service responsibilities

| Service | Owns | Never does |
|---|---|---|
| `api` | Auth, profiles, jobs read, matches read, applications, introductions, consent, billing hooks | Crawling, long LLM calls |
| `ingest-worker` | Source adapters, normalization, dedupe, expiry, embeddings | Sending email |
| `match-worker` | Nightly candidate digests; on-demand company shortlists; rerank + explanations | Mutating candidate data without a version bump |
| `notify-worker` | Digest email, intro requests, reminders, unsubscribe | Deciding who is matched |
| `llm-gateway` | Provider routing, retries, schema validation, cost accounting, caching, prompt registry | Business logic |
| `mcp` | OAuth, tool exposure, scope checks, audit | Direct DB access |
| `admin` | Source health, job freshness, support, DSAR, fee claims | Editing reasons silently |

## 5. Tech choices (and when to change them)

| Layer | Choice | Why | Change trigger |
|---|---|---|---|
| Language | Python 3.11+ (FastAPI, workers) | One language for API, ML, evals; hiring pool | Ingestion >5k docs/s or p95 API >300ms at scale → extract Go |
| DB | Postgres 16 + `pgvector` + `tsvector` | Hybrid search + transactions + JSONB in one place | >5M active jobs or heavy faceting → OpenSearch |
| Queue | Redis Streams (or SQS) | Simple, already needed for cache/locks | Multi-region or >100k jobs/day → Kafka/SQS |
| Object storage | S3-compatible | Resumes, generated PDFs, exports | — |
| Frontend | Next.js (marketing + app) | SEO for content, SSR for job pages | — |
| Auth | Email OTP → short-lived JWT + refresh | Low friction for candidates | Enterprise → SSO |
| LLM | One primary + one fallback, structured output | Cost, latency, eval stability | — |
| Observability | OpenTelemetry + Postgres event log + provider dashboards | Trace every match decision | — |
| Billing | Stripe Invoicing + internal attribution ledger | Contingency fees need an audit trail | — |

## 6. Canonical data flow

### 6.1 Ingestion (nightly, incremental)

```mermaid
flowchart LR
    S1[Source adapter<br/>ATS API / feed / page] --> RAW[Raw doc<br/>S3 + hash]
    RAW --> NORM[Normalize<br/>title, company, location, comp, remote]
    NORM --> DEDUPE{Dedupe<br/>canonical_url + content_hash}
    DEDUPE -->|new| EMB[Embed summary<br/>~150 tokens]
    DEDUPE -->|changed| EMB
    DEDUPE -->|same| TOUCH[last_seen_at]
    EMB --> PG[(jobs + embedding)]
    NORM --> FRESH[Freshness + expiry<br/>last_seen, apply_url liveness]
    FRESH --> PG
```

Rules:
- **Content hash** on normalized fields + description. Same hash ⇒ only `last_seen_at` moves.
- **Expiry** = `last_seen_at < now - source_ttl` OR apply URL returns 404/410 OR source says closed.
- **Embed a summary**, not the full description (title + seniority + top skills + location + 200 chars).
  Full descriptions are for rerank, not vectors.
- Every job keeps `source_id`, `source_url`, `first_seen_at`, `last_seen_at`, `status`.

### 6.2 Candidate daily digest (batch, per active candidate)

```mermaid
flowchart TB
    START[Active candidate<br/>searching = true, digest on] --> SNAP[Snapshot profile + preferences<br/>version N]
    SNAP --> F1[Hard filters → candidate job pool]
    F1 --> R1[Hybrid retrieve top 50<br/>BM25 + vector + recency boost]
    R1 --> X1[Exclude already-sent<br/>last 14 days · applied · hidden companies]
    X1 --> RR[LLM rerank 50 → 10<br/>structured scores]
    RR --> EXP[Explain top 3–5<br/>reason + open questions]
    EXP --> NOV{Novelty gate<br/>≥1 genuinely new?}
    NOV -->|no| QUIET[Send nothing today]
    NOV -->|yes| SAVE[Persist matches + reasons]
    SAVE --> DIG[Digest email / inbox]
```

Budget per candidate/day: 1 retrieval query, 1 rerank call (~50 items), ≤5 explanation calls.
Cache explanations keyed by `(profile_version, job_id, prompt_version)`.

### 6.3 Company shortlist (on demand)

```mermaid
flowchart LR
    ROLE[Role text] --> SPEC[LLM: structured role spec<br/>must / nice / comp / location / seniority]
    SPEC --> CONF{Confidence ok?}
    CONF -->|no| ASK[Ask the hiring manager 1–2 questions]
    CONF -->|yes| POOL[Hard filters over candidate index]
    POOL --> RANK[Hybrid + LLM rerank]
    RANK --> WHY[Reason: fit + why role may appeal + what to verify]
    WHY --> LIST[Shortlist ≤10, stored]
    LIST --> INTRO{Company requests intro}
    INTRO --> ASK2[Candidate accepts?]
    ASK2 -->|yes| RELEASE[Release contact + notify]
    ASK2 -->|no| DECLINE[Decline, no contact shared]
```

### 6.4 Introduction state machine

```mermaid
stateDiagram-v2
    [*] --> Suggested
    Suggested --> IntroRequested: company requests
    IntroRequested --> CandidateAccepted: candidate accepts
    IntroRequested --> CandidateDeclined: candidate declines
    IntroRequested --> Expired: 7 days no answer
    CandidateAccepted --> ContactReleased: release details
    ContactReleased --> Hired: hire reported
    ContactReleased --> Closed: 90 days
    CandidateDeclined --> [*]
    Expired --> [*]
    Hired --> Invoiced --> Paid
```

Invariant: **`ContactReleased` is the only state in which a company can see contact details**, and the
transition writes an immutable `consent_event`.

### 6.5 Resume tailoring

```mermaid
flowchart LR
    R[Base resume facts] --> JOB[Target job]
    JOB --> PLAN[LLM: edit plan<br/>JSON ops only]
    PLAN --> VAL[Validator<br/>no new employers, titles, dates, degrees]
    VAL -->|fail| RETRY[Repair / reduce scope]
    VAL -->|pass| DIFF[Render diff]
    DIFF --> APP{Candidate approves edits}
    APP -->|yes| PDF[Generate PDF + store]
    APP -->|no| EDIT[Manual edit / discard]
```

The model outputs **operations** (`replace`, `reorder`, `tighten`), never a free-form document. The
validator rejects any op that introduces an entity not present in the base facts.

## 7. Failure modes and degradation

| Failure | Behavior |
|---|---|
| LLM provider down | Fall back to second provider; if both fail, send nothing and mark `degraded`. Never send unexplained matches. |
| Embedding backlog | Serve BM25-only; flag matches `retrieval=keyword`. |
| Job source down | Keep last-seen jobs but lower freshness score; alert after 24h. |
| Stale apply URL | Auto-expire job; never show "apply" on a dead link. |
| Duplicate digest | Idempotency key `(candidate_id, digest_date)`; worker lock. |
| Consent race | Single transaction on introduction state; `SELECT … FOR UPDATE`. |
| Billing dispute | Immutable introduction ledger + evidence (shortlist timestamp, consent timestamp). |

## 8. Multi-tenancy and trust boundaries

- **Candidate zone:** own data only. Row-level scoping by `candidate_id` on every query; JWT subject
  must equal the resource owner.
- **Company zone:** sees only profiles explicitly shortlisted to it, and contact only after consent.
  Company users belong to an `org`; every read is scoped by `org_id`.
- **Agent zone:** OAuth token with narrow scopes (`jobs:read`, `profile:read`, `profile:write`,
  `resume:write`); never `apply` or `contact`.
- **Admin zone:** break-glass, audited, no silent edits to match reasons.

## 9. What we deliberately do differently from Elip

1. **No public-profile sourcing without an opt-in path.** Sourced candidates exist in a separate
   state, are never shown as "interested", and have a one-click claim/remove flow.
2. **Preference provenance is enforced in the schema**, not just in prompts.
3. **Eval harness ships in v1**, with a CI gate on reason faithfulness.
4. **Job freshness is a first-class score**, not an afterthought.
5. **No owned comparison-site network**; comparison content lives on the main domain.
6. **Single language until throughput forces otherwise.**
