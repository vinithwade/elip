# 08 — Operations

This is the runbook for running Vela with real candidates and companies: schema changes,
configuration, workers, deploy, observability, backups, and the incidents that matter.

## 1. Architecture in production

```
browser / MCP client
        │  HTTPS
        ▼
  ┌──────────────┐        ┌──────────────────┐
  │  Vela API    │───────▶│ Postgres 16 +    │
  │  + web UI    │        │ pgvector          │
  └──────┬───────┘        └──────────────────┘
         │ queue / outbox          ▲
         ▼                         │
  ┌──────────────┐                 │
  │   Worker     │─────────────────┘
  └──┬────┬──────┘
     │    │
     ▼    ▼
  email  S3 + ATS/webhook + Stripe
```

One image, two process groups (`app`, `worker`), one Postgres. The API never sends email or
delivers an application inline; it writes a queue/outbox row and returns. That keeps request
latency independent of providers and makes every side effect replayable.

## 2. Configuration

All settings are environment variables (see `.env.example`). `ENV=prod` plus
`STRICT_PRODUCTION=true` makes `Settings.validate()` fail closed at startup. It refuses:

- default or short `JWT_SECRET` / `OTP_PEPPER`
- non-HTTPS `PUBLIC_BASE_URL` / `APP_BASE_URL`
- `EMAIL_BACKEND=log`
- `STORAGE_BACKEND=s3` without a bucket
- `BILLING_PROVIDER=stripe` without keys
- `LLM_PROVIDER`/`EMBEDDING_PROVIDER` values without their API keys
- open CORS or wildcard trusted hosts on a public deployment

Required secrets for a real deployment:

| Variable | Notes |
| --- | --- |
| `DATABASE_URL` | Managed Postgres with `vector`, `citext`, `pg_trgm` available |
| `JWT_SECRET`, `OTP_PEPPER` | ≥32 random chars, rotate with a forced re-login |
| `PUBLIC_BASE_URL`, `APP_BASE_URL` | `https://…`; used in OAuth issuer and links |
| `EMAIL_BACKEND`, `POSTMARK_TOKEN` | Or `smtp`/`ses`; `EMAIL_FROM` must be verified |
| `STORAGE_BACKEND=s3`, `S3_BUCKET`, `S3_REGION` | Server-side encryption on the bucket |
| `BILLING_PROVIDER=stripe`, `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET` | Webhook endpoint `/webhooks/stripe` |
| `LLM_PROVIDER`, `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` | Optional; `none` is deterministic |
| `EMBEDDING_PROVIDER`, `OPENAI_API_KEY` | `hash` is local/free; `openai` for real vectors |
| `ADMIN_EMAILS` | Comma-separated allowlist for `/admin` and `typ=admin` |
| `METRICS_TOKEN` | Required in production; `/metrics` requires `Authorization: Bearer …` |

## 3. Migrations

```bash
python -m vela.migrate            # apply pending migrations
python -m vela.migrate status     # applied / pending / checksum drift
python -m vela.migrate --to 0002  # stop after a version
python -m vela.migrate baseline   # mark an existing pre-migration DB as current
```

The runner takes a Postgres advisory lock, applies files in filename order, and records a
checksum per file in `schema_migration`. Editing an already-applied file is refused; add a new
numbered migration instead. Migrations are additive and safe to run before the new app version
starts; destructive changes need an expand/contract pair across two deploys.

Deploy order: run migrations as a release step (Fly `release_command`, or a Kubernetes Job),
then roll the app and worker. Never let two deploys race — the advisory lock serialises them,
but the release step should still be single-flight.

## 4. Workers and schedules

```bash
python -m vela.workers.runner                      # run forever
python -m vela.workers.runner --once               # drain ready jobs, then exit
python -m vela.workers.runner --kinds digest.run,email.outbox
```

