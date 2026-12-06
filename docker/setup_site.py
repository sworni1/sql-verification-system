"""Initialize a fresh website and retain existing accounts and settings on reruns."""

import os
from pathlib import Path

import psycopg
from sqlalchemy import select
from sqlalchemy.orm import Session

from vcsql.schema import build_demo_db
from vcsql.server import ConnectionInput, ModelInput, UserInput, create_user
from vcsql.store import Setting, SettingRevision, Store, User, audit


def main() -> None:
    root = Path("/state")
    demo = root / "warehouse.db"
    if not demo.exists():
        build_demo_db(str(demo)).close()
    store = Store(os.environ["VCSQL_SERVICE_URL"])
    store.initialize()
    try:
        with store.sessions() as session:
            user = session.scalar(select(User).where(User.email == os.environ["VCSQL_ADMIN_EMAIL"]))
        actor = user.id if user else create_user(store, UserInput(
            email=os.environ["VCSQL_ADMIN_EMAIL"], password=os.environ["VCSQL_ADMIN_PASSWORD"],
            role="admin"))["id"]
        with psycopg.connect(os.environ["NORTHWIND_DSN"]) as db:
            tables = [r[0] for r in db.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema='public'")]
        with store.transaction() as session:
            model = session.scalar(select(Setting).where(
                Setting.kind == "model-profiles", Setting.name == "DeepSeek"))
            if model is None:
                model = Setting(kind="model-profiles", name="DeepSeek", config=ModelInput(
                    name="DeepSeek", base_url=os.environ["DEEPSEEK_BASE_URL"],
                    model=os.environ["DEEPSEEK_MODEL"], secret_ref="env:DEEPSEEK_API_KEY").model_dump())
                session.add(model)
                session.flush()
                record(session, model, actor)
            configs = [ConnectionInput(
                name="Northwind PostgreSQL", dialect="postgres", target="env:NORTHWIND_DSN",
                grants={actor: dict.fromkeys(tables, "*")}, model_id=model.id,
                sensitive_columns=["contactname", "address", "phone", "fax", "homephone",
                                   "birthdate", "photo", "notes", "photopath", "shipaddress"]),
                ConnectionInput(name="Demo sales", dialect="sqlite", target=str(demo),
                                grants={actor: dict.fromkeys(["sales", "products", "regions"], "*")},
                                model_id=model.id)]
            for config in configs:
                setting = session.scalar(select(Setting).where(
                    Setting.kind == "connections", Setting.name == config.name))
                if setting is None:
                    setting = Setting(kind="connections", name=config.name, config=config.model_dump())
                    session.add(setting)
                    session.flush()
                    record(session, setting, actor)
                elif config.name == "Demo sales" and setting.config.get("target") == "/data/warehouse.db":
                    setting.config = {**setting.config, "target": str(demo)}
                    setting.version += 1
                    record(session, setting, actor)
    finally:
        store.engine.dispose()
    # Bind mounts on Linux must be writable by the non-root application process.
    for path in [root, *root.iterdir()]:
        if path.is_file() or path == root:
            os.chown(path, 10001, 10001)
    print("Website initialized; existing accounts and settings preserved.", flush=True)


def record(session: Session, setting: Setting, actor: str) -> None:
    session.add(SettingRevision(setting_id=setting.id, version=setting.version,
                                config=setting.config, actor_id=actor))
    audit(session, actor, actor, setting.id, "setting_initialized")


if __name__ == "__main__":
    main()
