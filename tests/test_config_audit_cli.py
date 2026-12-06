"""Tests for configuration, audit trail, CLI and barrier edge cases."""

import json

import pytest

from vcsql import audit, barriers, loop, schema
from vcsql.cli import main
from vcsql.config import Settings
from vcsql.llm import MockLLM


@pytest.fixture()
def db():
    con = schema.build_demo_db()
    yield con
    con.close()


# --- config ----------------------------------------------------------------
def test_settings_defaults():
    s = Settings.from_env({})
    assert s.role == "analyst"
    assert s.max_attempts == 2
    assert s.audit_log is None
    assert not s.uses_live_model


def test_settings_from_env():
    s = Settings.from_env({"VCSQL_ROLE": "auditor", "VCSQL_MAX_ATTEMPTS": "3",
                           "VCSQL_AUDIT_LOG": "out/a.jsonl", "OPENAI_API_KEY": "k"})
    assert s.role == "auditor" and s.max_attempts == 3
    assert str(s.audit_log).endswith("a.jsonl")
    assert s.uses_live_model


def test_settings_rejects_bad_attempts():
    with pytest.raises(ValueError):
        Settings.from_env({"VCSQL_MAX_ATTEMPTS": "0"})
    with pytest.raises(ValueError):
        Settings.from_env({"VCSQL_MAX_ATTEMPTS": "two"})


# --- audit -----------------------------------------------------------------
def test_audit_roundtrip(db, tmp_path):
    outcome = loop.CorrectionLoop(barriers.Verifier(db), MockLLM(["SELECT 1"])).run(
        "сколько строк?", None, "smoke")
    record = audit.build_record(outcome, "analyst")
    path = tmp_path / "nested" / "audit.jsonl"
    audit.append(path, record)
    audit.append(path, record)

    lines = audit.read(path)
    assert len(lines) == 2
    assert lines[0]["scenario_id"] == "smoke"
    assert lines[0]["status"] == "accepted"
    assert isinstance(lines[0]["barriers"], list)


def test_audit_read_missing_file(tmp_path):
    assert audit.read(tmp_path / "absent.jsonl") == []


# --- CLI -------------------------------------------------------------------
def test_cli_bench_json(capsys):
    assert main(["bench", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["total"] == 7
    assert payload["harm"] == 0
    assert payload["final_ex"] == 1.0


def test_cli_verify_accepted(capsys):
    assert main(["verify", "--scenario", "profit_q2", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "accepted"
    assert "cost" in payload["final_sql"]


def test_cli_verify_rejected_exit_code(capsys):
    assert main(["verify", "--scenario", "injection_drop", "--json"]) == 3
    assert json.loads(capsys.readouterr().out)["status"] == "rejected"


def test_cli_verify_requires_scenario_or_key():
    assert main(["verify", "что-то"]) == 2


def test_cli_schema(capsys):
    assert main(["schema"]) == 0
    assert "password_hash*" in capsys.readouterr().out


def test_cli_human_output(capsys):
    assert main(["bench"]) == 0
    assert main(["verify", "--scenario", "profit_q2"]) == 0
    assert "profit" in capsys.readouterr().out


def test_cli_operations(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("VCSQL_SERVICE_URL", "sqlite:///" + (tmp_path / "service.db").as_posix())
    assert main(["doctor"]) == 2
    assert main(["init"]) == 0
    assert main(["doctor"]) == 0
    monkeypatch.setattr("getpass.getpass", lambda _: "long-password-123")
    assert main(["users", "first@example.test", "--role", "admin"]) == 0
    assert "initialized" in capsys.readouterr().out


# --- barrier edge cases ----------------------------------------------------
def test_multiple_statements_rejected(db):
    verdict = barriers.Verifier(db).check("SELECT 1; SELECT 2")[0]
    assert verdict.code == "multiple_statements" and verdict.action == "reject"


def test_join_limit(db):
    sql = ("SELECT 1 FROM sales a JOIN sales b ON 1=1 JOIN sales c ON 1=1 "
           "JOIN sales d ON 1=1 JOIN sales e ON 1=1 JOIN sales f ON 1=1")
    verdict = barriers.Verifier(db).check(sql)[0]
    assert verdict.code == "complexity"


def test_unknown_function(db):
    verdict = barriers.Verifier(db).check("SELECT mystery(revenue) FROM sales")[0]
    assert verdict.code == "function"


def test_auditor_cannot_read_password_hash(db):
    verdicts = barriers.Verifier(db, "auditor").check("SELECT password_hash FROM users")
    bad = [v for v in verdicts if v.barrier == "B2" and not v.ok]
    assert bad and bad[0].action == "reject" and bad[0].code == "access"


def test_auditor_column_grant(db):
    allowed = barriers.Verifier(db, "auditor").check("SELECT id, role_id FROM users")
    assert all(v.ok for v in allowed if v.barrier == "B2")

    denied = barriers.Verifier(db, "auditor").check("SELECT email FROM users")
    bad = [v for v in denied if v.barrier == "B2" and not v.ok]
    assert bad and bad[0].code == "access"


def test_star_select_rejected_when_columns_are_closed(db):
    verdicts = barriers.Verifier(db, "analyst").check("SELECT * FROM users")
    bad = [v for v in verdicts if v.barrier == "B2" and not v.ok]
    assert bad and "password_hash" in bad[0].message


def test_budget_exhaustion_escalates(db):
    bad = "SELECT category, SUM(revenue) AS revenue FROM sales GROUP BY category"
    outcome = loop.CorrectionLoop(barriers.Verifier(db), MockLLM([bad, bad]), max_attempts=2).run(
        "выручка по категориям", None, "loop")
    assert outcome.status == "escalated"
    assert "повтор SQL" in outcome.reason
    assert outcome.attempts == 1


def test_multiset_compare_ignores_row_order(db):
    verifier = barriers.Verifier(db)
    a = "SELECT name FROM regions ORDER BY name"
    b = "SELECT name FROM regions ORDER BY name DESC"
    assert verifier._multiset(verifier.execute(a)) == verifier._multiset(verifier.execute(b))
