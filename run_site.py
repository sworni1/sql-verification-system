"""Start the configured local website and load secrets from .env."""

import os
from pathlib import Path

import uvicorn

from vcsql.server import ModelInput, create_app
from vcsql.store import Setting, SettingRevision, Store, audit

ROOT = Path(__file__).resolve().parent


def load_environment() -> None:
    for line in (ROOT / ".env").read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or not key.strip().isidentifier():
            raise ValueError("Invalid .env entry")
        os.environ[key.strip()] = value.strip()


def configure_model() -> None:
    config = ModelInput(
        name="DeepSeek", base_url=os.environ["DEEPSEEK_BASE_URL"],
        model=os.environ["DEEPSEEK_MODEL"], secret_ref="env:DEEPSEEK_API_KEY",
    ).model_dump()
    store = Store(os.environ["VCSQL_SERVICE_URL"])
    try:
        with store.transaction() as session:
            setting = session.get(Setting, os.environ["VCSQL_MODEL_PROFILE_ID"])
            if setting is None or setting.kind != "model-profiles":
                raise RuntimeError("Configured model profile not found")
            if setting.config != config:
                setting.config = config
                setting.version += 1
                actor = os.environ["VCSQL_ADMIN_ID"]
                session.add(SettingRevision(setting_id=setting.id, version=setting.version,
                                            config=config, actor_id=actor))
                audit(session, actor, actor, setting.id, "setting_updated")
    finally:
        store.engine.dispose()


def main() -> None:
    load_environment()
    configure_model()
    if not os.environ.get("DEEPSEEK_API_KEY"):
        print("Add DEEPSEEK_API_KEY to prototype/.env and restart to enable questions.", flush=True)
    uvicorn.run(create_app(), host="127.0.0.1", port=8000, access_log=False)


if __name__ == "__main__":
    main()
