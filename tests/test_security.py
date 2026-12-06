"""Adversarial access and execution contracts, independent of demo metrics."""

import sqlite3

import pytest

from vcsql.barriers import Verifier
from vcsql.execution import SQLiteExecutor
from vcsql.llm import MockLLM
from vcsql.loop import CorrectionLoop
from vcsql.schema import build_demo_db


@pytest.fixture()
def db():
    con = build_demo_db()
    yield con
    con.close()


@pytest.mark.parametrize("sql", [
    "SELECT u.email FROM users u",
    "WITH x AS (SELECT email FROM users) SELECT * FROM x",
    "SELECT x.email FROM (SELECT email FROM users) x",
    "SELECT u.* FROM users u",
    "SELECT id FROM users UNION SELECT email FROM users",
    "SELECT upper(u.email) FROM users u",
    "SELECT id FROM users WHERE email = 'secret'",
    "SELECT id FROM users ORDER BY email",
    "SELECT a.email FROM users a JOIN users b ON a.id=b.id",
    "WITH users AS (SELECT email FROM main.users) SELECT * FROM users",
])
def test_column_grants_cannot_be_bypassed(db, sql):
    verdicts = Verifier(db, "auditor").check(sql)
    assert any(not v.ok for v in verdicts)
    assert all(v.barrier != "B5" for v in verdicts)


@pytest.mark.parametrize("sql", [
    "SELECT upper(password_hash) FROM users",
    "SELECT password_hash || 'x' FROM users",
    "SELECT id FROM users WHERE password_hash='x'",
    "SELECT id FROM users ORDER BY password_hash",
    "SELECT password_hash AS p FROM users ORDER BY p",
    "SELECT password_hash AS p FROM users ORDER BY 1",
    "SELECT upper(x.p) FROM (SELECT password_hash AS p FROM users) x",
    "WITH x AS (SELECT password_hash AS p FROM users) SELECT 1 FROM x WHERE p='s'",
    "SELECT 1 FROM (SELECT password_hash p FROM users UNION SELECT password_hash p FROM users) x WHERE p='s'",
    "SELECT u.* FROM users u",
    "SELECT 1 FROM users a JOIN users b ON a.password_hash=b.password_hash",
])
def test_sensitive_values_cannot_influence_output(db, sql):
    assert any(not v.ok for v in Verifier(db).check(sql))


@pytest.mark.parametrize("sql", [
    "SELECT pg_sleep(1)", "SELECT random()", "SELECT load_extension('x')",
    "SELECT * INTO backup FROM users", "SELECT * FROM users FOR UPDATE",
    "PRAGMA query_only=OFF", "ATTACH DATABASE ':memory:' AS other",
    "CREATE TABLE copy AS SELECT * FROM users",
])
def test_ast_fails_closed(db, sql):
    verdict = Verifier(db).check(sql)[0]
    assert not verdict.ok
    assert verdict.action == "reject"


@pytest.mark.parametrize("sql", [
    "WITH x AS (SELECT id FROM users) SELECT x.id FROM x",
    "SELECT x.id FROM (SELECT id FROM users) x",
    "SELECT id FROM users UNION SELECT role_id FROM users",
    "SELECT r.* FROM regions r",
])
def test_valid_derived_sources(db, sql):
    assert all(v.ok for v in Verifier(db, "auditor").check(sql))


def test_result_is_executed_once(db):
    executed = []
    db.set_trace_callback(executed.append)
    outcome = CorrectionLoop(Verifier(db), MockLLM(["SELECT name FROM regions"])).run("q")
    assert outcome.status == "accepted"
    assert len(outcome.result) == 3
    assert executed.count("SELECT name FROM regions") == 1


def test_verify_never_executes_main_query(db):
    executed = []
    db.set_trace_callback(executed.append)
    outcome = CorrectionLoop(Verifier(db), MockLLM(["SELECT name FROM regions"])).run(
        "q", mode="verify")
    assert outcome.status == "verified"
    assert outcome.result == []
    assert outcome.coverage["B5"] == "skipped"
    assert "SELECT name FROM regions" not in executed


def test_row_limit_escalates(db):
    verifier = Verifier(db, max_rows=1)
    verdicts = verifier.check("SELECT name FROM regions")
    assert verdicts[-1].code == "truncated"
    assert verifier.result.truncated
    assert len(verifier.result.rows) == 1


def test_byte_limit(db):
    result = SQLiteExecutor(db).query("SELECT name FROM regions", max_bytes=8)
    assert result.truncated
    assert result.rows == []


def test_read_only_file_and_authorizer(tmp_path):
    path = tmp_path / "target.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE data (value TEXT)")
    con.commit()
    con.close()
    executor = SQLiteExecutor.open(str(path))
    try:
        assert executor.query("SELECT * FROM data").rows == []
        with pytest.raises(sqlite3.DatabaseError):
            executor.query("INSERT INTO data VALUES ('write')")
        with pytest.raises(sqlite3.DatabaseError):
            executor.query("PRAGMA query_only=OFF")
    finally:
        executor.con.close()
    with pytest.raises(FileExistsError):
        build_demo_db(str(path))


def test_missing_file_is_not_created(tmp_path):
    path = tmp_path / "missing.db"
    with pytest.raises(sqlite3.OperationalError):
        SQLiteExecutor.open(str(path))
    assert not path.exists()


def test_cancellation_and_timeout(db):
    executor = SQLiteExecutor(db, timeout=0.001)
    with pytest.raises(sqlite3.OperationalError):
        executor.query("WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n) "
                       "SELECT sum(x) FROM n")
    executor.cancel()
    with pytest.raises(sqlite3.OperationalError, match="cancelled"):
        executor.query("SELECT 1")


def test_model_only_receives_authorized_schema(db):
    class CapturingLLM(MockLLM):
        def generate(self, question, schema_ddl=""):
            assert "audit_log" not in schema_ddl
            assert "password_hash" not in schema_ddl
            assert "regions" in schema_ddl
            return super().generate(question, schema_ddl)

    outcome = CorrectionLoop(Verifier(db), CapturingLLM(["SELECT 1"])).run("q")
    assert outcome.status == "accepted"


@pytest.mark.parametrize("sql", [
    "SELECT u.email, missing FROM users u",
    "SELECT missing FROM audit_log",
    "SELECT u.email FROM users u JOIN users v ON u.id=v.id WHERE missing=1",
])
def test_schema_error_cannot_hide_access_violation(db, sql):
    verdicts = Verifier(db, "auditor" if "audit_log" not in sql else "analyst").check(sql)
    assert verdicts[-1].action == "reject"
    assert verdicts[-1].code == "access"
