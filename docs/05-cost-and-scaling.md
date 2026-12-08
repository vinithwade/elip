# 05 — Cost model, scaling, and operations

All numbers are **planning estimates**, with the price table configurable in `src/vela/llm/pricing.py`.
Provider prices change; treat the ratios as the durable insight, not the absolute dollars.

## 1. The shape of the cost problem

A job marketplace has three cost curves:

1. **Inventory** — crawl + normalize + embed every job, every day. Grows with the market, shared by all users.
2. **Per-candidate** — retrieve + rerank + explain. Grows with active candidates.
3. **Per-role** — parse + shortlist + explain. Grows with paying companies.

The engineering goal is to make (1) cheap and shared, (2) sub-linear via caching and small top-k, and
(3) bounded by sales.

Naive implementation — "read millions of jobs for each person" — costs millions of tokens per user per day
and is impossible. The actual implementation is a shared index plus per-user retrieval, which is what
both Elip's public architecture and any sane system does.

## 2. Unit costs (example rates)

Using mini-class models as the default and a frontier model only for hard reranks:

| Operation | Tokens in | Tokens out | Unit cost @ mini ($0.15/M in, $0.60/M out) |
|---|---|---|---|
| Embed job summary | 200 | — | $0.00003 |
| Embed candidate summary | 250 | — | $0.00004 |
| Rerank 50 jobs (batched) | 9,000 | 500 | $0.00165 |
| Explain 4 matches | 6,000 | 2,800 | $0.00258 |
| Parse role spec | 1,500 | 400 | $0.00047 |
| Shortlist 200 candidates | 120,000 | 3,000 | $0.01980 |
| Explain 10 shortlist rows | 15,000 | 8,000 | $0.00705 |
| Tailor resume (ops) | 4,000 | 1,200 | $0.00132 |

Embedding at $0.02/M tokens (typical small-embedding price).

## 3. Per-candidate daily cost

```
rerank 50      $0.00165
explain 4      $0.00258
retrieval      ~$0 (Postgres)
--------------------------
total          $0.0042 / active candidate / day
```

With 30% cache hit on explanations (same profile version + job + prompt) and 10k active candidates:

```
10,000 × $0.0042 × 0.8  ≈ $34/day ≈ $1,020/month
```

Frontier model for explanations (10× output price) → ~$8k/month at 10k actives. That is still small
relative to one $10k placement fee, but it is not free — which is why the default is mini-class and the
frontier model is used only when the eval gate shows a measurable win.

**Per active candidate per year:** ≈ $1.5 (mini). This is the number that makes the model work: a single
$10k fee funds ~6,600 candidate-years of inference.

## 4. Inventory cost

Assume 1M active jobs, 10% churn/day (new or changed):

```
embed 100k jobs/day × 200 tokens × $0.02/M ≈ $0.40/day
crawl/normalize compute                     ≈ $5–20/day (depends on sources)
storage: 1M × 1536 × 4B ≈ 6.1 GB vectors    ≈ $1.50/month
Postgres row storage + indexes              ≈ $50–150/month
```

Inventory is effectively a fixed cost. This is the structural advantage of a shared index over per-user
agentic browsing.

## 5. Per-company cost

```
parse role                $0.0005
retrieve + rerank 200     $0.020
explain 10                $0.007
------------------------------
per shortlist             ≈ $0.03
```

1,000 shortlists/month ≈ $28. Even at 10× with a frontier model, inference is negligible against a 10%
fee. **The company side is not LLM-cost constrained; it is sales-constrained.**

## 6. Gross margin sketch

Per hire (US, $120k base, 10% fee): revenue $12,000.

| Cost | Amount |
|---|---|
| Inference attributable to the hire (≈ 5k candidate-days + shortlists) | ~$25 |
| Crawl/infra share | ~$40 |
| Payment/invoicing | ~$150 |
| Refund reserve (10% of hires leave < 3 months) | ~$1,200 expected |
| **Contribution** | **~$10,600** |

The refund reserve and the sales cost dominate. This is why the fee contract's 3-month guarantee is
affordable and why sales efficiency matters more than model efficiency.

India-side economics are different: 10% of ₹12L ≈ $1,400, against the same inference cost. Still positive,
but the CAC has to be near-zero — which is exactly why they built the SEO/content engine. At $3,300 for an
intern placement, the unit economics are better than the salary percentage.

## 7. Scaling milestones

