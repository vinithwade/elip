-- ============================================================================
-- Vela — core schema (Postgres 16 + pgvector), migration 0001
-- Apply with: python -m vela.migrate
-- ============================================================================

create extension if not exists citext;
create extension if not exists vector;
create extension if not exists pg_trgm;

-- array_to_string() is only stable, so it cannot be used in a generated column directly.
create or replace function immutable_array_to_string(text[], text)
returns text language sql immutable parallel safe as $$
  select array_to_string($1, $2)
$$;

-- ---------------------------------------------------------------------------
-- Enums
-- ---------------------------------------------------------------------------
create type candidate_origin   as enum ('signed_up', 'sourced', 'imported');
create type profile_source     as enum ('resume', 'chat', 'inference', 'import', 'manual');
create type pref_kind          as enum (
  'location', 'remote', 'comp_floor', 'currency', 'seniority', 'role_family',
  'industry_exclude', 'company_exclude', 'notice_period', 'work_auth',
  'start_date', 'travel', 'custom'
);
create type remote_mode        as enum ('onsite', 'hybrid', 'remote', 'unknown');
create type job_status         as enum ('draft', 'active', 'expired', 'closed', 'flagged');
create type source_kind        as enum ('ats', 'board', 'company_site', 'partner', 'manual');
create type match_direction    as enum ('candidate_job', 'role_candidate');
create type match_feedback     as enum ('none', 'interesting', 'not_for_me', 'applied', 'hidden');
create type intro_state        as enum (
  'suggested', 'requested', 'accepted', 'declined', 'expired',
  'contact_released', 'hired', 'closed'
);
create type app_mode           as enum ('self', 'elip');
create type app_state          as enum ('draft', 'approved', 'sent', 'viewed', 'rejected', 'closed');
create type invoice_status     as enum ('draft', 'issued', 'paid', 'void', 'refunded');

-- ---------------------------------------------------------------------------
-- Candidate side
-- ---------------------------------------------------------------------------
create table candidate (
  id              uuid primary key default gen_random_uuid(),
  email           citext unique not null,
  name            text,
  headline        text,
  location_text   text,
  country_code    char(2),
  origin          candidate_origin not null default 'signed_up',
  searching       boolean not null default true,
  digest_enabled  boolean not null default true,
  digest_hour     smallint not null default 7,
  timezone        text not null default 'Asia/Kolkata',
  claim_token     text,                       -- for sourced candidates to claim a profile
  created_at      timestamptz not null default now(),
  updated_at      timestamptz not null default now(),
  deleted_at      timestamptz
);

-- Immutable snapshot of the structured profile. Every material change creates a row.
create table profile_version (
  id              uuid primary key default gen_random_uuid(),
  candidate_id    uuid not null references candidate(id) on delete cascade,
  version         integer not null,
  facts           jsonb not null,             -- titles, employers, dates, skills, education
  summary         text,
  embedding       vector(1536),
  source          profile_source not null default 'resume',
  created_at      timestamptz not null default now(),
  unique (candidate_id, version)
);

-- Typed preferences with provenance. Inferred prefs can never be hard filters.
create table preference (
  id              uuid primary key default gen_random_uuid(),
  candidate_id    uuid not null references candidate(id) on delete cascade,
  kind            pref_kind not null,
  value           jsonb not null,             -- {"city":"Pune","radius_km":40} / {"amount":1800000}
  source          profile_source not null,
  confidence      numeric(3,2) not null default 1.00 check (confidence between 0 and 1),
  is_hard         boolean not null default false,
  confirmed_at    timestamptz,
  created_at      timestamptz not null default now(),
  revoked_at      timestamptz,
  -- only confirmed, explicit preferences may act as hard filters
  constraint hard_requires_confirmation check (not is_hard or confirmed_at is not null)
);
create index preference_active_idx on preference (candidate_id, kind) where revoked_at is null;

