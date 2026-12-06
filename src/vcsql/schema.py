"""Demo SQLite database: a small sales warehouse plus an access-controlled audit log."""

import sqlite3
from pathlib import Path
from typing import Any

DDL = """
DROP TABLE IF EXISTS audit_log;
DROP TABLE IF EXISTS users;
DROP TABLE IF EXISTS sales;
DROP TABLE IF EXISTS products;
DROP TABLE IF EXISTS regions;
CREATE TABLE regions (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL
);
CREATE TABLE products (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT NOT NULL
);
CREATE TABLE sales (
    id INTEGER PRIMARY KEY,
    region_id INTEGER NOT NULL REFERENCES regions(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    month TEXT NOT NULL,
    revenue REAL NOT NULL,
    cost REAL NOT NULL,
    units INTEGER NOT NULL,
    note TEXT
);
CREATE TABLE users (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role_id INTEGER NOT NULL
);
CREATE TABLE audit_log (
    id INTEGER PRIMARY KEY,
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    ts TEXT NOT NULL
);
"""

DATA: dict[str, list[tuple[Any, ...]]] = {
    "regions": [(1, "Москва"), (2, "Казань"), (3, "Самара")],
    "products": [
        (1, "Ноутбук", "Электроника"),
        (2, "Смартфон", "Электроника"),
        (3, "Кресло", "Мебель"),
        (4, "Лампа", "Мебель"),
    ],
    "sales": [
        (1, 1, 1, "2024-04-12", 1_200_000, 900_000, 40, None),
        (2, 1, 2, "2024-05-20", 800_000, 640_000, 120, None),
        (3, 2, 1, "2024-04-25", 400_000, 380_000, 12, None),
        (4, 2, 2, "2024-06-18", 250_000, 260_000, 38, "sale"),
        (5, 3, 1, "2024-05-05", 150_000, 120_000, 5, None),
        (6, 1, 3, "2024-02-10", 300_000, 210_000, 60, None),
        (7, 2, 4, "2024-03-05", 90_000, 60_000, 150, None),
        (8, 3, 3, "2024-07-11", 120_000, 85_000, 24, None),
        (9, 1, 4, "2024-10-02", 60_000, 42_000, 90, None),
    ],
    "users": [
        (1, "analyst@example.ru", "sha256:aa11", 2),
        (2, "manager@example.ru", "sha256:bb22", 2),
        (3, "admin@example.ru", "sha256:cc33", 1),
    ],
    "audit_log": [
        (1, "login", "analyst@example.ru", "2024-06-01 09:00"),
        (2, "export", "manager@example.ru", "2024-06-02 11:30"),
        (3, "logout", "analyst@example.ru", "2024-06-01 18:10"),
    ],
}

# role -> table -> allowed columns ("*" means every column)
GRANTS = {
    "analyst": {
        "sales": "*",
        "regions": "*",
        "products": "*",
        "users": "*",
        "audit_log": [],
    },
    "auditor": {
        "sales": ["region_id", "product_id", "month", "revenue", "cost"],
        "regions": "*",
        "products": "*",
        "users": ["id", "role_id"],
        "audit_log": "*",
    },
}

# columns the pipeline is allowed to strip even when the role has access
PII_COLUMNS = {"password_hash"}


def build_demo_db(path: str = ":memory:") -> sqlite3.Connection:
    """Create the demo database (in memory by default) and fill it with fixed data.

    Existing files are never initialized or overwritten.
    """
    if path != ":memory:":
        # Exclusive creation also closes the check/create race.
        with Path(path).open("xb"):
            pass
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript(DDL)
    for table, rows in DATA.items():
        placeholders = ", ".join("?" * len(rows[0]))
        con.executemany(f"INSERT INTO {table} VALUES ({placeholders})", rows)
    con.commit()
    return con


def catalog(con: sqlite3.Connection) -> dict[str, list[str]]:
    """Table name -> column names, read from PRAGMA (not hard-coded)."""
    tables = [r["name"] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    return {t: [c["name"] for c in con.execute(
        "SELECT name FROM pragma_table_info(?)", (t,))] for t in tables}
