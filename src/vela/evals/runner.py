"""Eval runner.

    python -m vela.evals              # run every suite, persist results, print a report
    python -m vela.evals --local      # run without a database (CI fast path)
    python -m vela.evals --gate       # exit 1 if any suite is below threshold

Persisting is best-effort: if the database is unreachable the run still reports, which
means the same command works in a laptop checkout and in a CI job with no services.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime
from typing import Any

from .suites import SUITES, THRESHOLDS


def run_suites() -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    for suite_name, (kind, runner, cases) in SUITES.items():
        case_results = []
        for case in cases:
            try:
                outcome = runner(case)
            except Exception as exc:  # noqa: BLE001 - a crashing case is a failing case
                outcome = {"passed": False, "error": f"{type(exc).__name__}: {exc}"}
            case_results.append({"name": case["name"], **outcome})
        passed = sum(1 for c in case_results if c.get("passed"))
        total = len(case_results)
        rate = passed / total if total else 1.0
        results.append(
            {
                "suite": suite_name,
                "kind": kind,
                "passed": passed,
                "total": total,
                "pass_rate": round(rate, 4),
                "threshold": THRESHOLDS.get(suite_name, 1.0),
                "ok": rate >= THRESHOLDS.get(suite_name, 1.0),
                "cases": case_results,
            }
        )
    return {
        "ran_at": datetime.now(UTC).isoformat(),
        "suites": results,
        "passed": all(r["ok"] for r in results),
    }


async def persist(report: dict[str, Any], *, model: str = "offline-deterministic") -> None:
    from .. import db

    for suite in report["suites"]:
        suite_id = await db.fetchval(
            """insert into eval_suite (name, kind) values ($1, $2)
               on conflict (name) do update set kind = excluded.kind
               returning id""",
            suite["suite"],
            suite["kind"],
        )
        for case in suite["cases"]:
            input_payload = {"name": case["name"]}
            exists = await db.fetchval(
                "select 1 from eval_case where suite_id = $1 and input = $2",
                suite_id,
                input_payload,
            )
            if not exists:
                await db.execute(
                    """insert into eval_case (suite_id, input, expected, labels)
                       values ($1, $2, $3, $4)""",
                    suite_id,
                    input_payload,
                    {"passed": case.get("passed", False)},
                    {"kind": suite["kind"]},
                )
        await db.execute(
            """insert into eval_run (suite_id, prompt_version, model, metrics, passed)
               values ($1, $2, $3, $4, $5)""",
            suite_id,
            "offline.v1",
            model,
            {
                "passed": suite["passed"],
                "total": suite["total"],
                "pass_rate": suite["pass_rate"],
                "cases": [
                    {"name": c["name"], "passed": c.get("passed", False)}
                    for c in suite["cases"]
                ],
            },
            suite["ok"],
        )


def print_report(report: dict[str, Any]) -> None:
    width = max(len(s["suite"]) for s in report["suites"]) + 2
    for suite in report["suites"]:
        mark = "PASS" if suite["ok"] else "FAIL"
        print(
            f"{mark}  {suite['suite']:<{width}} {suite['passed']}/{suite['total']} "
            f"({suite['pass_rate'] * 100:.0f}%, threshold {suite['threshold'] * 100:.0f}%)"
        )
        for case in suite["cases"]:
            if not case.get("passed"):
                print(f"      - {case['name']}: {json.dumps(case, default=str)[:300]}")
    print("\n" + ("all eval suites passed" if report["passed"] else "eval gate failed"))


async def main(argv: list[str]) -> int:
    report = run_suites()
    print_report(report)
    if "--local" not in argv and "--no-db" not in argv:
        try:
            from .. import db

            await db.init_pool()
            await persist(report)
            print("persisted to eval_run")
        except Exception as exc:  # noqa: BLE001 - reporting still matters without a database
            print(f"not persisted ({type(exc).__name__}): {exc}")
        finally:
            try:
                await db.close_pool()
            except Exception:  # noqa: BLE001
                pass
    if "--gate" in argv and not report["passed"]:
        return 1
    return 0


def entrypoint() -> None:
    raise SystemExit(asyncio.run(main(sys.argv[1:])))


if __name__ == "__main__":
    entrypoint()