create table resume (
  id              uuid primary key default gen_random_uuid(),
  candidate_id    uuid not null references candidate(id) on delete cascade,
  s3_key          text not null,
  filename        text,
  mime            text,
  sha256          text not null,
  text_content    text,                        -- extracted text; S3 holds the original
  created_at      timestamptz not null default now()
);

create table resume_version (
  id              uuid primary key default gen_random_uuid(),
  resume_id       uuid not null references resume(id) on delete cascade,
  version         integer not null,
  job_id          uuid,                       -- null = base resume
  facts           jsonb not null,             -- source-of-truth facts used for validation
  ops             jsonb,                      -- applied edit operations
  rendered_text   text,
  rendered_s3_key text,
  approved_at     timestamptz,
  created_at      timestamptz not null default now(),
  unique (resume_id, version)
);

create table conversation (
  id              uuid primary key default gen_random_uuid(),
  candidate_id    uuid not null references candidate(id) on delete cascade,
  channel         text not null default 'web', -- web | whatsapp | voice
  started_at      timestamptz not null default now()
);

create table message (
  id              uuid primary key default gen_random_uuid(),
  conversation_id uuid not null references conversation(id) on delete cascade,
  role            text not null check (role in ('user','assistant','system')),
  content         text not null,
  meta            jsonb not null default '{}',
  created_at      timestamptz not null default now()
);
create index message_conv_idx on message (conversation_id, created_at);

create table candidate_hidden_company (
  candidate_id    uuid not null references candidate(id) on delete cascade,
  company_id      uuid not null,
  created_at      timestamptz not null default now(),
  primary key (candidate_id, company_id)
);

-- ---------------------------------------------------------------------------
-- Jobs and sources
-- ---------------------------------------------------------------------------
create table company (
  id              uuid primary key default gen_random_uuid(),
  name            text not null,
  domain          text unique,
  logo_url        text,
  created_at      timestamptz not null default now()
);

create table job_source (
  id              uuid primary key default gen_random_uuid(),
  kind            source_kind not null,
  name            text not null unique,
  config          jsonb not null default '{}',
  ttl_hours       integer not null default 72,
  active          boolean not null default true,
  created_at      timestamptz not null default now()
);

create table job (
  id              uuid primary key default gen_random_uuid(),
  source_id       uuid not null references job_source(id),
  company_id      uuid references company(id),
  external_id     text,
  canonical_url   text not null,
  title           text not null,
  description     text,
  location_text   text,
  country_code    char(2),
  city            text,
  remote          remote_mode not null default 'unknown',
  employment_type text,                       -- full_time | intern | contract
  seniority       text,
  industry        text,
  managed         boolean not null default false, -- company hires through the platform
  comp_min        numeric(12,2),
  comp_max        numeric(12,2),
  currency        char(3),
  comp_period     text default 'year',        -- year | month | day | hour
  skills          text[] not null default '{}',
  posted_at       timestamptz,
  first_seen_at   timestamptz not null default now(),
  last_seen_at    timestamptz not null default now(),
  status          job_status not null default 'active',
  content_hash    text not null,
  embedding       vector(1536),
  search          tsvector generated always as (
                    to_tsvector('english',
                      coalesce(title,'') || ' ' || coalesce(description,'') || ' ' ||
                      coalesce(immutable_array_to_string(skills,' '),''))
                  ) stored,
  created_at      timestamptz not null default now(),
  updated_at      timestamptz not null default now(),
  unique (source_id, external_id),
  unique (canonical_url)
);

create index job_active_idx      on job (status, last_seen_at desc);
create index job_country_idx     on job (country_code, city);
create index job_remote_idx      on job (remote);
create index job_comp_idx        on job (comp_min, comp_max);
create index job_skills_idx      on job using gin (skills);
create index job_search_idx      on job using gin (search);
create index job_title_trgm_idx  on job using gin (title gin_trgm_ops);
create index job_embedding_idx   on job using hnsw (embedding vector_cosine_ops);

