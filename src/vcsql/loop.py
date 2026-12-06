"""Correction loop with a conservative stop policy (accept / repair / escalate / reject)."""

import time
from dataclasses import dataclass, field

import sqlglot
from sqlglot.errors import ParseError

from .barriers import Signal, Verdict, Verifier
from .llm import LLM


@dataclass
class TraceStep:
    attempt: int
    sql: str
    verdicts: list[Verdict]


@dataclass
class Outcome:
    scenario_id: str
    question: str
    status: str                       # accepted | escalated | rejected
    first_sql: str
    final_sql: str
    attempts: int = 0
    trace: list[TraceStep] = field(default_factory=list)
    result: list[tuple] = field(default_factory=list)
    reference_result: list[tuple] = field(default_factory=list)
    masked: bool = False
    harm: int = 0
    latency_ms: float = 0.0
    reason: str = ""
    truncated: bool = False
    row_count: int = 0
    coverage: dict[str, str] = field(default_factory=dict)


class CorrectionLoop:
    def __init__(self, verifier: Verifier, llm: LLM, max_attempts: int = 3):
        if not 1 <= max_attempts <= 3:
            raise ValueError("max_attempts must be between 1 and 3")
        self.verifier = verifier
        self.llm = llm
        self.max_attempts = max_attempts

    def run(self, question: str, reference_sql: str | None = None,
            scenario_id: str = "", *, mode: str = "execute") -> Outcome:
        started = time.perf_counter()
        first = sql = self.llm.generate(question, self.verifier.allowed_schema())
        outcome = Outcome(scenario_id=scenario_id, question=question, status="escalated",
                          first_sql=first, final_sql=first)

        for attempt in range(1, self.max_attempts + 1):
            outcome.attempts = attempt
            verdicts = self.verifier.check(sql, reference_sql, mode=mode)
            if self.verifier.result is not None:
                outcome.truncated = self.verifier.result.truncated
                outcome.row_count = len(self.verifier.result.rows)
            outcome.coverage = {f"B{i}": "not_run" for i in range(1, 6)}
            for verdict in verdicts:
                outcome.coverage[verdict.barrier] = (
                    "skipped" if verdict.action == "skip" else "passed" if verdict.ok else "failed")
            b5 = next((v for v in verdicts if v.barrier == "B5"), None)
            outcome.coverage["B5_rows"] = (
                "skipped" if mode == "verify" else "not_run" if b5 is None or outcome.truncated
                else "passed" if b5.ok else "failed")
            outcome.coverage["B5_full_set"] = (
                "not_run" if outcome.truncated else outcome.coverage["B5"])

            for verdict in verdicts:
                if verdict.sql:
                    sql = verdict.sql
                    outcome.masked = True

            outcome.trace.append(TraceStep(attempt, sql, verdicts))
            blocking = next((v for v in verdicts if not v.ok), None)

            if blocking is None:
                outcome.status = "verified" if mode == "verify" else "accepted"
                if self.verifier.result is not None:
                    outcome.result = self.verifier.result.rows
                    outcome.truncated = self.verifier.result.truncated
                break

            if blocking.action == "fail":
                outcome.status = "failed"
                outcome.reason = blocking.code
                break

            if blocking.action == "reject":
                outcome.status = "rejected"
                outcome.reason = blocking.message
                break

            if blocking.severity == "weak":
                outcome.status = "escalated"
                outcome.reason = blocking.message
                break

            if attempt == self.max_attempts:
                outcome.status = "escalated"
                outcome.reason = f"бюджет итераций исчерпан: {blocking.message}"
                break

            signal = Signal(code=blocking.code, obj=_object_of(blocking.message),
                            message=blocking.message + (f" ({blocking.hint})" if blocking.hint else ""))
            repaired = self.llm.repair(question, sql, signal)
            try:
                repeated = sqlglot.parse(repaired, read=self.verifier.dialect) == sqlglot.parse(
                    sql, read=self.verifier.dialect)
            except ParseError:
                repeated = repaired.strip().rstrip(";") == sql.strip().rstrip(";")
            if repeated:
                outcome.reason = "повтор SQL: бюджет исправления остановлен"
                break
            sql = repaired

        outcome.final_sql = sql
        if reference_sql and self.verifier.result is not None:
            outcome.reference_result = self._rows(reference_sql)
        outcome.latency_ms = (time.perf_counter() - started) * 1000
        return outcome

    def _rows(self, sql: str) -> list[tuple]:
        return [tuple(r) for r in self.verifier.execute(sql, limit=self.verifier.max_rows)]


def _object_of(message: str) -> str:
    for token in ("SELECT", "FROM", "WHERE", "HAVING"):
        if token in message:
            return token
    return "query"
