# ADR 0002: Repair only on objective signals, escalate on weak ones

- Status: Accepted
- Date: 2026-10-29

## Context

The correction loop is the part that can improve accuracy and the part that can destroy it. If a
candidate fails a check, there are two moves: rewrite it and try again, or stop and hand it to a
person. The second move costs human time; the first costs trust, because the failure is asymmetric.

A failed repair is visible: the user gets no answer and knows it. A successful-looking bad repair is
invisible: the query executes, returns plausible numbers, and nobody re-derives them. The loop is
therefore optimizing in the dark unless it knows which signals justify a rewrite.

DIN-SQL (Pourreza and Rafiei, NeurIPS 2023) reports 74.2 % EX, and the same paper reports that
coarse self-correction drops GPT-4 from 74.2 % to 70.0 %, while careful correction preserves 74.2 %.
A repair mechanism is not automatically an improvement; without a stop criterion it regresses.

## Decision

Classify every blocking verdict by the strength of its evidence, and let strength decide the action.

**Objective signals — rewrite allowed.** The failure is provable without judging the intent:

- the engine rejects the statement (syntax, `misuse of aggregate`, unknown column at prepare time);
- the schema catalog has no such table or column;
- the role has no grant for the table or column;
- the semantic layer shows the projection contradicts a governed metric definition;
- the result is empty or all-NULL while the reference returns rows;
- the result multiset differs from the reference SQL.

**Weak signals — escalate, never rewrite.**

- negative values in an otherwise valid result (usually a data question, not a SQL question);
- an expensive plan (full scan of a large table) — a warning attached to the outcome.

**Hard stops — reject.**

- destructive statement, multiple statements, not a query;
- missing grant where a rewrite would have to widen access.

Budget: at most two attempts (the initial one and one repair). A second blocking verdict is an
escalation with reason "iteration budget exhausted". Every attempt and verdict is kept on the
`Outcome` for audit, because the decision to publish must be explainable after the fact.

Metric that guards the policy: **harm rate** — the share of initially correct queries the loop
changed; it must stay at zero. Higher escalation rate is the deliberate price: `accept / repair /
reject / escalate` is a policy, not an error handler.

## Consequences

Positive:

- A correct query is never rewritten because of a suspicious-looking number; in the demo the only
  first-pass-correct query (`negative_profit`) is escalated with its SQL untouched, `harm` = 0.
- Every escalation carries a reason and a machine code, so human review starts from evidence.
- The policy is testable: four tests pin reject-without-repair, repair-then-accept,
  escalate-without-rewrite and budget exhaustion.

Negative:

- Some queries a more aggressive loop would have fixed are escalated; automation drops, human load rises.
- The objective/weak split is a judgement encoded in `Verdict.severity`; new barriers need review.
- B5's strongest checks require reference SQL; without it the loop loses most objective signals.
- Two attempts may be too few for multi-error queries; the budget is a constructor parameter.

## Alternatives considered

**Always repair up to N attempts.** Maximizes automation and is the default of most self-correction
pipelines. Rejected: no stop criterion, so a data anomaly is treated as a SQL bug and a valid query
is rewritten; harm is invisible by construction, and the DIN-SQL regression is exactly this failure.

**Never repair; always escalate.** Safest and simplest. Rejected: schema and semantic errors are
mechanically fixable and routing all of them to a human wastes the cheapest wins — 4 of 7 demo
scenarios are fixed this way without risking a correct query.

**Repair on any anomaly, including weak ones.** Rejected: negative profit is usually a fact about the
business (a loss-making deal), not a defect in the SQL; rewriting hides the fact and yields a
cleaner-looking wrong answer.
