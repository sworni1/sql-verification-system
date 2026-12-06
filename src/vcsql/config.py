"""Runtime configuration, read once from the environment (12-factor style)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


def _int(env: Mapping[str, str], key: str, default: int) -> int:
    raw = env.get(key)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{key} must be an integer, got {raw!r}") from exc


@dataclass(frozen=True)
class Settings:
    """Everything the pipeline needs to know about its environment."""

    role: str = "analyst"
    max_attempts: int = 2
    max_rows: int = 1000
    db_path: str = ":memory:"
    audit_log: Path | None = None
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-4o-mini"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        audit = env.get("VCSQL_AUDIT_LOG", "").strip()
        attempts = _int(env, "VCSQL_MAX_ATTEMPTS", 2)
        if attempts < 1:
            raise ValueError("VCSQL_MAX_ATTEMPTS must be >= 1")
        return cls(
            role=env.get("VCSQL_ROLE", "analyst").strip() or "analyst",
            max_attempts=attempts,
            max_rows=_int(env, "VCSQL_MAX_ROWS", 1000),
            db_path=env.get("VCSQL_DB_PATH", ":memory:").strip() or ":memory:",
            audit_log=Path(audit) if audit else None,
            openai_api_key=env.get("OPENAI_API_KEY", "").strip(),
            openai_base_url=(env.get("OPENAI_BASE_URL", "").strip()
                             or "https://api.openai.com/v1"),
            openai_model=env.get("OPENAI_MODEL", "").strip() or "gpt-4o-mini",
        )

    @property
    def uses_live_model(self) -> bool:
        return bool(self.openai_api_key)
