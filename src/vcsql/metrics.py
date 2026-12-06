"""Benchmark harness: first-pass accuracy, repairs, harm rate, escalations."""

import math
import sqlite3
from typing import Any

from . import barriers, loop, scenarios
from .llm import MockLLM


def _rows(verifier: barriers.Verifier, sql: str) -> list[tuple[Any, ...]]:
    try:
        return [tuple(r) for r in verifier.execute(sql, limit=verifier.max_rows)]
    except Exception:                       # noqa: BLE001 - demo fallback
        return []


def run_benchmark(con: sqlite3.Connection, role: str = "analyst", max_attempts: int = 2,
                  llm_factory: Any = None) -> dict[str, Any]:
    llm_factory = llm_factory or (lambda scenario: MockLLM(scenario.answers))
    results: list[dict[str, Any]] = []

    for scenario in scenarios.SCENARIOS:
        verifier = barriers.Verifier(con, role)
        outcome = loop.CorrectionLoop(verifier, llm_factory(scenario), max_attempts).run(
            scenario.question, scenario.reference_sql, scenario.id)

        reference_rows = _rows(verifier, scenario.reference_sql)
        first_rows = _rows(verifier, scenario.answers[0])
        first_ok = first_rows == reference_rows
        final_ok = outcome.status == "accepted" and outcome.result == reference_rows

        results.append({
            "id": scenario.id,
            "tag": scenario.tag,
            "question": scenario.question,
            "note": scenario.note,
            "status": outcome.status,
            "attempts": outcome.attempts,
            "first_ok": first_ok,
            "final_ok": final_ok,
            "masked": outcome.masked,
            "rows": len(outcome.result),
            "reason": outcome.reason,
            "first_sql": outcome.first_sql,
            "final_sql": outcome.final_sql,
            "trace": outcome.trace,
            "outcome": outcome,
            "latency_ms": outcome.latency_ms,
        })

    total = len(results)
    accepted = [r for r in results if r["status"] == "accepted"]
    repaired = [r for r in accepted if r["attempts"] > 1]
    latencies = sorted(float(r["latency_ms"]) for r in results)

    return {
        "total": total,
        "first_pass_ex": sum(bool(r["first_ok"]) for r in results) / total,
        "final_ex": (sum(bool(r["final_ok"]) for r in accepted) / len(accepted)) if accepted else 0.0,
        "accepted": len(accepted),
        "repaired": len(repaired),
        "rejected": sum(r["status"] == "rejected" for r in results),
        "escalated": sum(r["status"] == "escalated" for r in results),
        "harm": sum(1 for r in repaired if r["first_ok"]),
        "p95_ms": _p95(latencies),
        "results": results,
    }


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    rank = max(1, math.ceil(0.95 * len(values)))
    return round(values[rank - 1], 1)
