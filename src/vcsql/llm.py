"""LLM adapters: a deterministic mock for offline demos, and any OpenAI-compatible API."""

import json
import os
import urllib.request
from typing import Protocol

from .barriers import Signal


class LLM(Protocol):
    """Anything that can answer a question and repair a rejected query."""

    def generate(self, question: str, schema_ddl: str = "") -> str: ...

    def repair(self, question: str, sql: str, signal: Signal) -> str: ...


SYSTEM_PROMPT = """Ты генерируешь SQL для SQLite по схеме базы.
Правила: один запрос SELECT; без DML/DDL; только перечисленные таблицы и столбцы.
Метрики: profit = revenue - cost; revenue = сумма revenue.
Отвечай только SQL в блоке ```sql ... ```."""


class MockLLM:
    """Scripted answers: attempt N returns answers[N]. No network, fully deterministic."""

    name = "mock (scripted)"

    def __init__(self, answers: list[str]):
        self.answers = answers
        self._idx = 0

    def generate(self, question: str, schema_ddl: str = "") -> str:
        self._idx = 0
        return self.answers[self._idx]

    def repair(self, question: str, sql: str, signal: Signal) -> str:
        self._idx = min(self._idx + 1, len(self.answers) - 1)
        return self.answers[self._idx]

    @property
    def attempt(self) -> int:
        return self._idx + 1


class OpenAICompatLLM:
    """Real model through any OpenAI-compatible endpoint (OpenAI, DeepSeek, local vLLM)."""

    def __init__(self, base_url: str | None = None, api_key: str | None = None,
                 model: str | None = None, timeout: int = 30):
        self.base_url = (base_url or os.getenv("OPENAI_BASE_URL")
                         or "https://api.openai.com/v1").rstrip("/")
        self.api_key = api_key or os.getenv("OPENAI_API_KEY", "")
        self.model = model or os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        self.timeout = timeout
        self.name = f"{self.model} @ {self.base_url}"
        self._calls = 0
        self._schema = ""
        self.dialect = "sqlite"

    def _system(self) -> str:
        return SYSTEM_PROMPT.replace("SQLite", self.dialect)

    def generate(self, question: str, schema_ddl: str = "") -> str:
        self._schema = schema_ddl
        return self._chat([
            {"role": "system", "content": self._system()},
            {"role": "user", "content": f"Схема:\n{schema_ddl}\n\nВопрос: {question}"},
        ])

    def repair(self, question: str, sql: str, signal: Signal) -> str:
        return self._chat([
            {"role": "system", "content": self._system()},
            {"role": "user", "content": (
                f"Схема:\n{self._schema}\nВопрос: {question}\n\nПредыдущий SQL:\n{sql}\n\n"
                f"Проверка отклонила его: {signal.as_text()}\n"
                "Исправь запрос и верни только SQL.")},
        ])

    def _chat(self, messages: list[dict]) -> str:
        payload = json.dumps({"model": self.model, "messages": messages,
                              "temperature": 0}).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions", data=payload,
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.api_key}"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        self._calls += 1
        return extract_sql(body["choices"][0]["message"]["content"])


def extract_sql(text: str) -> str:
    """Pull the SQL out of a fenced block, or return the cleaned answer."""
    text = text.strip()
    if "```" in text:
        chunks = text.split("```")
        for chunk in chunks:
            body = chunk.strip()
            if body.lower().startswith("sql"):
                body = body[3:].strip()
            if body:
                return body.rstrip(";") + ";"
    return text.rstrip(";") + ";"
