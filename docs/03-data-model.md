# 03 — Data model

Schema: versioned migrations in [`db/migrations/`](../db/migrations/) —
[`0001_init.sql`](../db/migrations/0001_init.sql) (core domain) and
[`0002_production.sql`](../db/migrations/0002_production.sql) (sessions, queue, rate limits,
OAuth, billing/ATS columns, deletion and suppression). This document explains the *why*
behind it. Apply them with `python -m vela.migrate`; the runner records checksums.

## 1. Entity map

```mermaid
erDiagram
    CANDIDATE ||--o{ PROFILE_VERSION : has
    CANDIDATE ||--o{ PREFERENCE : states
    CANDIDATE ||--o{ RESUME : uploads
    RESUME ||--o{ RESUME_VERSION : versions
    CANDIDATE ||--o{ CONVERSATION : talks
    CONVERSATION ||--o{ MESSAGE : contains

    COMPANY ||--o{ JOB : posts
    JOB_SOURCE ||--o{ JOB : supplies
    JOB ||--o{ MATCH_RESULT : matched

    ORG ||--o{ ORG_USER : has
    ORG ||--o{ REQUISITION : opens
    REQUISITION ||--o{ MATCH_RESULT : shortlists

    CANDIDATE ||--o{ MATCH_RESULT : receives
    REQUISITION ||--o{ INTRODUCTION : requests
    CANDIDATE ||--o{ INTRODUCTION : consents
    INTRODUCTION ||--o| INVOICE : bills

    CANDIDATE ||--o{ APPLICATION : submits
    CANDIDATE ||--o{ CONSENT_EVENT : grants
```

## 2. The five tables that matter

### `preference` — provenance is the whole point

```sql
kind        pref_kind      -- location | comp_floor | industry_exclude | ...
value       jsonb          -- typed payload, validated in app layer
source      profile_source -- resume | chat | inference | import | manual
confidence  numeric(3,2)
is_hard     boolean
confirmed_at timestamptz
```

Rules enforced by the schema and the service layer:

- `is_hard = true` **requires** `confirmed_at`. You cannot silently filter on a guess.
- `source = 'inference'` starts at `confidence < 0.8`, `is_hard = false`, and is surfaced in the UI as
  "We assumed you want remote — is that right?".
- Revoking a preference sets `revoked_at`; history is never deleted (needed for audit and for
  understanding why a match disappeared).

This single design choice prevents the most common AI-product failure: confidently excluding the
right job because the model inferred a constraint from a sentence.

### `job` — freshness and dedupe are columns, not jobs

- `content_hash` on normalized title/company/location/description. Unchanged ⇒ only `last_seen_at`
  moves. This makes re-crawls cheap and keeps `first_seen_at` truthful.
- `status` is explicit (`active | expired | closed | flagged`). Nothing is hard-deleted; a job that
  disappears from a source becomes `expired`, and the UI can say so.
- `search` is a generated `tsvector`; `embedding` is a `vector(1536)` with HNSW. Hybrid retrieval reads
  both in one query.
- `unique (canonical_url)` prevents the same role arriving from a board and an ATS.

### `match_result` — every recommendation is a row

- `direction` distinguishes candidate→job from role→candidate; a check constraint enforces exactly one
  target.
- `reason jsonb` stores the structured explanation (`fit[]`, `gaps[]`, `verify[]`,
  `why_role_may_appeal`), not a prose blob. That makes reasons testable and localizable.
- `prompt_version` + `model` are stored with the row, so a regression can be traced to a prompt change.
- `feedback` closes the loop: `interesting | not_for_me | applied | hidden`. This is the training signal
  for preference updates and rerank weights.

### `introduction` — the money and consent object

The state machine is the product's legal spine:

```
suggested → requested → accepted → contact_released → hired → invoiced → paid
                     ↘ declined / expired
```

- `contact_released` is the *only* state that grants access to email/phone. The API checks state, not a
  boolean.
- The row is the attribution record: `requested_at` starts the 12-month fee clock, `released_at` proves
  consent, `hired_at` triggers the invoice.
- Unique `(requisition_id, candidate_id)` prevents double introductions.

### `consent_event` — append-only

Never update a consent row. Every grant/revoke is a new row with scope, IP, and user agent. This is what
you show a regulator, and what you replay when a candidate says "I never agreed to that."

## 3. Lifecycles

### Job

```mermaid
stateDiagram-v2
    [*] --> active: ingested
    active --> expired: not seen within source TTL / URL 404
    active --> closed: source says closed
    active --> flagged: moderation or spam signal
    expired --> active: seen again with new hash
    closed --> [*]
    flagged --> [*]
```

### Application

```mermaid
stateDiagram-v2
    [*] --> draft
    draft --> approved: candidate approves resume
    approved --> sent: Elip sends (company on platform)
    approved --> closed: candidate applies themselves
    sent --> viewed
    sent --> rejected
    sent --> closed
```

### Match / digest

A match is created, then either delivered (digest) or expires. A candidate must never receive the same
job twice in 14 days, nor a job they applied to or hid.

## 4. Indexing strategy

| Query pattern | Index |
|---|---|
| Active jobs by recency | `job (status, last_seen_at desc)` |
| Location/remote/comp filters | `job (country_code, city)`, `job (remote)`, `job (comp_min, comp_max)` |
| Skill containment (`skills @> '{python}'`) | GIN on `skills` |
| Keyword search | GIN on generated `search` |
| Fuzzy title | trigram GIN on `title` |
| Vector similarity | HNSW on `embedding` (cosine) |
| Candidate's recent matches | partial index on `match_result (candidate_id, delivered_at desc)` |
| Pending outbox | partial index `where processed_at is null` |

## 5. Partitioning and retention

- `event` is range-partitioned by month; keep 13 months hot, archive older to S3/Parquet.
- `message` and `transcript`-like data: keep while the account is active; hard-delete 30 days after
  account deletion (except records under legal hold).
- `audit_log` and `consent_event`: keep 2 years minimum (matches most retention commitments).
- `outbox`: purge processed rows after 30 days.
- Jobs: `expired` rows older than 90 days move to cold storage; keep `first_seen_at` for analytics.

## 6. Row-level scoping (application-enforced)

We do not use Postgres RLS for the API (connection pooling + service roles make it easy to get wrong);
instead every repository method takes an `Actor` and appends a mandatory predicate:

```python
# candidate actor
where candidate_id = :actor_id
# company actor
where org_id = :actor_org_id
```

A lint rule/test asserts that every query against `candidate`, `resume`, `match_result`,
`introduction`, `application` includes a scope predicate. The MCP server never connects to the DB; it
calls the API with the user's OAuth token, so the same scoping applies.

## 7. What is deliberately *not* modelled

- **No global "talent pool" table.** Sourced profiles (`candidate.origin='sourced'`) live in the same
  candidate table but are excluded from company shortlists until claimed or explicitly opted in.
- **No resume "score".** Scoring a person globally is a bias magnet. Scores live on
  `match_result` (per role), never on the candidate.
- **No stored protected attributes.** No gender, age, religion, caste, marital status, disability, or
  nationality fields. If a resume mentions them, the parser drops them before storage.
