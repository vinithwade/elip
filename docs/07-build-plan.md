# 07 — Build plan

The fastest path to something real is **not** the full blueprint. It is a narrow loop that produces one
honest digest and one honest shortlist, then widens.

## Phase 0 — Skeleton (week 1)

**Goal:** `docker compose up` gives an API, a database, and an empty but valid digest run.

- [x] Schema (`db/migrations/0001_init.sql`, applied by `python -m vela.migrate`)
- [x] FastAPI app + config + auth stub
- [x] Health endpoint, problem+json errors, structured logs
- [x] `make migrate && make seed && make run`
- [x] CI: ruff + pytest on pure functions

**Exit test:** `curl /health` returns db ok; `curl /v1/jobs` returns seeded jobs.

## Phase 1 — Candidate loop (weeks 2–4)

**Goal:** upload a resume → confirmed preferences → real digest email with reasons → feedback.

1. Resume upload + text extraction (`pypdf`) + LLM fact extraction → `profile_version`.
2. Preference capture via a small form + one chat turn. Every inferred preference is unconfirmed.
3. Ingest **two** sources (Greenhouse + Lever public boards) for a fixed list of companies. 5k jobs is
   enough to test.
4. Embeddings (real provider) + hybrid retrieval + rerank + explain + citation validator.
5. Digest worker + email (Postmark sandbox) + `/v1/me/matches`.
6. Feedback loop.

**Exit test:** for 10 seeded candidate profiles, ≥ 8 receive ≥ 1 match whose every `fit` bullet cites a
real quote, and 0 matches are delivered twice.

**Do not build yet:** WhatsApp, voice, Chrome extension, mobile app, resume PDF design.

## Phase 2 — Company loop (weeks 5–8)

**Goal:** one design-partner company posts one role and gets a shortlist it acts on.

1. Org + requisition + role spec parser with clarification flow.
2. Candidate-side shortlist generation (signed-up candidates only).
3. Intro request → candidate accept → contact release, with consent events.
4. Manual invoicing first. Do not automate money before there is money.
5. Admin: source health, job flagging, intro pipeline.

**Exit test:** a real hiring manager sees 10 candidates, requests 2 intros, at least 1 accepts.

## Phase 3 — Trust and scale (weeks 9–16)

- Eval harness in CI (retrieval/rerank/reason/tailoring suites + gates).
- Resume tailoring with op-based diffs and per-edit approval, PDF export.
- Public job pages (`/jobs/:id`) for companies hiring through the platform — an ATS-lite wedge with
  apply attribution.
- MCP server with read/write-own-data scopes; no apply.
- Machine-readable marketing surface (`llms.txt`, `.md` twins, search endpoint) **only if** the product
  content is worth reading.
- Billing automation (Stripe Invoicing) + attribution ledger.

## Phase 4 — Distribution (after PMF signals)

- Programmatic SEO **on the main domain** for genuine job-seeker questions (salary, notice period, leave).
  No owned comparison-site network.
- Referrals: candidate refers a friend, company refers a role.
- Community presence where the supply actually is (college placement cells, Discords, subreddits) — with
  permission, not mass mail.
- Consider one extra channel (WhatsApp) only if retention proves the need.

## Sequencing rationale

```
schema → resume→profile → ingest → retrieve → rerank → explain → digest
                                              ↓
                                   shortlist → intro → consent → invoice
                                              ↓
                                   tailoring → public jobs → MCP → SEO
```

Each arrow is a dependency. Building MCP before explanations exist produces an agent that can only repeat
job descriptions. Building SEO before the product retains produces traffic that bounces.

## What to measure at each gate

| Gate | Metric | Pass |
|---|---|---|
| G1 candidate loop | digest → open | > 30% |
| G1 candidate loop | digest → apply/intro | > 8% |
| G1 candidate loop | "not for me" | < 30% |
| G2 company loop | shortlist → intro request | > 25% |
| G2 company loop | intro → accept | > 40% |
| G3 trust | citation failure | < 1% |
| G3 trust | tailoring entity violations | 0 |
| G4 business | hires per 100 shortlists | > 2 |
| G4 business | fee collected / invoiced | > 85% |

If G1 fails, the product is wrong. If G2 fails, the supply/demand match is wrong. If G3 fails, the
explainability promise is fake. If G4 fails, the pricing or the market is wrong. Do not skip ahead.

## Team shape for this plan

- 1 backend/product engineer (API, matching, evals)
- 1 full-stack (Next.js app + email templates)
- 1 founder doing design-partner sales and candidate research
- Part-time ops for moderation and invoicing

That is the same shape as Elip (4 people), minus the surface sprawl. The plan is deliberately sized to it.

## Cut list (explicitly out of scope for 16 weeks)

- Mobile app, Chrome extension, WhatsApp, voice agent
- Interview scheduling, assessments, background checks
- Payroll, visa services, coaching marketplace
- Multi-language UI
- Sourced (non-user) candidate profiles
- Owned media network / comparison sites
- Auto-apply
- Multi-region deployment

Every item on this list is something Elip either built and retreated from, or built and took reputational
damage for. That is the most useful part of the reverse-engineering: the cut list is empirical.
