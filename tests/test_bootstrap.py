"""Configuration bootstrap must preserve secrets and never require a shared password."""

import importlib.util
from pathlib import Path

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
