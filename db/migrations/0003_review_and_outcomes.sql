-- ============================================================================
-- Vela — profile review and hiring outcomes (applied after 0002_production.sql)
--
-- Two product loops that need durable state:
--
-- 1. A candidate must review what we inferred from their resume before those facts
--    influence a company-facing shortlist. The latest profile snapshot stays immutable;
--    `confirmed_at` records that the candidate has seen and approved it.
-- 2. A company can record what happened after contact was released (interview, rejection,
--    withdrawal) so ranking quality can be measured against real outcomes, not just
--    recruiter opinion captured in an offhand email.
-- ============================================================================

alter table profile_version add column confirmed_at timestamptz;
create index profile_version_confirmed_idx
  on profile_version (candidate_id, version desc)
  where confirmed_at is not null;

-- When the candidate last reviewed their profile. Kept on the candidate so the web layer
-- can nudge them without joining the newest profile_version row.
alter table candidate add column profile_reviewed_at timestamptz;

-- ---------------------------------------------------------------------------
-- Hiring outcome loop. `state` continues to describe consent and contact release;
-- `outcome` records what happened after the introduction was made.
-- ---------------------------------------------------------------------------
alter table introduction add column interview_at timestamptz;
alter table introduction add column outcome text;
alter table introduction add column outcome_at timestamptz;
alter table introduction add column outcome_note text;

alter table introduction add constraint intro_outcome_chk
  check (outcome is null or outcome in ('interview', 'rejected', 'withdrawn', 'hired'));

create index intro_outcome_idx on introduction (outcome)
  where outcome is not null;

-- ---------------------------------------------------------------------------
-- Invite acceptance is attributed to the org_user that accepted it.
-- ---------------------------------------------------------------------------
alter table org_invite add column accepted_by uuid references org_user(id);
