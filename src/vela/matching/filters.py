"""Hard filters.

A hard requirement is a SQL predicate, never a similarity score. This module is pure: it
turns a candidate's *confirmed* preferences into a WHERE fragment, so it can be unit
tested without a database.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class Filters:
    sql: str
    params: list[Any]


class _Params:
    def __init__(self, start: int) -> None:
        self.n = start - 1
        self.values: list[Any] = []

    def add(self, value: Any) -> str:
        self.n += 1
        self.values.append(value)
        return f"${self.n}"


def build_job_filters(
    *,
    candidate_id: str | None,
    preferences: list[dict[str, Any]],
    start_index: int = 1,
    freshness_days: int = 7,
) -> Filters:
    """Build `and ...` clauses over the alias `j` (job) and `m`/`a` (delivery history)."""
    p = _Params(start_index)
    clauses: list[str] = [
        "j.status = 'active'",
        f"j.last_seen_at > now() - interval '{int(freshness_days)} days'",
    ]

    if candidate_id:
        cid = p.add(candidate_id)
        clauses.append(
            "not exists (select 1 from candidate_hidden_company h "
            f"where h.candidate_id = {cid} and h.company_id = j.company_id)"
        )
        clauses.append(
            "not exists (select 1 from match_result m "
            f"where m.candidate_id = {cid} and m.job_id = j.id "
            "and m.delivered_at > now() - interval '14 days')"
        )
        clauses.append(
            "not exists (select 1 from application a "
            f"where a.candidate_id = {cid} and a.job_id = j.id)"
        )

    for pref in preferences:
        if not pref.get("is_hard") or not pref.get("confirmed_at"):
            continue
        kind = pref.get("kind")
        value: dict[str, Any] = pref.get("value") or {}

        if kind == "location":
            cities = value.get("cities") or ([value["city"]] if value.get("city") else [])
            if cities:
                cities_p = p.add(cities)
                # Remote roles are always allowed unless the candidate explicitly ruled them out.
                if value.get("remote_ok") is False:
                    clauses.append(f"j.city = any({cities_p})")
                else:
                    clauses.append(f"(j.city = any({cities_p}) or j.remote = 'remote')")

        elif kind == "remote":
            mode = value.get("mode")
            if mode == "remote":
                clauses.append("j.remote = 'remote'")
            elif mode == "onsite":
                clauses.append("j.remote in ('onsite', 'hybrid')")

        elif kind == "comp_floor":
            amount = value.get("amount")
            currency = value.get("currency")
            if amount and currency:
                cur_p = p.add(currency)
                amt_p = p.add(amount)
                # Unknown compensation is kept and must be surfaced in verify[] downstream.
                clauses.append(
                    f"(j.currency is distinct from {cur_p} or j.comp_max is null or j.comp_max >= {amt_p})"
                )

        elif kind == "seniority":
            bands = value.get("bands") or ([value["band"]] if value.get("band") else [])
            if bands:
                bands_p = p.add(bands)
                clauses.append(f"(j.seniority is null or j.seniority = any({bands_p}))")

        elif kind == "industry_exclude":
            industries = value.get("industries") or []
            if industries:
                ind_p = p.add(industries)
                clauses.append(f"(j.industry is null or j.industry <> all({ind_p}))")

        elif kind == "work_auth":
            countries = value.get("countries") or []
            if countries:
                countries_p = p.add(countries)
                clauses.append(f"j.country_code = any({countries_p})")

    return Filters(sql="\n  and ".join(clauses), params=p.values)
