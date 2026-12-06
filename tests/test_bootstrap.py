"""Configuration bootstrap must preserve secrets and never require a shared password."""

import importlib.util
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location("start", Path(__file__).parents[1] / "start.py")
assert SPEC and SPEC.loader
bootstrap = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bootstrap)


def test_fresh_configuration_and_idempotent_rerun(tmp_path):
    first = bootstrap.prepare_environment(tmp_path)
    content = (tmp_path / ".env").read_bytes()
    assert len(first["VCSQL_ADMIN_PASSWORD"]) >= 12
    assert first["NORTHWIND_DB_PASSWORD"] != first["NORTHWIND_READER_PASSWORD"]
    assert bootstrap.prepare_environment(tmp_path) == first
    assert (tmp_path / ".env").read_bytes() == content


def test_existing_credentials_are_preserved_and_empty_template_is_filled(tmp_path):
    (tmp_path / ".env").write_text(
        "# Existing config\nDEEPSEEK_API_KEY=private-key\n"
        "NORTHWIND_DB_PASSWORD=keep-this\nVCSQL_ADMIN_PASSWORD=\n", encoding="utf-8")
    values = bootstrap.prepare_environment(tmp_path)
    assert values["DEEPSEEK_API_KEY"] == "private-key"
    assert values["NORTHWIND_DB_PASSWORD"] == "keep-this"
    assert values["VCSQL_ADMIN_PASSWORD"]
    assert "# Existing config" in (tmp_path / ".env").read_text(encoding="utf-8")


def test_separate_checkouts_do_not_share_postgres_volumes(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    a = bootstrap.prepare_environment(first)
    b = bootstrap.prepare_environment(second)
    assert a["COMPOSE_PROJECT_NAME"] != b["COMPOSE_PROJECT_NAME"]
    assert bootstrap.prepare_environment(first)["COMPOSE_PROJECT_NAME"] == a["COMPOSE_PROJECT_NAME"]


def test_existing_legacy_installation_keeps_its_volume(tmp_path):
    state = tmp_path / ".docker-state"
    state.mkdir()
    (state / "service.db").touch()
    assert bootstrap.prepare_environment(tmp_path)["COMPOSE_PROJECT_NAME"] == "vcsql-northwind"


def test_explicit_project_is_saved_and_cannot_be_changed_in_place(tmp_path):
    assert bootstrap.prepare_environment(tmp_path, "custom")["COMPOSE_PROJECT_NAME"] == "custom"
    assert bootstrap.prepare_environment(tmp_path)["COMPOSE_PROJECT_NAME"] == "custom"
    with pytest.raises(ValueError, match="separate clone"):
        bootstrap.prepare_environment(tmp_path, "another")
