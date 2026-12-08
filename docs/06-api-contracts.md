# 06 — API contracts

Base URL: `/v1`. JSON in, JSON out. Errors use RFC 7807 (`application/problem+json`).

Auth: `Authorization: Bearer <jwt>`. Three token types, encoded in `typ`:

| `typ` | Subject | Scope |
|---|---|---|
| `candidate` | `candidate_id` | own data only |
| `org_user` | `org_user_id` + `org_id` | own org's requisitions/introductions |
| `admin` | `admin_id` | ops, break-glass, audited |

Agent tokens (MCP) are `candidate` tokens with a reduced scope claim:
`scopes: ["jobs:read","profile:read","prefs:write","resume:write"]`. They never include `apply` or
`contact`. Remote MCP clients obtain a token through the OAuth 2.0 authorization-code + PKCE (S256)
flow described in §13.

Web sessions are the same JWT in an HttpOnly, SameSite=Lax cookie (`vela_session`) with `ch=web`.
Every browser form carries a CSRF token bound to the session `jti`; API tokens are never accepted
from cookies.

## 1. Auth

### `POST /v1/auth/otp/request`

```json
{ "email": "asha@example.com", "audience": "candidate" }
```

`audience` is `candidate` (default), `org`, or `admin`. Codes are stored and verified per audience,
so a candidate code cannot mint an org or admin session even for the same address.

`204`. Always 204 — never reveal whether the email exists. Rate limiting is layered: per identity
and per route scope (`RATE_LIMIT_AUTH_PER_HOUR`). Limited responses are `429` with `Retry-After`.

### `POST /v1/auth/otp/verify`

```json
{ "email": "asha@example.com", "audience": "candidate", "code": "481920" }
```

```json
{ "access_token": "…", "token_type": "bearer", "expires_in": 604800, "candidate": { "id": "…", "name": "Asha" } }
```

`401` on bad code; `OTP_MAX_ATTEMPTS` tries per code, then invalidate. Creates the candidate row on
first candidate verify. Org verification requires an existing `org_user`; admin requires an address
in `ADMIN_EMAILS`.

### `GET /v1/auth/dev-token?email=…`

Non-production only (`ENV` not `prod`). Returns a token for the demo candidate so scripts can run
without an inbox. Absent from production builds.

## 2. Candidate profile

### `GET /v1/me`

```json
{
  "id": "9f0c…",
  "name": "Asha Rao",
  "headline": "Backend engineer, 4 years",
  "location": { "city": "Pune", "country": "IN" },
  "searching": true,
  "digest": { "enabled": true, "hour": 7, "timezone": "Asia/Kolkata" },
  "profile_version": 7,
  "origin": "signed_up"
}
```

### `PATCH /v1/me`

Accepts `name`, `headline`, `searching`, `digest_enabled`, `digest_hour`, `timezone`. These are
account/settings fields, not profile facts. Resume-derived facts change only through
`POST /v1/me/profile/confirm`, which creates a new confirmed `profile_version` and invalidates
cached reranks for the old one.

### `DELETE /v1/me`

`202`. Schedules deletion after `DELETION_GRACE_DAYS` (default 7) and returns a deletion receipt.
`POST /v1/me/delete/cancel` reverses it while the grace window is open. `GET /v1/me/export`
returns the candidate's full JSON export immediately. At purge time PII is anonymised and
`profile_version`/match rows are retained in de-identified form for billing and eval integrity.

## 3. Resume

### `POST /v1/me/resume` (multipart)

Fields: `file` (pdf/docx, ≤ 5 MB). Response:

```json
{
  "resume_id": "…",
  "profile_version": 8,
  "parsed": { "titles": ["Backend Engineer"], "skills": ["Go","Postgres"] },
  "needs_confirmation": ["titles", "skills", "summary"]
}
```

Parsing is a proposal, not a fact. A new resume creates an immutable `profile_version` with
`confirmed_at = null`; it cannot enter a company shortlist or a digest until the candidate
reviews it. `GET /v1/me/profile` returns the latest snapshot plus
`confirmed`/`unconfirmed_preferences`, and `POST /v1/me/profile/confirm` accepts corrections:

```json
{
  "name": "Asha Rao",
  "headline": "Backend engineer",
  "location_text": "Pune, IN",
  "summary": "Backend engineer focused on Python APIs.",
  "titles": ["Backend Engineer", "Senior Backend Engineer"],
  "skills": ["Python", "Postgres", "FastAPI"]
}
```

Corrections create a new confirmed version with a fresh embedding. An empty body confirms the
existing snapshot in place. The latest version — not any earlier one — is what retrieval reads.

### `GET /v1/me/resume`

Returns base facts, versions, and the current rendered PDF URL (signed, short-lived).

