"""Governed semantic layer: one definition per business metric."""

from dataclasses import dataclass
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope


@dataclass(frozen=True)
class Metric:
    name: str
    synonyms: tuple[str, ...]
    requires: frozenset[str]
    must_subtract: bool = False
    description: str = ""


METRICS: tuple[Metric, ...] = (
    Metric(
        name="profit",
        synonyms=("profit", "прибыль"),
        requires=frozenset({"revenue", "cost"}),
        must_subtract=True,
        description="profit = revenue - cost",
    ),
    Metric(
        name="revenue",
        synonyms=("revenue", "выручка", "доход"),
        requires=frozenset({"revenue"}),
        must_subtract=False,
        description="revenue = сумма выручки без вычета себестоимости",
    ),
)

_BY_ALIAS = {alias: m for m in METRICS for alias in m.synonyms}


@dataclass
class Violation:
    metric: str
    message: str
    hint: str = ""


def _columns(node: exp.Expr) -> set[str]:
    return {c.name.lower() for c in node.find_all(exp.Column)}


def check(tree: exp.Expr) -> list[Violation]:
    """Validate every projection whose alias matches a governed metric."""
    out: list[Violation] = []
    for select in tree.find_all(exp.Select):
        for projection in select.expressions:
            alias = (projection.alias_or_name or "").lower()
            metric = _BY_ALIAS.get(alias)
            if metric is None:
                continue
            expr = projection.this if isinstance(projection, exp.Alias) else projection
            cols = _columns(expr)
            missing = metric.requires - cols
            if missing:
                out.append(Violation(
                    metric.name,
                    f"поле «{alias}» определено как {metric.description}, "
                    f"в выражении нет: {', '.join(sorted(missing))}",
                    hint=f"используйте {metric.description}",
                ))
                continue
            has_sub = any(True for _ in expr.find_all(exp.Sub))
            if metric.must_subtract and not has_sub:
                out.append(Violation(
                    metric.name,
                    f"поле «{alias}» помечено как {metric.name}, но вычитания нет: "
                    f"фактически это {' + '.join(sorted(cols))}",
                    hint=f"перепишите как {metric.description}",
                ))
            elif not metric.must_subtract and has_sub:
                out.append(Violation(
                    metric.name,
                    f"поле «{alias}» помечено как {metric.name}, но выражение вычитает cost",
                    hint=f"оставьте только {metric.description}",
                ))
    return out


def governed_check(tree: exp.Expr, metrics: list[dict[str, Any]], dialect: str) -> list[Violation]:
    """Compare resolved syntax, without claiming algebraic or join equivalence.

    Canonical formulas use physical table names. Derived projections are expanded
    recursively; ambiguous set-operation lineage requires manual review.
    """
    if not metrics:
        return []
    scopes = {id(s.expression): s for s in traverse_scope(tree)}

    def expand(node: exp.Expr, scope: Scope, depth: int = 0) -> exp.Expr:
        if depth > 30:
            raise ValueError("lineage_depth")

        def replace(item: exp.Expr) -> exp.Expr:
            if not isinstance(item, exp.Column):
                return item
            source = scope.sources.get(item.table)
            if isinstance(source, exp.Table):
                return exp.column(item.name.lower(), table=source.name.lower())
            if isinstance(source, Scope) and isinstance(source.expression, exp.Select):
                projections = [p for p in source.expression.expressions
                               if p.alias_or_name.lower() == item.name.lower()]
                if len(projections) == 1:
                    projection = projections[0]
                    return expand(projection.this if isinstance(projection, exp.Alias)
                                  else projection, source, depth + 1)
            raise ValueError("unresolved_metric_lineage")

        return node.transform(replace)

    branches = list(tree.find_all(exp.Select)) if isinstance(tree, exp.SetOperation) else [tree]
    violations = []
    for branch in branches:
        if not isinstance(branch, exp.Select):
            raise ValueError("unsupported_metric_query")
        scope = scopes[id(branch)]
        outputs = {p.alias_or_name.lower(): p for p in branch.expressions}
        if len(outputs) != len(branch.expressions):
            raise ValueError("duplicate_output_alias")
        aliases = {m["output_alias"].lower() for m in metrics}
        dimensions = set.intersection(*(set(m["dimensions"]) for m in metrics)) if metrics else set()
        for metric in metrics:
            alias = metric["output_alias"].lower()
            projection = outputs.get(alias)
            if projection is None:
                violations.append(Violation(alias, "required_metric_alias_missing", alias))
                continue
            formula = sqlglot.parse_one(metric["expression"], read=dialect)
            expression = projection.this if isinstance(projection, exp.Alias) else projection
            resolved = expand(expression, scope)
            if resolved != formula:
                violations.append(Violation(alias, "metric_formula_mismatch", metric["expression"]))
        for alias, projection in outputs.items():
            if alias not in aliases:
                expression = projection.this if isinstance(projection, exp.Alias) else projection
                if expand(expression, scope).sql(dialect=dialect) not in dimensions:
                    violations.append(Violation(alias, "dimension_not_allowed"))
    return violations