Jobs are claimed with `SELECT … FOR UPDATE SKIP LOCKED`, so replicas scale horizontally. A
failed job backs off exponentially (5s, 10s, 20s … capped at 15m) until `max_attempts`, then
stays visible in `/admin/queue` with `last_error`.

The scheduler runs once per loop and inserts deduplicated rows:

| Kind | Cadence | Purpose |
| --- | --- | --- |
| `digest.run` | hourly | Build and deliver candidate digests |
| `email.outbox` | often | Drain transactional email |
| `application.deliver` | on demand | ATS/webhook write-back |
| `deletion.purge` | daily | Anonymise candidates past the grace window |
| `ingest.run` | per `job_source.interval_hours` | Pull Greenhouse/Lever boards (0 = manual only) |
| `maintenance` | hourly/daily | Expire OAuth codes, rate-limit rows, stale intros |
| `storage.check` | daily | Verify object-store reachability |

Run at least one worker in every environment that can accept a candidate action. Without a
worker the API still stores applications and introductions, but nothing is delivered.

### Company onboarding (invite-only)

Production company accounts are created by an operator, never by open signup:

1. `/admin/companies` → create the organisation.
2. Invite its first owner by email. The invite link is shown once and only a hash is stored.
3. The invitee signs in with an emailed OTP; that proves control of the invited inbox and
   provisions the `org_user` on acceptance. The link alone is not authority.

Revoke pending invites from the same page. `org_invite` rows expire; the maintenance sweep
clears stale ones. Open company signup (`POST /v1/orgs`) is dev-only and refused in prod.

### Candidate profile review

Every parsed resume creates an immutable `profile_version`. A snapshot must have
`confirmed_at` before it can enter a company shortlist or a digest. `/app/profile` shows the
extracted facts and source excerpt; corrections create a new confirmed version. After a new
resume upload the candidate sees “Check what we heard” until they review it. This is
intentional: an unreviewed guess must never look like a fact to a hiring company.

## 5. Health and metrics

- `GET /health` — 200 when the DB responds; reports configured storage/email/billing/LLM
  providers and version. Use it for the load-balancer check, not for deep diagnostics.
- `GET /metrics` — Prometheus: request count/latency by route/status, queue depth and failures,
  matches delivered, introductions requested/accepted, LLM spend.
- Every response includes `x-request-id`; the same id is in the structured JSON logs. Log
  search for the id is the first debugging step.

Suggested alerts:

| Signal | Threshold |
| --- | --- |
| `/health` failing | 2 consecutive checks |
| 5xx rate | >1% for 5 minutes |
| queue oldest ready job | >10 minutes |
| failed jobs | any `attempts >= max_attempts` in 15 minutes |
| email delivery errors | >5 in 15 minutes |
| Stripe webhook failures | any in 10 minutes |
| Postgres connections | >80% of the pool/limit |

## 6. Deploy

**Docker Compose (local/staging):**

```bash
cp .env.example .env
make up
docker compose exec api python -m vela.demo --match
```

Postgres is published on 5433 so it does not collide with a local server. The API container
applies migrations before serving; the worker shares the storage volume.

**Fly.io:**

```bash
fly launch --no-deploy --copy-config
fly postgres create --name vela-db
fly postgres attach vela-db
fly secrets set JWT_SECRET=... OTP_PEPPER=... \
  PUBLIC_BASE_URL=https://tryvela.ai APP_BASE_URL=https://tryvela.ai \
  EMAIL_BACKEND=postmark POSTMARK_TOKEN=... \
  BILLING_PROVIDER=stripe STRIPE_SECRET_KEY=... STRIPE_WEBHOOK_SECRET=... \
  STORAGE_BACKEND=s3 S3_BUCKET=... S3_REGION=... ADMIN_EMAILS=...
fly deploy
```

`fly.toml` runs `python -m vela.migrate` as a release command and defines separate `app` and
`worker` process groups. Point the Stripe webhook at `https://…/webhooks/stripe` and the
OAuth metadata is served automatically.