### `GET /v1/me/resume/{resume_id}/original`

Returns a signed download URL (or a redirect) for the original upload. The object key is not a
public URL; local storage signs `expires` + `signature`, S3 uses a presigned URL.

### `POST /v1/me/resume/tailor`

```json
{ "job_id": "…" }
```

```json
{
  "version": 4,
  "ops": [
    { "id": "op_1", "op": "replace", "path": "experience[0].bullets[2]",
      "from": "Worked on payments", "to": "Owned the payments ledger (4M txns/day)",
      "status": "valid" },
    { "id": "op_2", "op": "tighten", "path": "summary", "status": "valid" }
  ],
  "dropped": [ { "op_id": "op_3", "reason": "introduces 'Kafka', not in base resume" } ]
}
```

### `POST /v1/me/resume/{resume_id}/versions/{version}/approve`

```json
{ "approved_op_ids": ["op_1","op_2"] }
```

Applies the approved subset, re-validates, renders PDF. Returns `{ "pdf_url": "…", "version": 5 }`.

## 4. Preferences

### `GET /v1/me/preferences`

```json
{
  "items": [
    { "id": "…", "kind": "comp_floor", "value": { "amount": 1800000, "currency": "INR" },
      "source": "chat", "confidence": 1.0, "is_hard": true, "confirmed_at": "2026-12-01T…" },
    { "id": "…", "kind": "remote", "value": { "mode": "hybrid" },
      "source": "inference", "confidence": 0.55, "is_hard": false, "confirmed_at": null }
  ]
}
```

### `POST /v1/me/preferences`

```json
{ "kind": "industry_exclude", "value": { "industries": ["gambling"] }, "is_hard": true }
```

A preference created with `is_hard: true` is auto-confirmed (the candidate just stated it). Inferred
preferences are written by the conversation worker with `source: "inference"` and `is_hard: false`.

### `POST /v1/me/preferences/{id}/confirm`

Promotes an inferred preference: sets `confirmed_at`, optionally `is_hard`. Required before it can filter.

### `DELETE /v1/me/preferences/{id}`

Sets `revoked_at`. History retained.

## 5. Matches and digest

### `GET /v1/me/matches?limit=20&before=…`

```json
{
  "items": [
    {
      "match_id": "…",
      "delivered_at": "2026-12-07T07:00:00Z",
      "job": {
        "id": "…", "title": "Senior Backend Engineer", "company": { "name": "Acme", "domain": "acme.com" },
        "location": "Remote (US)", "comp": { "min": 150000, "max": 190000, "currency": "USD" },
        "remote": "remote", "posted_at": "2026-12-05T…"
      },
      "reason": {
        "fit": [ { "text": "…", "evidence": { "source": "profile", "quote": "…" } } ],
        "gaps": [ … ],
        "verify": ["Compensation not listed"],
        "why_role_may_appeal": "…"
      },
      "feedback": "none"
    }
  ],
  "next_cursor": null
}
```

### `POST /v1/me/matches/{match_id}/feedback`

```json
{ "feedback": "not_for_me", "reason": "wrong_stack" }
```

Allowed: `interesting | not_for_me | hidden`. Feeds rerank tuning and preference suggestions. Never
shared with the company in identifying form.

### `GET /v1/me/introductions`

```json
{
  "items": [
    { "id": "…", "company": { "name": "Acme" }, "role": "Senior Backend Engineer",
      "state": "requested", "requested_at": "…", "expires_at": "…" }
  ]
}
```

### `POST /v1/me/introductions/{id}/respond`

```json
{ "accept": true }
```

`accept=true` → `accepted` then `contact_released`; company receives contact details and a
`consent_event` is written. `accept=false` → `declined`, no contact, company never learns why.

## 6. Jobs

### `GET /v1/jobs/{id}`

Public fields only; no candidate context. `404` if expired or flagged.

### `GET /v1/jobs?q=…&country=IN&remote=remote&limit=20`

Cursor pagination. Used by the MCP `search_jobs` tool and the public job pages.

## 7. Applications

### `POST /v1/me/applications`

```json
{ "job_id": "…", "resume_version_id": "…" }
```

Only allowed if `resume_version.approved_at` is set (or a previously approved version exists and
none is named). The application row is written first, then delivery happens out of band:

- Managed job (`job.managed = true`): state `sent`; an `application.deliver` queue job sends the
  approved resume to the company's ATS (Greenhouse Harvest) or signed webhook, recording
  `delivered_at` or `delivery_error`. A duplicate `(candidate_id, job_id)` returns the existing row.
- Unmanaged job: state `closed` and the response includes `apply_url` for the candidate to apply.

**No endpoint sends an unapproved resume.** Delivery retries from the durable queue; a provider
outage cannot lose an application.

## 8. Company

### `POST /v1/orgs`

