# ADR 0001: Five deterministic barriers around generated SQL

- Status: Accepted
- Date: 2026-10-29
- Deciders: prototype authors

## Context

The system turns a business question into SQL with an LLM and executes the result against a
SQLite warehouse. Two failure classes matter, and they need different treatment:

1. **Unsafe statements.** Prompt injection in the question (or in table comments, in a real
   deployment) can make the model emit `DROP`, `DELETE` or a second statement. These are not
   "wrong answers" — they are incidents, and they must not reach the database at all.
2. **Plausible wrong answers.** A query can parse, execute, and return numbers that look right
   while answering a different question: `SUM(revenue) AS profit` is the canonical example.
   Nothing in the database complains, the user does not notice, and the error propagates into a
   report.

Execution alone catches only the first class partially and the second class not at all. A model
asked to critique its own SQL is correlated with the generator, non-deterministic, and can be
steered by the same injected text.

## Decision

Verify every candidate with five deterministic barriers in a fixed order, each returning a single
structured `Verdict`:

| Barrier | Question it answers | Mechanism |
|---|---|---|
| B1 | Is this one safe read-only query? | `sqlglot` AST: exactly one statement, at least one `SELECT`, no DML/DDL anywhere including CTEs, function whitelist, at most 4 joins |
| B2 | Does it touch objects this role may read, and nothing sensitive? | catalog from `PRAGMA table_info`, per-role table/column grants, `SELECT *` rejected when it would expose PII or closed columns, PII projections rewritten to the literal `'***'` |
| B3 | Will the engine accept it, and is the plan sane? | `EXPLAIN QUERY PLAN` plus `SELECT * FROM (...) LIMIT 0` on a `PRAGMA query_only = ON` connection |
| B4 | Does it compute the metric it claims? | governed definitions: `profit` requires `revenue` and `cost` and a subtraction; `revenue` must not subtract |
| B5 | Does the result match the known-good answer? | empty/NULL result against a non-empty reference, multiset comparison with reference SQL, negative values as a weak anomaly |

Rules that make the set a pipeline rather than a checklist:

- The first barrier with `ok = false` stops the pass; later verdicts are not computed.
- A rewrite produced by a barrier (PII masking) is re-parsed and continues through the remaining
  barriers, so it cannot bypass B3–B5.
- Every barrier is pure with respect to the question: it never asks the model for an opinion.

## Consequences

Positive:

- The decision to publish is deterministic and auditable: same SQL and same state produce the
  same verdicts, and each verdict carries a machine-readable code.
- Barrier behaviour is unit-testable without a model; the 39-test suite covers the contract offline.
- Cost is local CPU: the whole seven-scenario run has p95 ≈ 13 ms with the scripted model.
- Safety does not depend on the model obeying instructions: B1 makes destructive SQL
  unexecutable, B2 masks PII even when the role technically has access, and `query_only` is a
  second line of defence.

Negative:

- Five maintenance surfaces. The function whitelist and the grants table need owners; a new
  legitimate function requires a code change.
- B4 is only as good as the semantic layer. Two metrics are encoded; an ungoverned alias passes
  unchecked.
- B5 needs a reference SQL. Without one, only the negative-value anomaly is detectable.
- Static rules can reject a valid query (for example, a legitimate six-table join), and that
  rejection is visible to the user — accepted as the cheaper failure mode, see ADR 0002.
- Barriers constrain the generator; they do not improve it. First-pass accuracy is unchanged.

## Alternatives considered

**Dry run only.** Execute on a read-only replica and treat engine errors as the signal. Cheapest
option, and it does catch syntax, type and aggregate-placement errors. Rejected because it cannot
see the most expensive class: a query that runs fine and answers the wrong question. It also says
nothing about PII, grants or destructive intent once a statement happens to parse.

**LLM critic only.** Ask a second model (or the same one) to review the SQL. Rejected because the
critic shares the generator's blind spots and its input channel, so injected text can steer both;
its verdicts are non-deterministic, cannot be regression-tested, add latency and cost per attempt,
and leave no stable audit record. A critic can be added later as an extra signal, but it cannot be
the stop criterion.
