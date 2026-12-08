"""Offline eval suites for the invariants that are easy to regress.

These are not model-quality benchmarks. They are correctness gates:

* a delivered reason must be fully cited;
* an inferred preference must never become a hard filter;
* tailoring must never introduce an entity that is not in the base resume;
* a reason with no fit bullet must never be deliverable.

Every suite runs without a model provider, network, or database, so it can gate a build.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..matching.filters import build_job_filters
from ..matching.reasons import reason_is_deliverable, validate_reason
from ..matching.shortlist import score_candidate
from ..matching.tailor import validate_ops

PROFILE = "Priya Sharma\nSenior backend engineer\nPython Postgres FastAPI distributed systems"


def _run_citation(case: dict[str, Any]) -> dict[str, Any]:
    reason, errors = validate_reason(
        case["reason"], profile_ctx=PROFILE, job_ctx=case["job"]
    )
    deliverable = reason_is_deliverable(reason)
    expected = case["expect"]
    ok = deliverable == expected.get("deliverable", True)
    if "errors" in expected:
        ok = ok and len(errors) == expected["errors"]
    return {"passed": ok, "deliverable": deliverable, "errors": errors}


def _run_hard_filter(case: dict[str, Any]) -> dict[str, Any]:
    filters = build_job_filters(
        candidate_id=None,
        preferences=case["preferences"],
        freshness_days=7,
    )
    sql = filters.sql
    ok = all(fragment in sql for fragment in case["expect"])
    for banned in case.get("reject", []):
        if banned in sql:
            ok = False
    return {"passed": ok, "sql": sql}


def _run_tailoring(case: dict[str, Any]) -> dict[str, Any]:
    valid, dropped = validate_ops(case["base"], case["ops"])
    ok = len(valid) == case["expect_valid"] and len(dropped) == case["expect_dropped"]
    return {"passed": ok, "valid": len(valid), "dropped": len(dropped)}


def _run_outcomes(case: dict[str, Any]) -> dict[str, Any]:
    """Pairwise ranking accuracy against labelled recruiter outcomes.

    For every accepted candidate and every rejected one, a good ranker puts the accepted
    candidate first. This turns real outcomes into a regression test instead of an
    anecdote, without needing a model provider.
    """
    scored = [
        (cand["label"], score_candidate(case["role"], cand))
        for cand in case["candidates"]
    ]
    accepted = [score for label, score in scored if label == "accepted"]
    rejected = [score for label, score in scored if label == "rejected"]
    pairs = [(a, r) for a in accepted for r in rejected]
    correct = sum(1 for a, r in pairs if a > r)
    accuracy = correct / len(pairs) if pairs else 1.0
    return {
        "passed": accuracy >= case.get("min_accuracy", 1.0),
        "accuracy": round(accuracy, 4),
        "scores": [{"label": label, "score": score} for label, score in scored],
    }


SUITES: dict[str, tuple[str, Callable[[dict[str, Any]], dict[str, Any]], list[dict[str, Any]]]] = {
    "reason.citations": (
        "reason",
        _run_citation,
        [
            {
                "name": "valid_job_quote",
                "reason": {
                    "fit": [
                        {
                            "text": "You already work with Python.",
                            "evidence": {"source": "job", "quote": "Python and Postgres"},
                        }
                    ],
                    "gaps": [],
                    "verify": [],
                    "why_role_may_appeal": "Small team.",
                },
                "job": "Backend engineer. Python and Postgres. Remote-friendly.",
                "expect": {"deliverable": True, "errors": 0},
            },
            {
                "name": "fabricated_quote_dropped",
                "reason": {
                    "fit": [
                        {
                            "text": "You have led a team of 30.",
                            "evidence": {"source": "profile", "quote": "led a team of 30"},
                        }
                    ],
                    "gaps": [],
                    "verify": [],
                    "why_role_may_appeal": "",
                },
                "job": "Backend engineer.",
                "expect": {"deliverable": False, "errors": 1},
            },
            {
                "name": "gaps_without_fit_not_deliverable",
                "reason": {
                    "fit": [],
                    "gaps": [
                        {
                            "text": "No Kubernetes experience.",
                            "evidence": {"source": "job", "quote": "Kubernetes required"},
                        }
                    ],
                    "verify": [],
                    "why_role_may_appeal": "",
                },
                "job": "Kubernetes required. Backend engineer.",
                "expect": {"deliverable": False},
            },
        ],
    ),
    "filters.hard_only_confirmed": (
        "retrieval",
        _run_hard_filter,
        [
            {
                "name": "unconfirmed_pref_is_not_a_filter",
                "preferences": [
                    {
                        "kind": "remote",
                        "value": {"mode": "remote"},
                        "is_hard": True,
                        "confirmed_at": None,
                    }
                ],
                "expect": ["j.status = 'active'"],
                "reject": ["j.remote = 'remote'"],
            },
            {
                "name": "confirmed_remote_filter_applied",
                "preferences": [
                    {
                        "kind": "remote",
                        "value": {"mode": "remote"},
                        "is_hard": True,
                        "confirmed_at": "2026-01-01T00:00:00Z",
                    }
                ],
                "expect": ["j.remote = 'remote'"],
            },
            {
                "name": "comp_floor_keeps_unknown_comp",
                "preferences": [
                    {
                        "kind": "comp_floor",
                        "value": {"amount": 180000, "currency": "USD"},
                        "is_hard": True,
                        "confirmed_at": "2026-01-01T00:00:00Z",
                    }
                ],
                "expect": ["j.comp_max is null"],
            },
        ],
    ),
    "tailor.no_fabrication": (
        "tailoring",
        _run_tailoring,
        [
            {
                "name": "verbatim_rewrite_allowed",
                "base": "Built APIs in Python for a payments team.",
                "ops": [
                    {
                        "op": "replace",
                        "path": "line1",
                        "from": "Built APIs in Python for a payments team.",
                        "to": "Built Python APIs for payments.",
                    }
                ],
                "expect_valid": 1,
                "expect_dropped": 0,
            },
            {
                "name": "new_employer_rejected",
                "base": "Built APIs in Python for a payments team.",
                "ops": [
                    {
                        "op": "replace",
                        "path": "line1",
                        "from": "payments team",
                        "to": "Google payments team",
                    }
                ],
                "expect_valid": 0,
                "expect_dropped": 1,
            },
            {
                "name": "non_verbatim_source_rejected",
                "base": "Built APIs in Python.",
                "ops": [
                    {
                        "op": "replace",
                        "path": "line1",
                        "from": "text that is not present",
                        "to": "anything",
                    }
                ],
                "expect_valid": 0,
                "expect_dropped": 1,
            },
        ],
    ),
    "outcomes.recruiter_labels": (
        "outcomes",
        _run_outcomes,
        [
            {
                "name": "backend_fit_beats_unrelated_background",
                "role": "senior backend engineer python postgres",
                "candidates": [
                    {
                        "label": "accepted",
                        "distance": 0.2,
                        "headline": "Backend engineer",
                        "summary": "Python Postgres APIs and distributed systems",
                    },
                    {
                        "label": "accepted",
                        "distance": 0.3,
                        "headline": "Senior backend engineer",
                        "summary": "Python backend services",
                    },
                    {
                        "label": "rejected",
                        "distance": 0.5,
                        "headline": "Sales manager",
                        "summary": "Enterprise sales and marketing",
                    },
                    {
                        "label": "rejected",
                        "distance": 0.7,
                        "headline": "Graphic designer",
                        "summary": "Brand design and illustration",
                    },
                ],
            },
            {
                "name": "relevant_employer_context_outranks_keyword_stuffing",
                "role": "python postgres backend platform",
                "candidates": [
                    {
                        "label": "accepted",
                        "distance": 0.25,
                        "headline": "Platform engineer",
                        "summary": "Python Postgres backend platform work",
                    },
                    {
                        "label": "rejected",
                        "distance": 0.85,
                        "headline": "Marketing coordinator",
                        "summary": "Python postgres backend platform listed as tools used",
                    },
                ],
                "min_accuracy": 0.5,
            },
        ],
    ),
}

THRESHOLDS = {
    "reason.citations": 1.0,
    "filters.hard_only_confirmed": 1.0,
    "tailor.no_fabrication": 1.0,
    "outcomes.recruiter_labels": 1.0,
}
