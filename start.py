"""Bootstrap the Docker website using only Python's standard library."""

import argparse
import hashlib
import os
import secrets
import sqlite3
import subprocess
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SOURCE = "https://raw.githubusercontent.com/jpwhite3/northwind-SQLite3/main/dist/northwind.db"


def prepare_environment(root: Path, project_name: str | None = None) -> dict[str, str]:
    path = root / ".env"
    original = path.read_text(encoding="utf-8-sig") if path.exists() else ""
    values = dict(line.split("=", 1) for line in original.splitlines()
                  if line and not line.startswith("#") and "=" in line)
    if project_name and values.get("COMPOSE_PROJECT_NAME") not in {None, "", project_name}:
        raise ValueError("This directory already belongs to another Docker project; use a separate clone")
    suffix = hashlib.sha256(os.path.normcase(str(root.resolve())).encode()).hexdigest()[:10]
    # Keep installations created before per-directory project names were introduced.
    legacy = (root / ".docker-state" / "service.db").exists()
    defaults = {"DEEPSEEK_API_KEY": "", "DEEPSEEK_BASE_URL": "https://api.deepseek.com",
                "DEEPSEEK_MODEL": "deepseek-flash", "VCSQL_ADMIN_EMAIL": "admin@vcsql.local",
                "COMPOSE_PROJECT_NAME": project_name or (
                    "vcsql-northwind" if legacy else f"vcsql-northwind-{suffix}")}
    for key in ("NORTHWIND_DB_PASSWORD", "NORTHWIND_READER_PASSWORD", "VCSQL_ADMIN_PASSWORD"):
        defaults[key] = secrets.token_urlsafe(24)
    added = {}
    for key, value in defaults.items():
        if not values.get(key) and (value or key not in values):
            values[key] = value
            added[key] = value
    if added:
        lines = [line for line in original.splitlines()
                 if line.partition("=")[0] not in added]
        lines.extend(f"{key}={value}" for key, value in added.items())
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        path.chmod(0o600)
    return values


def prepare_database(root: Path) -> None:
    target = root / "northwind.db"
    if not target.exists():
        temporary = root / "northwind.db.part"
        print("Downloading Northwind from the upstream project...", flush=True)
        with urllib.request.urlopen(SOURCE, timeout=120) as response, temporary.open("wb") as output:
            while chunk := response.read(1024 * 1024):
                output.write(chunk)
        db = sqlite3.connect(temporary.as_uri() + "?mode=ro", uri=True)
        try:
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RuntimeError("Downloaded SQLite integrity check failed")
        finally:
            db.close()
        temporary.replace(target)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-name")
    parser.add_argument("--web-port", type=int, default=8001)
    parser.add_argument("--db-port", type=int, default=5433)
    args = parser.parse_args()
    subprocess.run(["docker", "info"], check=True, stdout=subprocess.DEVNULL)
    values = prepare_environment(ROOT, args.project_name)
    prepare_database(ROOT)
    (ROOT / ".docker-state").mkdir(exist_ok=True)
    environment = {**os.environ, **values, "VCSQL_WEB_PORT": str(args.web_port),
                   "NORTHWIND_PORT": str(args.db_port)}
    compose = ["docker", "compose", "-p", values["COMPOSE_PROJECT_NAME"],
               "-f", "compose.northwind.yaml"]

    def run(*arguments: str) -> None:
        subprocess.run([*compose, *arguments], cwd=ROOT, env=environment, check=True)

    run("build", "app", "northwind-import", "site-init")
    run("up", "-d", "--wait", "northwind-db")
    run("run", "--rm", "northwind-import")
    run("run", "--rm", "site-init")
    run("up", "-d", "--wait", "app")
    print(f"Website: http://127.0.0.1:{args.web_port}")
    print(f"Login: {values['VCSQL_ADMIN_EMAIL']}; password: VCSQL_ADMIN_PASSWORD in .env")
    print("Add DEEPSEEK_API_KEY to .env for live questions; SQL works without it.")


if __name__ == "__main__":
    main()
