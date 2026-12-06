"""Structural metric matching and explicit gaps in business coverage."""

import pytest

from vcsql.barriers import Verifier
from vcsql.schema import build_demo_db


@pytest.mark.parametrize("sql,ok", [
    ("SELECT SUM(s.revenue-s.cost) AS profit FROM sales s", True),
    ("WITH x AS (SELECT revenue, cost FROM sales) SELECT SUM(x.revenue-x.cost) profit FROM x", True),
    ("SELECT SUM(s.revenue+s.cost) AS profit FROM sales s", False),
    ("SELECT SUM(s.cost-s.revenue) AS profit FROM sales s", False),
    ("SELECT SUM(s.revenue) AS wrong FROM sales s", False),
    ("SELECT region_id, SUM(revenue-cost) profit FROM sales GROUP BY region_id", False),
])
def test_canonical_formula(sql, ok):
    db = build_demo_db()
    try:
        verifier = Verifier(db, metrics=[{"output_alias": "profit", "expression": "SUM(sales.revenue - sales.cost)", "dimensions": []}])
        verdicts = verifier.check(sql, mode="verify")
        assert all(v.ok for v in verdicts) == ok, verdicts
    finally:
        db.close()


@pytest.mark.parametrize("constraints,code", [
    ({"min_value": 10}, "metric_anomaly"),
    ({"max_rows": 0}, "metric_anomaly"),
    ({"external_check": True}, "constraint_unavailable"),
    ({"min_value": "not-numeric"}, "metric_anomaly"),
    ({"min_value": 1, "max_value": 9, "nullable": False}, ""),
])
def test_result_constraints(constraints, code):
    db = build_demo_db()
    try:
        verifier = Verifier(db, metrics=[{"output_alias": "n", "expression": "COUNT(regions.id)", "dimensions": [], "constraints": constraints}])
        assert verifier.check("SELECT COUNT(id) AS n FROM regions")[-1].code == code
    finally:
        db.close()
