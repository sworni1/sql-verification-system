"""Tests for the LLM adapters: scripted answers, SQL extraction, HTTP payload shape."""

import json

import pytest

from vcsql.barriers import Signal
from vcsql.llm import MockLLM, OpenAICompatLLM, extract_sql


def test_mock_llm_walks_answers():
    llm = MockLLM(["bad", "good"])
    assert llm.generate("q") == "bad"
    assert llm.attempt == 1
    assert llm.repair("q", "bad", Signal("semantics", "profit", "wrong")) == "good"
    assert llm.attempt == 2
    assert llm.repair("q", "good", Signal("x", "y", "z")) == "good"  # clamps


@pytest.mark.parametrize("raw,expected", [
    ("```sql\nSELECT 1;\n```", "SELECT 1;"),
    ("```\nSELECT 2\n```", "SELECT 2;"),
    ("SELECT 3", "SELECT 3;"),
    ("SELECT 4;", "SELECT 4;"),
])
def test_extract_sql(raw, expected):
    assert extract_sql(raw) == expected


class _FakeResponse:
    def __init__(self, payload: dict):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def test_openai_compat_generate(monkeypatch):
    captured: dict = {}

    def fake_urlopen(request, timeout=60):
        captured["url"] = request.full_url
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return _FakeResponse({"choices": [{"message": {"content": "```sql\nSELECT 7;\n```"}}]})

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    llm = OpenAICompatLLM("https://api.example/v1", "secret", "model-x")
    assert llm.generate("сколько?", "DDL") == "SELECT 7;"

    assert captured["url"] == "https://api.example/v1/chat/completions"
    assert captured["body"]["model"] == "model-x"
    assert captured["body"]["temperature"] == 0
    assert "сколько?" in captured["body"]["messages"][1]["content"]


def test_openai_compat_repair_carries_signal(monkeypatch):
    captured: dict = {}

    def fake_urlopen(request, timeout=60):
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return _FakeResponse({"choices": [{"message": {"content": "SELECT 8;"}}]})

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    llm = OpenAICompatLLM("https://api.example/v1", "secret", "model-x")
    signal = Signal("semantics", "profit", "profit must be revenue - cost")
    assert llm.repair("прибыль?", "SELECT SUM(revenue) AS profit", signal) == "SELECT 8;"
    prompt = captured["body"]["messages"][1]["content"]
    assert "profit must be revenue - cost" in prompt
    assert "SELECT SUM(revenue) AS profit" in prompt


def test_llm_name_contains_model():
    llm = OpenAICompatLLM("https://api.example/v1", "k", "m")
    assert "m" in llm.name and "api.example" in llm.name
