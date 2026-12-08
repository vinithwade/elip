# Vela — a reverse-engineered, rebuilt hiring system

Two things live in this repo:

1. **Research.** A source-backed reconstruction of [Elip](https://tryelip.ai) — what it
   actually is, how it is built, how it makes money, and where the seams are.
2. **Vela.** A working target system designed from scratch around the thesis Elip is
   selling, with the parts I think are wrong or fragile removed. It runs end to end on a
   laptop with no API keys.

> The point is not to clone Elip. It is to separate the *idea* (two-sided, explainable,
> consent-gated matching) from the *implementation choices* (public-profile sourcing, an
> owned comparison-site network, campus mass mail, a polyglot backend at four people) and
> build the former properly.

---

## Read the research first

| Document | What it covers |
| --- | --- |
| [`docs/01-reverse-engineered-elip.md`](docs/01-reverse-engineered-elip.md) | Evidence-based reconstruction: surface map, backend topology, pricing, GTM, risks |
| [`docs/02-target-architecture.md`](docs/02-target-architecture.md) | Vela: goals, context/container diagrams, service boundaries, trust boundaries |
| [`docs/03-data-model.md`](docs/03-data-model.md) | Entity map, lifecycles, why each table exists, retention and scoping |
| [`docs/04-matching-and-evals.md`](docs/04-matching-and-evals.md) | Filters → hybrid retrieval → rerank → cited explanations → novelty gate; eval suites |
| [`docs/05-cost-and-scaling.md`](docs/05-cost-and-scaling.md) | Unit economics (~$0.0042/candidate/day), per-hire margin, caching, reliability |
| [`docs/06-api-contracts.md`](docs/06-api-contracts.md) | The full `/v1` contract this code implements |
| [`docs/07-build-plan.md`](docs/07-build-plan.md) | 16-week, 4-phase plan with exit tests and a deliberate cut list |
| [`docs/08-operations.md`](docs/08-operations.md) | Configuration, migrations, workers, health/metrics, deploy, backups, incident runbook |

The short version of the reconstruction: Elip is YC W25, formerly **Tejas AI**, operated by
**Freshview Innovations, Inc.**, founded by **Gaurav Luhariwala**, ~$500k raised, four
people. Its candidate-facing API is `alumini-api.tryelip.ai` backed by a
`tejas-alumni-api` deployment on Supabase, with a Go API, Python agents, S3 resumes,
OpenSearch, an MCP server at `mcp.tryelip.ai`, a Next.js marketing site on Vercel behind
Cloudflare, and a Vite/React app. It charges **10% of first-year base** (or **$3,300 flat**
for interns) with a three-month refund window. The candidate side is free; companies pay on
hire.

---

## Quickstart

### Option A — Docker (recommended)

```bash
cp .env.example .env
make up                 # postgres (pgvector) + API + digest worker
```

The database is published on **5433** to avoid colliding with a local Postgres. The API
container applies versioned migrations (`python -m vela.migrate`) before it starts serving,
and the worker container shares the same volume. Seed and run the digest inside the API
container:

```bash
docker compose exec api python -m vela.demo --match
```

Then open:

- Product UI: <http://localhost:8000/> (candidate and company pages)
- API docs: <http://localhost:8000/docs>
- Health: <http://localhost:8000/health>
- Metrics: <http://localhost:8000/metrics>

To start fresh: `docker compose down -v && make up`.

### Option B — local Python + a local Postgres

Requires Python 3.11+ and a Postgres with `vector`, `citext`, and `pg_trgm` (Homebrew's
`pgvector` works). Example using a local cluster on 5432:

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"

createdb vela
export DATABASE_URL=postgresql://$USER@localhost:5432/vela
export PYTHONPATH=src
export ENV=dev
export JWT_SECRET=dev-secret

# Applies db/migrations/*.sql in order and records checksums. Re-running is a no-op.
.venv/bin/python -m vela.migrate

.venv/bin/python -m vela.demo --match
.venv/bin/uvicorn vela.main:app --reload --port 8000
```

The migration runner creates the `vector`, `citext`, and `pg_trgm` extensions itself, so
the database only needs permission to install them. Run the worker in a second terminal
for digests, email, application delivery and deletion:

```bash
.venv/bin/python -m vela.workers.runner
```

`make` targets use `DB_URL=postgresql://vela:vela@localhost:5433/vela`; override it
(`make db DB_URL=postgresql://…`) if you are not using the Compose database.

### See the product do its thing

`python -m vela.demo --match` seeds a candidate and ten jobs, then runs one real digest
through retrieval, reranking, cited explanations, and delivery:

```
seeded: 10 new jobs, candidate 865e78cb-…

digest run: {'status': 'ok', 'retrieved': 8, 'ranked': 8, 'delivered': 4,
             'citation_errors': 0, 'model': 'local-heuristic'}

1. Senior Backend Engineer — Acme Pay  (score 0.95)
   + The role uses python, which is already in your background.
   + The role uses postgres, which is already in your background.

2. Backend Engineer — Lattice Labs  (score 0.83)
   + The role uses python, which is already in your background.
   + The role uses postgres, which is already in your background.
   ? Compensation is not listed
```

That output is produced with `LLM_PROVIDER=none` and `EMBEDDING_PROVIDER=hash`. Swap in an
OpenAI or Anthropic key and the same pipeline calls a real model through a single gateway;
nothing else changes.

---

## How it is put together

```
                       ┌────────────────────────────────────────────┐
  candidate (web/app)  │  FastAPI  /v1/me, /v1/auth, /mcp            │
  company (web)  ─────►│  scoped JWT · RFC 7807 errors · OpenAPI     │
  admin/ops            │  /v1/orgs, /v1/admin, /v1/jobs              │
                       └───────────────┬────────────────────────────┘
                                       │ asyncpg pool
                       ┌───────────────▼────────────────────────────┐
                       │  Postgres 16 + pgvector                    │
                       │  candidate/profile/preference/resume       │
                       │  company/job/source/requisition            │
                       │  match_result/introduction/application     │
                       │  consent/audit/invoice/event/outbox        │
                       └───────────────┬────────────────────────────┘
                                       │
        ┌──────────────────────────────┼──────────────────────────────┐
        │                              │                              │
  ┌─────▼──────────────┐   ┌───────────▼─────────────┐   ┌────────────▼───────────┐
  │ digest pipeline    │   │ company shortlist       │   │ ingestion + outbox     │
  │ filters → retrieval│   │ role spec → retrievals  │   │ Greenhouse/Lever       │
  │ → rerank → explain │   │ → rerank → cited fit    │   │ → normalize → embed    │
  │ → novelty gate     │   │ → introduce (consent)   │   │ → expire; email worker │
  └─────┬──────────────┘   └───────────┬─────────────┘   └────────────┬───────────┘
        │                              │                              │
        └──────────────► LLM gateway (optional, one schema, cache, cost log) ◄─┘
```

- **One language.** Python/FastAPI, Postgres, and a single worker. No Go/Python split, no
  separate search cluster, no premature mobile app. Vector search is pgvector until the
  corpus proves otherwise.
- **One model boundary.** Every LLM call goes through `llm/gateway.py`: versioned prompt,
  JSON-schema-ish validation, content-hash cache in `llm_cache`, retries, and per-call cost
  written to the partitioned `event` table.
- **Two directions, one matcher.** Candidate→job produces a digest; company→candidate
  produces a shortlist. Both reuse the same retrieval, reranker, and citation validator.

---

## The invariants that matter

These are enforced in code, not just documented:

1. **Hard filters come only from confirmed preferences.** An unconfirmed or low-confidence
   preference never excludes a job (`matching/filters.py`, tested).
2. **Every claim carries a verbatim citation.** `validate_reason()` drops any `fit` or
   `gaps` bullet whose quote does not appear in the job text or the candidate's own
   profile. A match with zero surviving, valid `fit` bullets is not delivered.
3. **Unknowns become questions, not assumptions.** Missing comp, remote mode, or seniority
   adds a `verify` item instead of a guess.
4. **Contact is never exposed until the candidate accepts.** The only state that releases
   an email is `contact_released`; company shortlists show `contact: null` until then.
5. **Agents cannot apply or contact.** The MCP server exposes search, read, preference
   edits, tailoring previews, and approved-resume export — and explicitly refuses
   `apply`, `contact_company`, `send_email`, `delete_profile`.
6. **Tailoring cannot invent experience.** Every proposed edit is validated against the
   source resume: new employers, new numbers/years, and padding are dropped before a human
   sees the diff (`matching/tailor.py`, tested).
7. **Every consequential action is audited.** `audit_log` records admin and company
   actions; `consent_event` records what the candidate agreed to; the outbox makes email
   delivery replayable.

---

## Repository map

```
db/migrations/                Versioned SQL: 0001_init, 0002_production (checksummed)
src/vela/
  config.py                   Env-driven settings; production validate() fails closed
  migrate.py                  Advisory-locked migration runner (status/baseline/--to)
  db.py                       asyncpg pool, transactions, pgvector helpers
  security.py                 OTP hashing, scoped JWTs, channels, require_* guards
  session.py                  HttpOnly web sessions, CSRF bound to the token jti
  errors.py                   RFC 7807 JSON + HTML error pages
  rate_limit.py               Postgres fixed windows, HMAC keys, trusted-proxy opt-in
  queue.py                    Durable job queue (FOR UPDATE SKIP LOCKED), backoff
  storage.py                  Local HMAC-signed URLs or S3 presigned URLs
  email.py                    log / Postmark / SMTP / SES providers
  notifications.py            Transactional templates + suppression + outbox
  oauth.py                    OAuth 2.0 auth-code + PKCE S256, refresh rotation
  billing.py                  Fake and Stripe checkout/webhooks/refunds
  privacy.py                  Full JSON export, two-step deletion, anonymisation
  ats.py                      Greenhouse Harvest + signed webhook write-back
  observability.py            Request IDs, JSON logs, Prometheus metrics
  embeddings.py               hash embeddings (local) or OpenAI; profile/job text
  resume_parse.py             PDF/DOCX/text extraction + shallow fact proposal
  pdf.py                      Deterministic resume and invoice PDF rendering
  main.py                     App, middleware, routers, /health, /metrics
  demo.py                     Seed + one end-to-end digest
  api/                        auth, candidate, jobs, company, admin, files, mcp
  services/                   Resume storage/tailoring and application delivery
  web/                        Server-rendered Jinja UI (render.py + routes.py + templates/)
  matching/
    filters.py                Pure-SQL hard filters with numbered params
    retrieval.py              BM25 + vector RRF, candidate pool
    rerank.py                 LLM or heuristic ranking with pool hashing
    explain.py                Cited explanations + entity blocker
    reasons.py                Citation validator, introduced-entity detector
    digest.py                 Candidate digest orchestrator + novelty gate
    digest_email.py           Digest rendering
    shortlist.py              Company shortlist generation
    role_spec.py              Requirement extraction + clarification questions
    tailor.py                 Edit proposal, validation, deterministic apply
  ingest/                     Greenhouse/Lever adapters, dedupe, expiry
  llm/                        prompts (versioned), gateway, pricing
  evals/                      Offline correctness suites + --gate persistence
  workers/runner.py           Queue handlers + scheduler + --once/--kinds
docs/                         Research, target design, and operations runbook
scripts/                      API smoke (`smoke.py`) and browser/OAuth smoke (`web_smoke.py`)
tests/                        Unit tests; no database required
```

---

## API surface

| Area | Routes |
| --- | --- |
| Web | `/` marketing, `/login` + `/login/verify` email OTP, `/app/*` candidate pages, `/company/*` company pages, `/admin/*` operations pages |
| Auth | `POST /v1/auth/otp/request`, `POST /v1/auth/otp/verify` (plus dev-only `/v1/auth/dev-token`) |
| Candidate | `GET/PATCH/DELETE /v1/me`, `POST /v1/me/resume`, `POST /v1/me/resume/tailor`, approve + PDF export, preferences + confirm, `GET /v1/me/matches`, feedback, introductions, applications, export/delete |
| Jobs | `GET /v1/jobs`, `GET /v1/jobs/{id}` — public, no candidate context, no PII |
| Company | org signup (dev-only), requisitions + clarify + shortlist, introductions, report hire → invoice, invoices, ATS/webhook settings |
| Admin | sources + run ingestion, flagged jobs, queue inspector, metrics |
| Files | `GET /v1/files/{key}` — short-lived signed local download |
| OAuth | `/oauth/register`, `/oauth/authorize`, `/oauth/token`, `/oauth/revoke`, `/.well-known/oauth-authorization-server`, `/.well-known/oauth-protected-resource` |
| MCP | `POST /mcp` (JSON-RPC 2.0; initialize, tools/list, tools/call), server card |
| Ops | `GET /health`, `GET /metrics` (optional bearer token); `POST /webhooks/stripe` |

The full request/response contract, error codes, and state machines are in
[`docs/06-api-contracts.md`](docs/06-api-contracts.md). Deployment and runbook details are
in [`docs/08-operations.md`](docs/08-operations.md).

---

## Elip vs. Vela — what changed and why

| Decision | Elip (observed) | Vela | Why |
| --- | --- | --- | --- |
| Sourcing | Public profiles scraped into a supply pool | Opt-in candidates only | Consent is the product; scraped supply creates legal and trust debt |
| Growth | Comparison-site network + campus mass mail | Direct candidate product + company referrals | Cheap attention that poisons the brand is not cheap |
| Stack | Go API + Python agents + OpenSearch + MCP + SPA | Python + Postgres/pgvector + worker | One team, one deploy, one debugger |
| Search | Dedicated search cluster | pgvector + Postgres FTS (RRF) | At 10k–100k jobs this is plenty; revisit at real scale |
| Pricing | 10% / $3,300 intern, 3-month refund | Same shape, invoice on reported hire | The model is fine; the delivery is what needs work |
| Explanations | Unclear / model-generated | Verbatim-cited, validated, dropped if uncited | "Why this match" is the differentiator or it is noise |
| Company access | Unclear | Contact only after candidate accepts | One gate removes most of the creepy-recruiter failure mode |
| Agents | MCP server exists | MCP with an explicit no-write boundary | Useful integration without delegating consent |

---

## What is real, and what is deliberately thin

**Real and exercised:** versioned migrations; email OTP with audience-scoped codes and
web sessions; CSRF; candidate profile/preferences; resume upload → parse → embed; an explicit
“what we heard” profile review that gates company visibility and digests; tailoring
propose/validate/approve/PDF; hard filters; hybrid retrieval; rerank; citation validation;
digest generation + novelty gate; company requisition → shortlist → introduction → hire →
invoice; post-contact outcome recording with hiring analytics; invite-only company onboarding
with emailed owner invites; fake and Stripe billing paths; application delivery to a signed
webhook or Greenhouse; admin source CRUD/scheduling, queue inspector with requeue, company
invites, and an audit-log view; OAuth 2.0 PKCE for remote MCP; MCP JSON-RPC with a no-apply
boundary; durable Postgres queue + scheduler; local or S3 storage with signed URLs; privacy
export and two-step deletion; rate limiting; structured logs and Prometheus metrics; demo
seed; 81 unit tests, an offline eval gate, and two live smoke suites (36 API checks, 73
browser/OAuth/company checks).

**Deliberately thin or bring-your-own in production:**

- The default `EMAIL_BACKEND=log` prints OTPs and notifications. Set Postmark, SMTP, or SES
  before real users; `Settings.validate()` refuses `log` in production by default.
- The default `STORAGE_BACKEND=local` writes under `.data/storage`. Set `s3` with an
  encrypted bucket for production.
- The default `BILLING_PROVIDER=fake` completes the pay/refund loop with no card. `manual` keeps
  invoices payable by bank transfer and is the production mode when no Stripe account exists. Stripe
  Checkout and webhook verification are implemented; set the Stripe keys to use them.
- `LLM_PROVIDER=none` and `EMBEDDING_PROVIDER=hash` are deterministic and free. Set
  `openai`/`anthropic` and `openai` embeddings for model quality; the gateway, cache,
  validators, and eval gate stay the same.
- Resume fact extraction is regex-based in offline mode. A production deployment can swap
  in a schema-constrained model call. Parsed snapshots are immutable and the candidate must
  confirm the latest one before it can influence company shortlists or digests.
- Ingestion ships Greenhouse and Lever adapters. Scheduling and rate limits run through the
  queue; add new sources behind the same `ingest/base.py` interface.
- Company onboarding is invite-only: an operator creates the org and invites its first
  owner; the emailed OTP proves inbox control and provisions the `org_user` on acceptance.
  Dev-only open signup remains for smoke tests and demos.
- Search is pgvector + Postgres FTS. Revisit only when the corpus or query load proves it.

---

## Tests

```bash
PYTHONPATH=src .venv/bin/python -m pytest -q          # 81 passed, no DB needed
.venv/bin/ruff check src tests scripts
PYTHONPATH=src .venv/bin/python -m vela.evals --local --gate   # offline eval gate

# with the API running against a seeded database (ENV=dev):
make smoke                                            # 36 API checks
make web-smoke                                        # 73 browser/OAuth/company checks
```

Unit coverage focuses on the parts where a bug becomes a trust failure: SQL filter
construction (param numbering, ignored unconfirmed preferences, null-safe comp/industry),
citation validation (verbatim quotes, unknown sources, missing-comp verification), entity
blocking in resume edits (new employers, new numbers, padding, replacement fragments),
hash-embedding determinism/similarity, role-spec parsing, OAuth PKCE and redirect validation,
HMAC-signed storage URLs, Stripe/fake webhook signatures and refunds, outbound peer-IP
pinning against DNS rebinding, CSRF/session binding, production config fail-closed rules,
metrics auth, security headers and request-size limits, notification privacy, profile-review
gating, admin audit attribution and queue requeue, and API/MCP contracts.

`scripts/smoke.py` drives the JSON API: dev token, profile, matches, resume upload →
profile confirmation → tailor → approve → PDF, application, public jobs, org signup,
requisition, shortlist generation (including regeneration idempotency), introduction with
contact hidden before consent and released after, hire → invoice, MCP search and the
refusal to apply, and the admin-role boundary.

`scripts/web_smoke.py` drives the browser surfaces with real cookies and CSRF: landing and
legal pages, OTP login, every candidate page including “what we heard” confirmation,
dynamic client registration, OAuth consent → PKCE token exchange → authenticated MCP call
→ refresh rotation → connected-app revocation, companion company login, requisition and
shortlist pages, introduction acceptance, outcome recording and analytics, hire, invoice
PDF, fake payment, refund, admin company creation + owner invite (including acceptance and
provisioning), source create/pause/resume, audit log, and logout.

---

## Configuration

See [`.env.example`](.env.example). Defaults are chosen so the demo runs offline; production
set `ENV=prod` and `STRICT_PRODUCTION=true` so `Settings.validate()` refuses weak values.

| Variable | Default | Notes |
| --- | --- | --- |
| `ENV` | `dev` | Non-dev disables `/v1/auth/dev-token`, open org signup, and the fixed OTP |
| `DATABASE_URL` | `…localhost:5433/vela` | Compose database |
| `JWT_SECRET` / `OTP_PEPPER` | dev values | Must be ≥32 chars and non-default in prod |
| `PUBLIC_BASE_URL` / `APP_BASE_URL` | `localhost:8000` | Must be `https://` in prod; used in links and OAuth issuer |
| `EMAIL_BACKEND` | `log` | `log`, `postmark`, `smtp`, `ses`; `log` is refused in prod |
| `EMAIL_FROM` / `EMAIL_REPLY_TO` | `matches@vela.local` | Sender identity |
| `STORAGE_BACKEND` | `local` | `local` or `s3`; S3 requires `S3_BUCKET` |
| `STORAGE_URL_TTL_SECONDS` | `900` | Signed download lifetime |
| `BILLING_PROVIDER` | `fake` | `fake`, `manual`, or `stripe`; `manual` issues invoices without online payment, Stripe requires keys |
| `LLM_PROVIDER` | `none` | `none` → deterministic heuristics; `openai`/`anthropic` → gateway |
| `EMBEDDING_PROVIDER` | `hash` | `hash` is local and free; `openai` for real vectors |
| `RATE_LIMIT_PER_MINUTE` | `180` | General API/browser limit |
| `RATE_LIMIT_AUTH_PER_HOUR` | `30` | OTP issuance/verification per identity |
| `TRUSTED_PROXY_HEADERS` | `false` | Only enable behind a proxy that overwrites `X-Forwarded-For` |
| `DIGEST_TOP_K` | `4` | Matches per digest |
| `MIN_MATCH_SCORE` | `0.55` | Delivery floor; below this, silence is better |
| `JOB_FRESHNESS_DAYS` | `7` | Stale postings are excluded from retrieval |
| `DELETION_GRACE_DAYS` | `7` | Window before anonymisation; export is immediate |
| `WORKER_CONCURRENCY` / `WORKER_POLL_SECONDS` | `4` / `3` | Worker throughput and idle poll |
| `METRICS_TOKEN` | empty | Required in production; `/metrics` then requires `Authorization: Bearer …` |

---

## Operations

**Migrations.** `python -m vela.migrate` applies `db/migrations/*.sql` in order under an
advisory lock, records checksums in `schema_migration`, and refuses to re-apply an edited
file. `status` lists applied/pending; `baseline` marks a pre-migration database;
`--to 0002` stops at a version. Compose applies migrations at API boot; Fly runs them as a
release command; multi-replica deploys should run the command as a separate release step.

**Worker.** `python -m vela.workers.runner` claims jobs with
`SELECT … FOR UPDATE SKIP LOCKED`, retries with capped exponential backoff, and schedules
hourly digests, outbox email, deletion purges, ingestion and maintenance sweeps with dedupe
keys. `--once` drains what is ready and exits; `--kinds digest.run,email.outbox` restricts
the loop for debugging or isolated scaling.

**Health and metrics.** `GET /health` reports database connectivity plus the configured
storage/email/billing/LLM providers. `GET /metrics` exposes request counts/latency, queue
depth, matches delivered, introductions accepted, and LLM spend. Every request gets an
`x-request-id` echoed in the response and in structured logs.

**Deploy.** `Dockerfile` is a non-root image with a healthcheck. `docker-compose.yml` runs
Postgres/pgvector, the API and the worker with a shared storage volume. `fly.toml` defines
separate `app` and `worker` process groups, a release-time migration, and secret-backed
production settings. CI (`.github/workflows/ci.yml`) runs lint, 81 unit tests, the offline
eval gate, a fresh migration, seed, both smoke suites, queue drain, and ops-surface checks.

**Backups and recovery.** Postgres is the source of truth; back it up with the provider's
PITR or `pg_dump`. Storage objects are content-addressed by application keys; S3 lifecycle
rules handle deletion backstops. Email and application delivery are durable in `outbox`
and `job_queue`, so a provider outage retries instead of losing work.

---

## Where I would go next

1. **Grow the eval corpus from real outcomes.** The offline gate now includes labelled
   recruiter accept/reject cases and the product records interview/hire outcomes. Export a
   de-identified, consented slice of those outcomes into the gate so every model and prompt
   change is measured against hiring signal, not only correctness.
2. **Calibrate match scores against outcomes.** The company analytics page shows conversion
   by score band. Once there is enough volume, fit a calibrator so a 0.8 means the same
   thing across roles; keep the raw score for explanations and never turn it into a filter.
3. **Replace heuristics with one small model.** Keep the gateway, cache, validators and eval
   gate; swap the offline path. The deterministic path stays as the test oracle.
4. **Operational hardening for real traffic.** Load-test ingestion and digest fan-out,
   practice a Postgres restore, and add per-provider circuit breakers once real ATS and email
   traffic exists.
5. **Only then** add the surfaces Elip has (mobile, voice, WhatsApp) — after the core loop
   proves it converts.