create table source_run (
  id              bigserial primary key,
  source_id       uuid not null references job_source(id),
  started_at      timestamptz not null default now(),
  finished_at     timestamptz,
  fetched         integer default 0,
  inserted        integer default 0,
  updated         integer default 0,
  expired         integer default 0,
  errors          jsonb not null default '[]'
);

-- ---------------------------------------------------------------------------
-- Company side
-- ---------------------------------------------------------------------------
create table org (
  id              uuid primary key default gen_random_uuid(),
  name            text not null,
  domain          text,
  created_at      timestamptz not null default now()
);

create table org_user (
  id              uuid primary key default gen_random_uuid(),
  org_id          uuid not null references org(id) on delete cascade,
  email           citext not null unique,
  name            text,
  role            text not null default 'member', -- owner | member
  created_at      timestamptz not null default now()
);

create table requisition (
  id              uuid primary key default gen_random_uuid(),
  org_id          uuid not null references org(id) on delete cascade,
  created_by      uuid references org_user(id),
  title           text not null,
  raw_text        text not null,
  spec            jsonb not null default '{}', -- must/nice/comp/location/seniority + confidence
  status          text not null default 'open', -- draft | open | paused | closed
  created_at      timestamptz not null default now(),
  closed_at       timestamptz
);
create index requisition_org_idx on requisition (org_id, status);

-- ---------------------------------------------------------------------------
-- Matching
-- ---------------------------------------------------------------------------
create table match_result (
  id              uuid primary key default gen_random_uuid(),
  candidate_id    uuid not null references candidate(id) on delete cascade,
  job_id          uuid references job(id) on delete cascade,
  requisition_id  uuid references requisition(id) on delete cascade,
  direction       match_direction not null,
  score           numeric(6,4) not null,       -- final blended score 0..1
  rank            integer not null,
  reason          jsonb not null default '{}', -- {fit[], gaps[], why_role_may_appeal, verify[]}
  prompt_version  text,
  model           text,
  feedback        match_feedback not null default 'none',
  delivered_at    timestamptz,
  delivered_on    date,
  expires_at      timestamptz,
  created_at      timestamptz not null default now(),
  constraint one_target check (
    (direction = 'candidate_job' and job_id is not null and requisition_id is null) or
    (direction = 'role_candidate' and requisition_id is not null and job_id is null)
  )
);
create index match_candidate_idx on match_result (candidate_id, delivered_at desc) where direction = 'candidate_job';
create index match_req_idx       on match_result (requisition_id, rank) where direction = 'role_candidate';
-- regenerating a shortlist updates the same row per candidate instead of duplicating it
create unique index match_role_unique on match_result (requisition_id, candidate_id)
  where direction = 'role_candidate';
-- one delivery of a given job to a given candidate per day
create unique index match_daily_unique on match_result (candidate_id, job_id, delivered_on)
  where direction = 'candidate_job' and delivered_on is not null;

create table introduction (
  id              uuid primary key default gen_random_uuid(),
  requisition_id  uuid not null references requisition(id),
  candidate_id    uuid not null references candidate(id),
  match_id        uuid references match_result(id),
  state           intro_state not null default 'suggested',
  requested_at    timestamptz,
  responded_at    timestamptz,
  released_at     timestamptz,
  hired_at        timestamptz,
  closed_at       timestamptz,
  created_at      timestamptz not null default now()
);
create unique index intro_unique on introduction (requisition_id, candidate_id);
create index intro_state_idx on introduction (state);

create table application (
  id                uuid primary key default gen_random_uuid(),
  candidate_id      uuid not null references candidate(id) on delete cascade,
  job_id            uuid not null references job(id),
  resume_version_id uuid references resume_version(id),
  mode              app_mode not null,
  state             app_state not null default 'draft',
  approved_at       timestamptz,
  sent_at           timestamptz,
  created_at        timestamptz not null default now()
);
create index application_candidate_idx on application (candidate_id, created_at desc);
create unique index application_unique on application (candidate_id, job_id);

