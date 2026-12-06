"""Verify a bootstrapped website without third-party host dependencies."""

import argparse
import json
import sqlite3
import time
import urllib.parse
import urllib.request
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8001)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    values = dict(line.split("=", 1) for line in (root / ".env").read_text(
        encoding="utf-8-sig").splitlines() if line and not line.startswith("#") and "=" in line)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    token = ""

    def request(path: str, body: dict | None = None, form: bool = False) -> dict:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        data = None
        if body is not None:
            data = urllib.parse.urlencode(body).encode() if form else json.dumps(body).encode()
            headers["Content-Type"] = ("application/x-www-form-urlencoded" if form
                                       else "application/json")
        req = urllib.request.Request(f"http://127.0.0.1:{args.port}/v1/{path}",
                                     data=data, headers=headers)
        with opener.open(req, timeout=30) as response:
            return json.load(response) if response.status != 204 else {}

    token = request("auth/login", {"username": values["VCSQL_ADMIN_EMAIL"],
                                   "password": values["VCSQL_ADMIN_PASSWORD"]}, True)["access_token"]
    connections = request("connections")
    connection = next(c for c in connections if c["name"] == "Northwind PostgreSQL")
    assert request(f"connections/{connection['id']}/schema")["status"] == "ok"
    job = request("queries", {"connection_id": connection["id"],
                              "sql": "SELECT COUNT(*) AS order_count FROM orders"})["id"]
    for _ in range(150):
        outcome = request(f"queries/{job}")
        if outcome["status"] not in {"queued", "running"}:
            break
        time.sleep(0.1)
    assert outcome["status"] == "accepted", outcome
    result = request(f"queries/{job}/result")
    db = sqlite3.connect((root / "northwind.db").as_uri() + "?mode=ro", uri=True)
    try:
        expected = db.execute("SELECT COUNT(*) FROM Orders").fetchone()[0]
    finally:
        db.close()
    assert result["rows"] == [[expected]], result
    request("auth/logout", {})
    print(f"Fresh website login, PostgreSQL schema and SQL: OK ({expected} orders)")


if __name__ == "__main__":
    main()
