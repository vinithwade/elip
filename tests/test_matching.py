from __future__ import annotations

from vela.matching.digest import search_query
from vela.matching.filters import build_job_filters
from vela.matching.reasons import cite_ok, introduced_entities, validate_reason
from vela.matching.rerank import pool_hash
from vela.matching.role_spec import _fake_spec


def pref(kind, value, *, is_hard=True, confirmed=True):
    return {
        "kind": kind,
        "value": value,
        "is_hard": is_hard,
        "confirmed_at": "2026-12-01T00:00:00Z" if confirmed else None,
    }


class TestHardFilters:
    def test_base_filters_always_exclude_inactive_and_stale(self):
        f = build_job_filters(candidate_id=None, preferences=[])
        assert "j.status = 'active'" in f.sql
        assert "last_seen_at" in f.sql
        assert f.params == []

    def test_unconfirmed_preference_is_ignored(self):
        f = build_job_filters(
            candidate_id=None,
            preferences=[pref("comp_floor", {"amount": 100, "currency": "USD"}, confirmed=False)],
        )
        assert "comp_max" not in f.sql

    def test_non_hard_preference_does_not_filter(self):
        f = build_job_filters(
            candidate_id=None,
            preferences=[pref("location", {"cities": ["Pune"]}, is_hard=False)],
        )
        assert "any(" not in f.sql

    def test_comp_floor_keeps_unknown_currency_and_unknown_comp(self):
        f = build_job_filters(
            candidate_id=None,
            preferences=[pref("comp_floor", {"amount": 1800000, "currency": "INR"})],
        )
        assert "j.currency is distinct from $1" in f.sql
        assert "j.comp_max is null" in f.sql
        assert f.params == ["INR", 1800000]

    def test_parameter_numbering_starts_where_asked(self):
        f = build_job_filters(
            candidate_id="00000000-0000-0000-0000-000000000001",
            preferences=[pref("work_auth", {"countries": ["IN", "US"]})],
            start_index=3,
        )
        assert "$3" in f.sql  # candidate id
        assert "$4" in f.sql  # countries
        assert f.params[0] == "00000000-0000-0000-0000-000000000001"

    def test_location_always_allows_remote_unless_ruled_out(self):
        f = build_job_filters(
            candidate_id=None, preferences=[pref("location", {"cities": ["Pune"]})]
        )
        assert "j.remote = 'remote'" in f.sql

        f2 = build_job_filters(
            candidate_id=None,
            preferences=[pref("location", {"cities": ["Pune"], "remote_ok": False})],
        )
        assert "j.remote = 'remote'" not in f2.sql

    def test_industry_exclusion_is_null_safe(self):
        f = build_job_filters(
            candidate_id=None, preferences=[pref("industry_exclude", {"industries": ["gambling"]})]
        )
        assert "j.industry is null or j.industry <> all($1)" in f.sql


class TestReasonValidation:
    profile = "Backend engineer. Skills: python postgres redis. Led the ledger migration."
    job = "Senior Backend Engineer. Own the payments ledger service. Skills: python postgres kafka."

    def test_quote_must_be_verbatim(self):
        assert cite_ok("payments ledger", self.job)
        assert not cite_ok("payments ledger service at scale", self.job)

    def test_uncited_bullet_is_dropped(self):
        reason = {
            "fit": [
                {"text": "good", "evidence": {"source": "job", "quote": "payments ledger"}},
                {"text": "invented", "evidence": {"source": "profile", "quote": "ran a team of 20"}},
            ],
            "gaps": [],
            "verify": [],
            "why_role_may_appeal": "Close to your work.",
        }
        cleaned, errors = validate_reason(reason, profile_ctx=self.profile, job_ctx=self.job)
        assert len(cleaned["fit"]) == 1
        assert any("uncited" in e for e in errors)

    def test_match_with_no_valid_fit_is_not_deliverable(self):
        reason = {
            "fit": [{"text": "x", "evidence": {"source": "job", "quote": "not in the posting"}}],
            "gaps": [],
            "verify": [],
            "why_role_may_appeal": "",
        }
        cleaned, _ = validate_reason(reason, profile_ctx=self.profile, job_ctx=self.job)
        assert cleaned["fit"] == []

    def test_unknown_comp_forces_verify_item(self):
        reason = {
            "fit": [{"text": "ok", "evidence": {"source": "job", "quote": "payments ledger"}}],
            "gaps": [],
            "verify": [],
            "why_role_may_appeal": "",
        }
        job = {"comp_max": None, "remote": "unknown", "seniority": None}
        cleaned, _ = validate_reason(
            reason, profile_ctx=self.profile, job_ctx=self.job, job=job
        )
        assert any("Compensation" in v for v in cleaned["verify"])
        assert any("Remote" in v for v in cleaned["verify"])

    def test_evidence_source_must_be_known(self):
        reason = {
            "fit": [{"text": "x", "evidence": {"source": "linkedin", "quote": "payments ledger"}}],
            "gaps": [],
            "verify": [],
            "why_role_may_appeal": "",
        }
        cleaned, errors = validate_reason(reason, profile_ctx=self.profile, job_ctx=self.job)
        assert cleaned["fit"] == []
        assert any("bad-source" in e for e in errors)


class TestEntities:
    def test_new_employer_is_flagged(self):
        base = "Backend Engineer at Acme. Built a ledger."
        assert introduced_entities("Backend Engineer at Stripe. Built a ledger.", base) == ["Stripe"]

    def test_numbers_and_years_are_flagged(self):
        base = "Backend Engineer at Acme. Built a ledger."
        assert "2027" in introduced_entities("Led a team in 2027.", base)

    def test_existing_entities_are_allowed(self):
        base = "Backend Engineer at Acme. Built the ledger service in 2024."
        assert introduced_entities("Owned the ledger service at Acme in 2024.", base) == []


class TestSearchQuery:
    def test_terms_are_or_ed_and_title_quoted(self):
        q = search_query({"titles": ["Senior Backend Engineer"], "skills": ["python", "postgres"]}, None)
        assert q.startswith('"Senior Backend Engineer" or python or postgres')

    def test_falls_back_to_summary(self):
        assert search_query({}, "backend engineer") == "backend engineer"


class TestRoleSpec:
    def test_extracts_skills_and_flags_missing_comp(self):
        spec = _fake_spec("We need a senior python engineer with postgres. Remote in India.")
        texts = [m["text"] for m in spec["must_have"]]
        assert "python" in texts and "postgres" in texts
        assert spec["seniority"] == "senior"
        assert spec["comp"]["max"] is None
        assert "compensation range" in spec["needs_clarification"]

    def test_parses_lpa_compensation(self):
        spec = _fake_spec("Backend engineer, 18 LPA, Bengaluru. Python required.")
        assert spec["comp"]["currency"] == "INR"
        assert spec["comp"]["max"] == 1_800_000
        assert "compensation range" not in spec["needs_clarification"]


class TestPoolHash:
    def test_order_independent(self):
        a = [{"id": "1"}, {"id": "2"}]
        b = [{"id": "2"}, {"id": "1"}]
        assert pool_hash(a) == pool_hash(b)
