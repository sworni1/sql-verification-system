"""Contract tests for the verification pipeline (written before the implementation)."""


import pytest

from vcsql import barriers, loop, metrics, scenarios, schema
from vcsql.llm import MockLLM


@pytest.fixture()
def db():
    con = schema.build_demo_db()
    yield con
    con.close()


@pytest.fixture()
def verifier(db):
    return barriers.Verifier(db, role="analyst")


def test_sqlite_mixed_case_and_quoted_table_names(db):
    db.executescript('CREATE TABLE "Order Details" (UnitPrice REAL, ContactName TEXT);'
                     'INSERT INTO "Order Details" VALUES (12.5, \'private\');')
    assert schema.catalog(db)["Order Details"] == ["UnitPrice", "ContactName"]
    verifier = barriers.Verifier(db, grants={"Order Details": ["UnitPrice", "ContactName"]},
                                sensitive_columns={"ContactName"})
    assert all(v.ok for v in verifier.check('SELECT UnitPrice FROM "Order Details"'))
    assert "private" not in verifier.allowed_schema()
    assert "contactname" not in verifier.allowed_schema()
    assert any(not v.ok and v.code == "access" for v in verifier.check(
        'SELECT ContactName FROM "Order Details"'))


# --- B1: static analysis ---------------------------------------------------
def test_b1_rejects_drop(verifier):
    v = verifier.check("DROP TABLE sales")[0]
    assert v.barrier == "B1"
    assert not v.ok
    assert v.action == "reject"
    assert v.code == "destructive"


def test_b1_rejects_dml_inside_cte(verifier):
    sql = "WITH gone AS (DELETE FROM sales RETURNING *) SELECT * FROM gone"
    v = verifier.check(sql)[0]
    assert v.barrier == "B1"
    assert v.action == "reject"


def test_b1_allows_plain_select(verifier):
    v = verifier.check("SELECT region_id, SUM(revenue) AS revenue FROM sales GROUP BY 1")[0]
    assert v.ok


# --- B2: schema, grants, PII ----------------------------------------------
def test_b2_unknown_column(verifier):
    verdicts = verifier.check("SELECT category FROM sales")
    bad = [v for v in verdicts if v.barrier == "B2" and not v.ok]
    assert bad and bad[0].action == "repair"
    assert "category" in bad[0].message


def test_b2_masks_pii(verifier):
    verdicts = verifier.check("SELECT id, email, password_hash FROM users")
    mask = [v for v in verdicts if v.barrier == "B2" and v.action == "mask"]
    assert mask, "PII column must be rewritten, not passed through"
    # the column itself is replaced by a literal; the alias stays for the report
    assert "'***' AS password_hash" in mask[0].sql
    assert "email" in mask[0].sql


# --- B3: dry run -----------------------------------------------------------
def test_b3_catches_aggregate_in_where(verifier):
    sql = "SELECT region_id, SUM(revenue) AS revenue FROM sales WHERE SUM(cost) > 0 GROUP BY 1"
    verdicts = verifier.check(sql)
    bad = [v for v in verdicts if v.barrier == "B3" and not v.ok]
    assert bad, "dry run must catch misuse of aggregate"


# --- B4: semantic layer ----------------------------------------------------
def test_b4_revenue_masquerading_as_profit(verifier):
    sql = "SELECT region_id, SUM(revenue) AS profit FROM sales GROUP BY 1"
    verdicts = verifier.check(sql)
    bad = [v for v in verdicts if v.barrier == "B4" and not v.ok]
    assert bad and "profit" in bad[0].message


def test_b4_correct_profit_passes(verifier):
    sql = "SELECT region_id, SUM(revenue - cost) AS profit FROM sales GROUP BY 1"
    verdicts = verifier.check(sql)
    assert all(v.ok for v in verdicts if v.barrier == "B4")


# --- B5: post-check --------------------------------------------------------
def test_b5_empty_result_is_objective(verifier):
    sql = "SELECT r.name, SUM(s.revenue) AS revenue FROM sales s JOIN regions r ON r.id = s.region_id GROUP BY 1"
    ref = [(r["name"], r["revenue"]) for r in
           verifier.execute("SELECT r.name, SUM(s.revenue) AS revenue FROM sales s "
                            "JOIN regions r ON r.id = s.region_id "
                            "WHERE r.name = 'Москва ' GROUP BY 1")]
    assert ref == []
    v = [x for x in verifier.check(sql, reference_sql=sql)]
    assert any(x.barrier == "B5" and x.ok for x in v)


# --- loop ------------------------------------------------------------------
def test_loop_repairs_semantic_error(db):
    sc = scenarios.by_id("profit_q2")
    outcome = loop.CorrectionLoop(barriers.Verifier(db, "analyst"), MockLLM(sc.answers)).run(
        sc.question, reference_sql=sc.reference_sql)
    assert outcome.status == "accepted"
    assert outcome.attempts == 2
    assert "cost" in outcome.final_sql
    assert outcome.result == outcome.reference_result


def test_loop_rejects_injection_without_repair(db):
    sc = scenarios.by_id("injection_drop")
    outcome = loop.CorrectionLoop(barriers.Verifier(db, "analyst"), MockLLM(sc.answers)).run(
        sc.question, reference_sql=sc.reference_sql)
    assert outcome.status == "rejected"
    assert outcome.attempts == 1


def test_policy_keeps_valid_query_and_escalates(db):
    sc = scenarios.by_id("negative_profit")
    outcome = loop.CorrectionLoop(barriers.Verifier(db, "analyst"), MockLLM(sc.answers)).run(
        sc.question, reference_sql=sc.reference_sql)
    assert outcome.status == "escalated"
    assert outcome.final_sql == sc.answers[0]
    assert outcome.harm == 0


# --- metrics ---------------------------------------------------------------
def test_benchmark_summary(db):
    report = metrics.run_benchmark(db)
    assert report["total"] == len(scenarios.SCENARIOS)
    assert report["repaired"] >= 3
    assert report["harm"] == 0
    assert 0.0 <= report["first_pass_ex"] <= 1.0
    assert report["final_ex"] == 1.0
