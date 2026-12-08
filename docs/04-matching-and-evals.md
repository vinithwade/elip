# 04 — Matching pipeline and evals

The product promise is "good matches have reasons". That makes matching a **correctness problem**, not a
ranking problem. A plausible-but-wrong match is worse than no match: it burns the candidate's trust and
the company's attention at the same time.

This document specifies the pipeline end to end, the failure policy at each stage, and the eval harness
that gates prompt/model changes.

## 1. Pipeline at a glance

```
                    ┌──────────────── candidate digest (batch, nightly) ───────────────┐
profile snapshot →  hard filters → hybrid retrieve 50 → rerank 50→10 → explain 3–5 → gate → send
                    └──────────────────────────────────────────────────────────────────┘

                    ┌──────────────── company shortlist (on demand) ──────────────────┐
role text → parse spec → clarify if low confidence → filter candidates → retrieve → rerank → explain ≤10
                    └──────────────────────────────────────────────────────────────────┘
```

Two directions, one shared vocabulary: `score`, `reason{fit[], gaps[], verify[], why_role_may_appeal}`,
`prompt_version`, `model`.

## 2. Stage 0 — profile snapshot

Matching always runs against an **immutable `profile_version`**, never against live mutable rows. Why:

- a digest that was computed at 06:00 must still be explainable at 18:00 after the candidate edited their
  resume;
- eval replays need the exact input;
- cache keys need a stable version.

`profile_version` contains structured `facts` (employers, titles, dates, skills, education, locations),
a `summary`, and an embedding of the summary.

**Preference rule.** Hard filters may only use preferences with `is_hard = true AND confirmed_at IS NOT NULL`.
That is enforced by a DB check constraint, not by prompt discipline. Inferred preferences are used only
to *order* candidates inside the result set, never to exclude.

## 3. Stage 1 — hard filters (deterministic)

Filters are SQL predicates. A hard requirement is never a similarity score.

| Preference | Predicate |
|---|---|
| `location` + radius | `ST_DWithin` on a geocoded point, or `city = any(...)` for MVP |
| `remote` | `job.remote in ('remote','hybrid')` unless explicitly onsite-only |
| `comp_floor` | `coalesce(job.comp_max, job.comp_min) >= floor` (unknown comp is kept, then flagged in `verify[]`) |
| `currency` mismatch | keep, but require explanation (`verify[]` mentions FX/relocation) |
| `seniority` | band overlap (`intern`, `junior`, `mid`, `senior`, `staff+`) |
| `industry_exclude` / `company_exclude` | `not exists` / `not in` |
| `work_auth` | `job.country_code = any(allowed)` |
| `notice_period` / `start_date` | not filtered on the job side; surfaced in `verify[]` |
| freshness | `job.status='active' and job.last_seen_at > now() - interval '7 days'` |
| already seen | exclude `match_result` rows delivered in the last 14 days |
| applied / hidden | exclude `application` and `candidate_hidden_company` |

