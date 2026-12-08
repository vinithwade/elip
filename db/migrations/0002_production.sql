-- ============================================================================
-- Vela — production hardening (applied after 0001_init.sql)
--
-- Everything here is additive. The goal is that `python -m vela.migrate` can take an
-- empty database to a production-ready schema, and a deployed database forward without
-- a manual psql session.
-- ============================================================================

-- ---------------------------------------------------------------------------
-- Auth: OTPs are audience-scoped so a candidate code can never become a company or
-- admin session, and vice versa.
-- ---------------------------------------------------------------------------
alter table login_otp add column audience text not null default 'candidate';
alter table login_otp add constraint login_otp_audience_chk
  check (audience in ('candidate', 'org', 'admin'));
create index login_otp_audience_idx on login_otp (audience, email, created_at desc);

-- ---------------------------------------------------------------------------
-- Privacy: deletion is a scheduled, auditable, irreversible anonymisation.
-- ---------------------------------------------------------------------------
alter table candidate add column delete_after date;
alter table candidate add column anonymized_at timestamptz;
create index candidate_deletion_due_idx on candidate (delete_after)
  where delete_after is not null and anonymized_at is null;

-- ---------------------------------------------------------------------------
-- Company billing, delivery, and ATS write-back.
-- ---------------------------------------------------------------------------
alter table org add column billing_customer_id text;
alter table org add column webhook_url text;
alter table org add column webhook_secret text;
alter table org add column ats_kind text not null default 'none';  -- none | webhook | greenhouse
alter table org add column ats_config jsonb not null default '{}';

alter table invoice add column provider text;
alter table invoice add column hosted_url text;
alter table invoice add column paid_via text;
alter table invoice add column refunded_at timestamptz;

alter table application add column delivery_error text;
alter table application add column delivered_at timestamptz;

-- Invite-only company onboarding. The token is stored hashed; the plaintext exists only
-- in the invite email and the URL the operator shares.
create table org_invite (
  id            uuid primary key default gen_random_uuid(),
  org_id        uuid not null references org(id) on delete cascade,
  email         citext not null,
  role          text not null default 'owner' check (role in ('owner', 'member')),
  token_hash    text not null unique,
  invited_by    uuid,
  expires_at    timestamptz not null,
  accepted_at   timestamptz,
  created_at    timestamptz not null default now()
);
create index org_invite_org_idx on org_invite (org_id, created_at desc);
create index org_invite_email_idx on org_invite (email) where accepted_at is null;

-- ---------------------------------------------------------------------------
-- Email suppression. A hard bounce or complaint stops all non-essential mail.
-- ---------------------------------------------------------------------------
create table email_suppression (
  email         citext primary key,
  reason        text not null,
  provider      text,
  provider_ref  text,
  created_at    timestamptz not null default now()
);

-- ---------------------------------------------------------------------------
-- Rate limiting. Fixed windows are enough for abuse control. Keys are HMACs, so raw
-- IPs and email addresses are not retained in this table.
-- ---------------------------------------------------------------------------
create table rate_limit (
  key           text not null,
  window_start  timestamptz not null,
  count         integer not null default 0,
  primary key (key, window_start)
);
create index rate_limit_old_idx on rate_limit (window_start);

-- ---------------------------------------------------------------------------
-- Durable job queue. Postgres is the queue: SKIP LOCKED gives reliable at-least-once
-- work without adding Redis to a four-person deployment.
-- ---------------------------------------------------------------------------
create table job_queue (
  id            bigserial primary key,
  kind          text not null,
  payload       jsonb not null default '{}',
  dedupe_key    text,
  run_at        timestamptz not null default now(),
  attempts      integer not null default 0,
  max_attempts  integer not null default 5,
  locked_at     timestamptz,
  locked_by     text,
  completed_at  timestamptz,
  last_error    text,
  created_at    timestamptz not null default now()
);
create unique index job_queue_dedupe on job_queue (dedupe_key)
  where dedupe_key is not null and completed_at is null;
create index job_queue_ready_idx on job_queue (run_at) where completed_at is null;
create index job_queue_kind_idx on job_queue (kind, run_at) where completed_at is null;

-- ---------------------------------------------------------------------------
-- Minimal OAuth 2.0 authorization server for remote MCP clients. Public clients only:
-- PKCE S256 is mandatory and no client secret is stored.
-- ---------------------------------------------------------------------------
create table oauth_client (
  id            uuid primary key default gen_random_uuid(),
  client_name   text not null,
  redirect_uris text[] not null,
  created_at    timestamptz not null default now(),
  last_used_at  timestamptz
);

create table oauth_code (
  id              uuid primary key default gen_random_uuid(),
  code_hash       text not null unique,
  client_id       uuid not null references oauth_client(id) on delete cascade,
  candidate_id    uuid not null references candidate(id) on delete cascade,
  scopes          text[] not null default '{}',
  redirect_uri    text not null,
  code_challenge  text not null,
  expires_at      timestamptz not null,
  consumed_at     timestamptz,
  created_at      timestamptz not null default now()
);
create index oauth_code_expiry_idx on oauth_code (expires_at);

create table oauth_refresh (
  id            uuid primary key default gen_random_uuid(),
  token_hash    text not null unique,
  client_id     uuid not null references oauth_client(id) on delete cascade,
  candidate_id  uuid not null references candidate(id) on delete cascade,
  scopes        text[] not null default '{}',
  expires_at    timestamptz not null,
  revoked_at    timestamptz,
  created_at    timestamptz not null default now()
);
create index oauth_refresh_expiry_idx on oauth_refresh (expires_at);

-- Consent is remembered per client/scope so returning users are not asked every time.
create table oauth_consent (
  client_id     uuid not null references oauth_client(id) on delete cascade,
  candidate_id  uuid not null references candidate(id) on delete cascade,
  scopes        text[] not null default '{}',
  granted_at    timestamptz not null default now(),
  revoked_at    timestamptz,
  primary key (client_id, candidate_id)
);

-- Admin subjects are operator email addresses, not UUIDs. Keep the UUID column for
-- candidate/company/system actors and record the operator address here.
alter table audit_log add column actor_ref text;
create index audit_actor_ref_idx on audit_log (actor_ref, created_at desc);

-- 0 = manual (admin-triggered). A positive value is the ingestion cadence in hours.
alter table job_source add column interval_hours integer not null default 0
  check (interval_hours >= 0);