## 7. Backups and recovery

- **Postgres is the source of truth.** Enable provider PITR; additionally take a nightly
  `pg_dump` to a separate bucket/account. Test a restore quarterly.
- **Storage** holds original resumes and rendered PDFs. Enable bucket versioning and a
  lifecycle rule; object keys are application-generated, not user paths.
- **Queues are durable in Postgres.** After a restore, workers resume pending email,
  application delivery, and deletion work. Delivery handlers are idempotent; duplicates are
  preferable to loss.
- **Secrets** live in the platform secret store, not in `.env` on a server. Rotate
  `JWT_SECRET`/`OTP_PEPPER` by deploying the new value and accepting a one-time re-login (or
  run two secrets during a migration window if you need zero downtime).

## 8. Incident runbook

**Email provider outage.** Nothing is lost: `outbox` rows stay pending. Fix the provider
credentials, then run `python -m vela.workers.runner --kinds email.outbox --once` or wait for
the scheduler. Check `email_suppression` before resending.

**ATS/webhook outage.** Applications stay in `sent` with `delivery_error`; the queue retries
with backoff. Inspect `/admin/queue`; after fixing the endpoint, the retry is automatic. Do
not mark an application delivered by hand without confirming the ATS received it.

**Stripe webhook failures.** Invoices remain `issued`; the candidate/company can retry payment
from `/company/invoices`. Replay from the Stripe dashboard; handlers are idempotent by event.

**Queue backlog.** Add worker replicas (`WORKER_CONCURRENCY`, more instances). The queue is
SKIP LOCKED, so there is no leader election. If one kind is hot, run a dedicated worker with
`--kinds`.

**Database failover.** The app boots with a degraded `/health` instead of crashing; the
load balancer removes it. After failover, verify migrations (`status`) and that the worker
reconnects. In-flight requests fail; retries are safe because mutations are transactional.

**Suspected data exposure.** Revoke OAuth refresh tokens and web sessions (rotate
`JWT_SECRET`), rotate storage credentials/URLs, review `audit_log` and access logs by
`x-request-id`, then follow the privacy policy's breach process. Contact details are only in
`introduction` after consent, which bounds the blast radius.

## 9. Privacy operations

- `GET /v1/me/export` (or `/app/settings/export`) returns all candidate data as JSON.
- `DELETE /v1/me` (or `/app/settings/delete`) marks `delete_after`; the worker anonymises after
  `DELETION_GRACE_DAYS`. The candidate can cancel during the window.
- Anonymisation replaces email/name/resume text, deletes stored objects, and keeps
  de-identified match/billing rows so invoices and eval integrity survive.
- Email suppression is honoured by the outbox worker; transactional OTP mail bypasses
  marketing suppression only where legally required.

## 10. Security checklist before real users

- [ ] `ENV=prod`, `STRICT_PRODUCTION=true`, HTTPS base URLs
- [ ] New `JWT_SECRET` and `OTP_PEPPER` (not the dev values)
- [ ] `EMAIL_BACKEND` is a real provider; sender domain verified (SPF/DKIM/DMARC)
- [ ] `STORAGE_BACKEND=s3` with encryption and no public bucket policy
- [ ] Stripe live keys + webhook secret; test a real refund
- [ ] `ADMIN_EMAILS` restricted; `/admin` reachable only to operators
- [ ] `TRUSTED_PROXY_HEADERS=true` only behind a proxy that overwrites `X-Forwarded-For`
- [ ] `METRICS_TOKEN` set and `/metrics` scraped only from the internal network
- [ ] OAuth redirect URIs restricted (HTTPS or localhost only)
- [ ] Database backups and a tested restore
- [ ] Alerts wired for health, 5xx, queue age, failed jobs, webhook errors
- [ ] `python -m vela.evals --gate` green on the deployed commit