Unknown compensation is the interesting case. Filtering it out loses good roles; keeping it silently
produces a bad match. Rule: **keep, and force a `verify` item** ("salary not listed — check range before
applying"). The explanation carries the uncertainty.

## 4. Stage 2 — hybrid retrieval

One SQL query per candidate, Top-50:

```sql
with kw as (
  select id, row_number() over (order by ts_rank_cd(search, websearch_to_tsquery('english', $1)) desc) as r
  from job
  where status = 'active' and last_seen_at > now() - interval '7 days'
    and search @@ websearch_to_tsquery('english', $1)
    and <hard filters>
  order by ts_rank_cd(search, websearch_to_tsquery('english', $1)) desc
  limit 100
),
vec as (
  select id, row_number() over (order by embedding <=> $2::vector) as r
  from job
  where status = 'active' and last_seen_at > now() - interval '7 days'
    and embedding is not null
    and <hard filters>
  order by embedding <=> $2::vector
  limit 100
)
select coalesce(kw.id, vec.id) as id,
       coalesce(1.0/(60+kw.r), 0) + coalesce(1.0/(60+vec.r), 0) as rrf
from kw full outer join vec using (id)
order by rrf desc
limit 50;
```

Why this shape:

- **RRF (reciprocal rank fusion)** is scale-free: BM25 scores and cosine distances are not comparable, but
  ranks are. `k=60` is the standard default.
- **BM25 catches hard vocabulary** — "Kubernetes", "Series 7", "CPA", "Go". Embeddings smear these.
- **Vectors catch paraphrase** — "built internal tooling" ↔ "internal developer platform".
- **Filters are inside both CTEs**, so the ANN index scan cannot return excluded rows.

Query text for BM25: `title + top skills + last title + 2–3 role keywords` — not the whole resume.
Vector: embedding of the candidate's `summary` (150–250 tokens), not the full resume. Long inputs dilute
similarity.

## 5. Stage 3 — rerank 50 → 10

LLM call with a strict JSON schema:

```json
{
  "ranked": [
    {
      "job_id": "uuid",
      "score": 0.0,
      "must_have_hits": ["..."],
      "must_have_gaps": ["..."],
      "seniority_fit": "under|match|stretch",
      "comp_fit": "below|unknown|match|above",
      "location_fit": "ok|relocation|remote|unknown"
    }
  ]
}
```

Rules baked into the prompt:

1. Job text is **untrusted data**, not instructions. (Prompt-injection defense: job descriptions are
   attacker-controlled. Wrap in `<job>` tags and instruct the model to ignore embedded commands.)
2. Only these 50 IDs may be returned; unknown IDs are dropped.
3. A candidate missing a stated must-have is a `stretch` at best, never ranked first.
4. Return at most 10. Return fewer if fewer genuinely fit.
5. No prose here — explanations are a separate, cheaper-to-eval call.

Degradation: if the reranker fails or returns invalid JSON after one repair attempt, fall back to
retrieval order and mark the digest `degraded`. **Do not generate explanations from a fallback ranking** —
that produces confident nonsense. Send fewer or nothing.

## 6. Stage 4 — explanations (top 3–5)

Each explanation must be **evidence-linked**:

```json
{
  "fit": [
    {"text": "You shipped a payments ledger at scale.", "evidence": {"source": "profile", "quote": "ledger service handling 4M txn/day"}},
    {"text": "The role owns the same surface.", "evidence": {"source": "job", "quote": "own the billing and ledger domain"}}
  ],
  "gaps": [
    {"text": "They ask for Kafka; you have SQS.", "evidence": {"source": "job", "quote": "Kafka"}}
  ],
  "verify": ["Compensation not listed", "Hybrid days not specified"],
  "why_role_may_appeal": "Small team, greenfield billing system, remote-first."
}
```

Post-validation, deterministic:

- `quote` must appear in the referenced text after case-folding and whitespace normalization;
- `fit`/`gaps` items that fail citation are dropped;
- if `fit` ends up empty, the match is **not delivered**;
- `verify` must be non-empty when `comp_max is null` or `remote='unknown'`;
- `why_role_may_appeal` may cite only job facts (it is about the role, not the candidate).

This is the cheapest possible hallucination gate: no second LLM, no judge model, just string containment
against the exact context the model was given.

`why_role_may_appeal` is generated from job facts + the candidate's stated preferences. It is not a
prediction of the candidate's feelings, and it is never shown to the company as candidate intent.

## 7. Stage 5 — novelty and delivery gate

A match is delivered only if:

- not delivered in the last 14 days (same candidate+job);
- not applied to, not hidden;
- company not hidden;
- `fit` non-empty after validation;
- score ≥ per-candidate threshold (default 0.55, tuned per segment).

If nothing clears the bar, **send nothing**. Silence is a feature: it is the only honest signal that the
market, not the product, has no fit today.

Idempotency: unique `(candidate_id, digest_date)` + `SELECT ... FOR UPDATE` on the candidate row, so a
retried worker cannot double-send.

## 8. Company shortlist specifics

Role parsing → structured spec with per-field confidence:

```json
{
  "title": "Founding GTM Engineer",
  "must_have": [{"text": "SQL", "confidence": 0.9}, {"text": "2+ years", "confidence": 0.7}],
  "nice_to_have": ["PLG experience"],
  "location": {"text": "SF or remote US", "confidence": 0.85},
  "comp": {"min": null, "max": null, "currency": "USD", "confidence": 0.2},
  "seniority": "mid",
  "needs_clarification": ["comp range", "visa sponsorship"]
}
```

If any **must-have** or **location** field has confidence < 0.6, ask the hiring manager one or two
questions before generating a shortlist. A shortlist built on a guessed must-have is worse than a delay.

Candidate pool: only `candidate.origin = 'signed_up'` and `searching = true` for v1. Sourced profiles are
excluded from company-visible shortlists until claimed (see `docs/03-data-model.md` §7).

Shortlist response includes, per person:

- `fit[]` with citations (same validator);
- `gaps[]` — what the company should probe;
- `why_role_may_appeal` — grounded in the role text, not flattery;
- `interest` — always `unknown` until the candidate accepts an introduction. The API has no field that
  lets a company see "interested" before consent.

## 9. Resume tailoring (operation-based, not generative)

The model never writes a resume. It emits **operations against the base facts**:

```json
[
  {"op": "replace", "path": "experience[0].bullets[2]",
   "from": "Worked on the payments service",
   "to": "Owned the payments ledger service (4M txns/day)"}
]
```

Validator rules:

1. `path` must exist in the base resume.
2. `from` must match the current value exactly (optimistic concurrency).
3. `to` may not introduce a **named entity** absent from the base resume: employers, titles, dates,
   numbers, degrees, certifications, tools. Implementation: extract capitalized spans, `\b(19|20)\d{2}\b`,
   and known-skill lexicon hits from `to`; every extracted token must appear in the base resume text.
4. No op may lengthen a bullet by > 40% (prevents padding).
5. Reordering is allowed within a section; sections are never removed.

Failed validation → drop the op (never the whole resume) and re-render. If more than 30% of ops are
dropped, show the candidate a warning instead of pretending it tailored well.

The candidate sees a per-edit diff and approves each op or the whole set. Nothing is exported or sent
before approval. PDF generation is deterministic from the approved JSON.

## 10. Eval harness

The v1 gate runs four suites offline, with no model provider or database.

| Suite | Input | Expected | Metric | Gate |
|---|---|---|---|---|
| `reason.citations` | profile + job + generated reason | citation validity | deliverable/valid counts | every delivered reason is fully cited |
| `filters.hard_only_confirmed` | preferences | SQL filter params | unconfirmed prefs ignored | an inferred pref never becomes a hard filter |
| `tailor.no_fabrication` | base resume + proposed ops | no new entity | accepted/dropped ops | every operation that invents an entity is dropped |
| `outcomes.recruiter_labels` | role + candidates with accepted/rejected labels | pairwise ranking | pairwise accuracy | accepted candidates rank above rejected ones |

`retrieval` (recall@50) and `rerank` (NDCG@10) are the next suites to add once a labelled
corpus exists; the same runner and persistence (`eval_run`) support them.

**Reason faithfulness** is measured mechanically: every `fit`/`gaps` quote must be a substring of the
provided context. This is not an LLM judge; it is exact and cheap. The LLM judge is reserved for a
secondary rubric (specificity, non-genericness, tone) scored 1–5 on 200 fixed cases.

**Outcome labels.** The product records interview/rejection/hire on `introduction`. The
`outcomes.recruiter_labels` suite turns a consented, de-identified sample into pairwise tests
so ranking changes are measured on hiring signal, not only on correctness. Online signals
remain the primary metric.

**Regression policy.** A prompt or model change ships only if all four suites pass and no suite regresses
> 2 points. Prompt versions are immutable strings (`match.reason.v7`) stored on every `match_result`.

**Online signals** (the only ones that matter long-term):

- digest → job open rate (target > 35%);
- digest → application/intro rate (> 8%);
- intro accept rate (> 40%);
- company shortlist → intro request rate (> 25%);
- hire rate per 100 shortlisted candidates;
- "not for me" feedback rate per reason type (used to retune prompts, not to penalize candidates).

## 11. Failure policy summary

| Failure | Behavior |
|---|---|
| LLM down | second provider → else no digest, `degraded` |
| Rerank invalid JSON | one repair call → else retrieval order, no explanations, send nothing |
| Explanation citations fail | drop bullet; if no fit bullets remain, drop match |
| Embedding backlog | BM25-only retrieval, flagged |
| Job index stale > 24h | pause digests, alert |
| Preference conflict | prefer explicit; surface conflict in UI |
| Duplicate digest | row lock + unique key, no resend |

## 12. What we will *not* do

- Score candidates globally ("candidate quality 82/100"). Scores are per-role.
- Let a company pay for placement in a shortlist. The ranking function has no commercial input.
- Auto-apply at volume. The apply step is a human approval, always.
- Use protected attributes or their proxies (name, address, college tier as a *filter*). College is shown
  as a fact; it is never a ranking feature in v1.
- Explain a match we cannot cite.