-- ---------------------------------------------------------------------------
-- Consent, audit, billing, events
-- ---------------------------------------------------------------------------
create table consent_event (
  id              bigserial primary key,
  candidate_id    uuid not null references candidate(id) on delete cascade,
  subject_type    text not null,              -- introduction | profile_visibility | marketing | mcp_app
  subject_id      uuid,
  action          text not null,              -- granted | revoked
  scope           jsonb not null default '{}',
  ip              inet,
  user_agent      text,
  created_at      timestamptz not null default now()
);
create index consent_candidate_idx on consent_event (candidate_id, created_at desc);

create table audit_log (
  id              bigserial primary key,
  actor_type      text not null,              -- candidate | company | admin | system | agent
  actor_id        uuid,
  action          text not null,
  object_type     text not null,
  object_id       uuid,
  before          jsonb,
  after           jsonb,
  created_at      timestamptz not null default now()
);
create index audit_object_idx on audit_log (object_type, object_id, created_at desc);

create table invoice (
  id              uuid primary key default gen_random_uuid(),
  org_id          uuid not null references org(id),
  introduction_id uuid references introduction(id),
  amount          numeric(12,2) not null,
  currency        char(3) not null,
  status          invoice_status not null default 'draft',
  issued_at       timestamptz,
  due_at          timestamptz,
  paid_at         timestamptz,
  provider_ref    text,
  created_at      timestamptz not null default now()
);

create table event (
  id              bigserial,
  candidate_id    uuid,
  org_id          uuid,
  name            text not null,
  props           jsonb not null default '{}',
  created_at      timestamptz not null default now(),
  primary key (id, created_at)
) partition by range (created_at);
create index event_name_idx on event (name, created_at desc);

-- first partition; add monthly partitions in a job
create table event_default partition of event default;

-- Transactional outbox: every side effect (email, embed, bill) is a row first.
create table outbox (
  id              bigserial primary key,
  topic           text not null,
  payload         jsonb not null,
  created_at      timestamptz not null default now(),
  processed_at    timestamptz,
  attempts        integer not null default 0,
  last_error      text
);
create index outbox_pending_idx on outbox (created_at) where processed_at is null;

-- ---------------------------------------------------------------------------
-- Auth and LLM cache
-- ---------------------------------------------------------------------------
create table login_otp (
  id          bigserial primary key,
  email       citext not null,
  code_hash   text not null,
  expires_at  timestamptz not null,
  consumed_at timestamptz,
  attempts    integer not null default 0,
  created_at  timestamptz not null default now()
);
create index login_otp_email_idx on login_otp (email, created_at desc);

create table llm_cache (
  key         text primary key,
  response    jsonb not null,
  model       text,
  created_at  timestamptz not null default now()
);

-- ---------------------------------------------------------------------------
-- Evals
-- ---------------------------------------------------------------------------
create table eval_suite (
  id              uuid primary key default gen_random_uuid(),
  name            text not null unique,
  kind            text not null,              -- retrieval | rerank | reason | tailoring | extraction
  created_at      timestamptz not null default now()
);

create table eval_case (
  id              uuid primary key default gen_random_uuid(),
  suite_id        uuid not null references eval_suite(id) on delete cascade,
  input           jsonb not null,
  expected        jsonb not null,
  labels          jsonb not null default '{}',
  created_at      timestamptz not null default now()
);

create table eval_run (
  id              uuid primary key default gen_random_uuid(),
  suite_id        uuid not null references eval_suite(id),
  prompt_version  text,
  model           text,
  metrics         jsonb not null,
  passed          boolean not null,
  created_at      timestamptz not null default now()
);

-- ---------------------------------------------------------------------------
-- updated_at trigger
-- ---------------------------------------------------------------------------
create or replace function touch_updated_at() returns trigger language plpgsql as $$
begin
  new.updated_at = now();
  return new;
end $$;

create trigger candidate_touch before update on candidate
  for each row execute function touch_updated_at();
create trigger job_touch before update on job
  for each row execute function touch_updated_at();
