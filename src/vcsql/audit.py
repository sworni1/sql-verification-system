"""Append-only audit trail: every decision is a JSON line, replayable offline."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .loop import Outcome


@dataclass
class AuditRecord:
    ts: str
    scenario_id: str
    question: str
    status: str
    attempts: int
    masked: bool
    harm: int
    latency_ms: float
    reason: str
    first_sql: str
    final_sql: str
    barriers: list[dict] = field(default_factory=list)


def build_record(outcome: Outcome, role: str = "analyst") -> AuditRecord:
    barriers: list[dict] = []
    for step in outcome.trace:
        for verdict in step.verdicts:
            barriers.append({
                "attempt": step.attempt,
                "barrier": verdict.barrier,
                "ok": verdict.ok,
                "action": verdict.action,
                "code": verdict.code,
                "severity": verdict.severity,
                "message": verdict.message,
            })
    return AuditRecord(
        ts=datetime.now(UTC).isoformat(timespec="seconds"),
        scenario_id=outcome.scenario_id,
        question=outcome.question,
        status=outcome.status,
        attempts=outcome.attempts,
        masked=outcome.masked,
        harm=outcome.harm,
        latency_ms=round(outcome.latency_ms, 2),
        reason=outcome.reason,
        first_sql=outcome.first_sql,
        final_sql=outcome.final_sql,
        barriers=barriers,
    )


def append(path: Path | str, record: AuditRecord) -> None:
    """One JSON object per line; parent directories are created on demand."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(asdict(record), ensure_ascii=False) + "\n")


def read(path: Path | str) -> list[dict]:
    source = Path(path)
    if not source.exists():
        return []
    with source.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]