```json
{ "name": "Acme", "domain": "acme.com", "email": "founder@acme.com" }
```

Creates org + first `org_user` and returns a token. **Dev-only** (`ENV` not `prod`); production
onboarding is invite-gated. `GET /v1/orgs/{id}` returns the org with ATS secrets masked, and
`PUT /v1/orgs/{id}/ats` configures webhook/Greenhouse delivery (owner only).

### `POST /v1/orgs/{org_id}/requisitions`

```json
{ "title": "Founding GTM Engineer", "raw_text": "We need someone who…", "location": "SF or remote US" }
```

```json
{
  "requisition_id": "…",
  "spec": { "must_have": […], "nice_to_have": […], "seniority": "mid", "comp": null },
  "needs_clarification": ["comp range", "visa sponsorship"],
  "shortlist_status": "pending_clarification"
}
```

If `needs_clarification` is non-empty, no shortlist is generated until
`POST …/requisitions/{id}/clarify` is called.

### `POST /v1/orgs/{org_id}/requisitions/{rid}/shortlist`

`202` → the generated shortlist in the body (synchronous in v1; an async job can keep the
same contract). Generates ≤ 10 candidates with reasons. Regenerating updates each
`(requisition_id, candidate_id)` row in place, so it is safe to call repeatedly.

```json
{
  "status": "ready",
  "generated_at": "…",
  "items": [
    {
      "candidate_id": "…",
      "display_name": "A. R.",
      "headline": "Backend engineer, 4y",
      "location": "Pune, IN (remote)",
      "fit": [ { "text": "…", "evidence": { "source": "profile", "quote": "…" } } ],
      "gaps": [ … ],
      "why_role_may_appeal": "…",
      "interest": "unknown"
    }
  ]
}
```

`interest` has exactly one legal non-unknown value (`accepted`), and it appears only after consent.

### `POST /v1/orgs/{org_id}/requisitions/{rid}/introductions`

```json
{ "candidate_id": "…" }
```

Creates `introduction` in `requested`. Returns `201` with `expires_at` (7 days). Does **not** reveal
contact details.

### `POST /v1/orgs/{org_id}/introductions/{id}/hired`

```json
{ "base_salary": 160000, "currency": "USD", "start_date": "2027-01-15" }
```

Moves `contact_released → hired`, writes the attribution ledger row, and creates a draft invoice at 10% of
base (or $3,300 flat for intern/equity/unpaid). `409` if the introduction is not in `contact_released`.

### `POST /v1/orgs/{org_id}/introductions/{id}/outcome`

```json
{ "outcome": "interview", "note": "onsite scheduled" }
```

Allowed after contact release: `interview | rejected | withdrawn | hired`. Records
`outcome_at`, sets `interview_at` for interview/hired, and writes an `intro_outcome` event. It
never changes consent — a rejection does not retract contact details the candidate released.

### `GET /v1/orgs/{org_id}/analytics`

Returns totals (shortlisted, intros requested, accepted, interviews, hires, declined), simple
conversion rates, per-requisition rows, and score-band buckets. This is the quality loop that
tells us whether higher-ranked candidates actually convert better.

### `GET /v1/orgs/{org_id}/invoices`

Read-only. Amount, status, due date, the introduction it came from.

### `POST /v1/orgs/{org_id}/invoices/{id}/pay`

Starts payment. With `BILLING_PROVIDER=fake` it returns a hosted fake-checkout URL; with
`stripe` it creates a Checkout Session. `POST /v1/orgs/{org_id}/invoices/{id}/refund`
refunds a paid invoice (10% fee model keeps the same 90-day window).
`GET /v1/orgs/{org_id}/invoices/{id}/pdf` renders the invoice.

### `POST /webhooks/stripe`

Verifies the Stripe signature (`Stripe-Signature`, timestamp tolerance), then marks the invoice
paid from `checkout.session.completed` / `payment_intent.succeeded`. Idempotent by event id.
`POST /billing/fake/{invoice_id}` handles the fake provider's return leg with a signed token.

## 9. Admin

All routes require `typ=admin`. Mutations write an `audit_log` row.