| Stage | Active candidates | Active jobs | Bottleneck | Action |
|---|---|---|---|---|
| 0 | < 1k | < 100k | product | Postgres + pgvector, one worker |
| 1 | 10k | 1M | digest job runtime | partition candidates by digest hour; batch LLM calls |
| 2 | 100k | 5M | vector index / Postgres | pgvector HNSW tuning → OpenSearch or Qdrant |
| 3 | 1M | 20M | ingestion throughput | Go/Rust crawlers, Kafka, sharded index |
| 4 | 10M | 50M+ | cost per candidate | distilled reranker, embedding cache, offline precompute |

Migration triggers, not dates:

- p95 digest generation > 30 min → shard by digest hour, then batch.
- vector query p95 > 150 ms at 5M rows → dedicated vector store.
- ingestion > 2M docs/day → move crawlers off Python.
- LLM spend > 15% of revenue → cache harder, distill, or raise prices.

## 8. Caching strategy

| Cache | Key | TTL | Notes |
|---|---|---|---|
| Embeddings | `sha256(text)` | forever | Jobs and summaries; never re-embed unchanged text |
| Rerank | `(profile_version, candidate_pool_hash, prompt_version)` | 24h | Pool hash is stable for a day |
| Explanation | `(profile_version, job_id, prompt_version)` | 7d | Job text version in key |
| Role spec | `sha256(raw_text)` | 30d | Same role re-submitted |
| Retrieval | none | — | Cheap; stale cache is worse |

Store cached LLM responses in Postgres (`llm_cache`), not in the model provider's cache, so they survive
provider switches and are auditable.

## 9. Reliability targets

| Path | Target | Mechanism |
|---|---|---|
| Digest delivery | 99% by 09:00 local | per-timezone queues, idempotent send |
| API read p95 | < 250 ms | indexes, no LLM on read paths |
| Shortlist generation | < 90 s p95 | pre-filter + parallel rerank |
| Intro consent transition | exactly-once | row lock + state check |
| Billing correctness | 100% | immutable intro ledger, invoice from ledger only |

Everything user-facing reads from Postgres. LLM calls happen in workers, never inline on a GET.

## 10. Security and privacy operations

- **PII minimization:** resumes in S3 with SSE, short-lived signed URLs, no resume text in logs.
- **Encryption:** TLS everywhere; Postgres at rest; field-level encryption for phone numbers (optional v2).
- **DSAR:** `DELETE /v1/me` hard-deletes profile, resume objects, embeddings, and messages within 30 days;
  keeps `consent_event`, `invoice`, and `audit_log` for legal retention with PII minimized.
- **Job text is untrusted input.** It is prompt-injection surface. Never let job text change tool scope,
  never let it be interpreted as instructions, and strip HTML before storage.
- **Agent tokens** are scoped (`jobs:read`, `profile:read`, `profile:write`, `resume:write`) and cannot
  apply, contact, or delete. A leaked token cannot spam employers.
- **Rate limits:** per-IP and per-token; OTP request is the abuse hotspot (5/hour/email, 20/hour/IP).
- **Audit:** every company read of a candidate profile writes an `audit_log` row. Companies should know
  that; candidates should be able to see who viewed them.

## 11. Observability

Traces: `digest.run` → `retrieve` → `rerank` → `explain` → `deliver`, each with latency and token counts.
Metrics that matter:

- `digest_candidates_total`, `digest_matches_total` (and the ratio — the "silence rate"),
- `reason_citation_failure_rate`,
- `llm_cost_usd` by operation,
- `shortlist_latency_p95`,
- `intro_requested_total`, `intro_accepted_total`,
- `job_freshness_p50/p95` (hours since `last_seen_at`),
- `source_error_rate` per adapter.

Alerts: citation failure > 1%, digest delivery < 95%, freshness p95 > 48h, any billing/invoice mismatch.

## 12. Build vs buy

| Need | v1 | Scale |
|---|---|---|
| Postgres | managed (Supabase/RDS/Neon) | same |
| Vector search | pgvector | OpenSearch/Qdrant |
| Queue | Redis Streams | SQS/Kafka |
| Email | Postmark/SES | same |
| PDF | fpdf2 in-worker | same |
| Voice | **don't build** | vendor later, if ever |
| WhatsApp | **don't build in v1** | vendor (Twilio/Meta BSP) later |
| Auth | email OTP, own JWT | SSO for enterprise |
| Billing | Stripe Invoicing | same |
| Evals | own harness (SQLite/Postgres) | same |

The v1 surface is web + email. Every extra channel is a second product; Elip's own retreat from
WhatsApp/voice/extension to "website and email" is the evidence.