| Route | Purpose |
|---|---|
| `GET /v1/admin/sources` | adapter health, schedule, last run, error rate |
| `POST /v1/admin/sources` | create a source (`kind`, `name`, `config`, `ttl_hours`, `interval_hours`) |
| `PATCH /v1/admin/sources/{id}` | reconfigure or reschedule a source |
| `POST /v1/admin/sources/{id}/pause`, `…/resume` | stop/restart scheduled ingestion |
| `POST /v1/admin/sources/{id}/run` | manual ingest trigger |
| `POST /v1/admin/queue/{id}/requeue` | reset a finished/failed queue job and run again |
| `GET /v1/admin/audit` | audit log, filterable by action |
| `GET /v1/admin/orgs`, `POST /v1/admin/orgs` | list/create companies (invite-only onboarding) |
| `POST /v1/admin/orgs/{id}/invites` | invite an owner/member; emails a one-time link |
| `GET /v1/admin/invites`, `DELETE /v1/admin/invites/{id}` | list/revoke pending invites |
| `GET /v1/admin/jobs?status=flagged` | moderation queue |
| `POST /v1/admin/jobs/{id}/flag` | hide a spam/expired job |
| `POST /v1/admin/jobs/{id}/restore` | restore a flagged job |
| `GET /v1/admin/metrics` | delivery, consent, queue and spend counters |

The browser equivalents are `/admin`, `/admin/sources`, `/admin/companies`, `/admin/jobs`,
`/admin/queue`, and `/admin/audit`.

## 10. Webhooks (company)

Delivery is `POST`ed to the org's registered endpoint with an HMAC-SHA256
`X-Vela-Signature` over the raw body, a timestamp header, an idempotency key, retries from the
queue, and SSRF protection (private/loopback/link-local addresses are refused). Payloads:

- `application.delivered` — approved resume + application id
- `introduction.accepted` — contact details only after consent
- `invoice.issued`, `invoice.paid`, `invoice.refunded`

## 11. Web surfaces

Server-rendered HTML with Jinja2; the JSON API remains the integration surface. Authentication is
the email OTP flow and an HttpOnly session cookie, with CSRF on every mutation.

| Path | Surface |
|---|---|
| `/` | marketing/landing, legal links |
| `/login`, `/login/verify` | OTP request and verification (`audience` selector) |
| `/app`, `/app/jobs/{id}` | digest and job detail with cited reasons |
| `/app/preferences` | confirmed vs inferred preferences, confirm/revoke |
| `/app/profile` | “what we heard”: review/correct and confirm parsed facts |
| `/app/resume` | upload, tailor, approve, PDF |
| `/app/introductions`, `/app/applications` | consent and application state |
| `/app/settings` | digest settings, connected apps, export, delete |
| `/company`, `/company/requisitions/{id}` | requisition, clarify, shortlist, introduce |
| `/company/introductions`, `/company/analytics` | consent status, outcomes, conversion by score |
| `/company/invoices` | invoice, pay/refund/PDF |
| `/company/settings` | ATS/webhook delivery settings |
| `/company/join?token=…` | operator-issued invite landing page |
| `/admin`, `/admin/sources`, `/admin/companies` | operations, ingestion, invite-only onboarding |
| `/admin/jobs`, `/admin/queue`, `/admin/audit` | moderation, queue/requeue, audit trail |
| `/privacy`, `/terms`, `/billing/fake/{id}` | legal and fake checkout |
| `GET /health`, `GET /metrics` | liveness/readiness and Prometheus |

`GET /v1/files/{key}` is the signed local-storage download endpoint. For S3 the API returns
presigned URLs instead.

## 12. OAuth 2.0 and MCP

Remote MCP clients use an authorization-code flow with PKCE S256:

- `GET /.well-known/oauth-authorization-server` and
  `GET /.well-known/oauth-protected-resource` — discovery metadata (issuer, endpoints, `S256`).
- `POST /oauth/register` — dynamic client registration (name + redirect URIs; only HTTPS or
  `http://localhost` callbacks).
- `GET/POST /oauth/authorize` — candidate consent page; consent is remembered per client+scope.
- `POST /oauth/token` — code exchange with `code_verifier`; tokens are short-lived access tokens
  plus rotating refresh tokens.
- `POST /oauth/revoke` — revoke a refresh token; `/app/settings` exposes the same action.

Scopes are `jobs:read`, `profile:read`, `prefs:write`, `resume:write`. There is no apply or
contact scope, so an agent cannot submit an application or reveal contact details. `POST /mcp`
accepts the access token as a bearer and implements JSON-RPC `initialize`, `tools/list`, and
`tools/call`; `GET /.well-known/mcp/server-card.json` describes the server.

## 13. Error format

```json
{
  "type": "https://vela.example/problems/preference-not-confirmed",
  "title": "Preference must be confirmed",
  "status": 422,
  "detail": "Inferred preferences cannot be used as hard filters.",
  "instance": "/v1/me/preferences/…"
}
```

Status codes: `400` malformed, `401` unauthenticated, `403` wrong scope/owner, `404` missing or expired,
`409` state conflict, `422` validation, `429` rate limit, `503` degraded.

## 14. Contract tests

`tests/test_contracts.py` snapshots each response model. Any field rename is a breaking change and needs a
version bump or an additive migration. The MCP tool schemas are generated from the same Pydantic models so
the agent surface cannot drift from the HTTP surface.
