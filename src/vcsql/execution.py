"""Bounded read-only SQLite execution. Each adapter belongs to one job."""

import json
import sqlite3
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Any, Protocol

import psycopg


class ResultCursor(Protocol):
    @property
    def description(self) -> Any: ...

    def __iter__(self) -> Iterator[Any]: ...


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[tuple]
    truncated: bool = False


def collect(cursor: ResultCursor, max_rows: int, max_bytes: int) -> QueryResult:
    columns = [d[0] for d in cursor.description or []]
    # Reserve envelope overhead as well as row separators.
    size = 128 + len(json.dumps(columns, ensure_ascii=False).encode())
    rows: list[tuple] = []
    for row in cursor:
        value = tuple(row)
        size += len(json.dumps(value, ensure_ascii=False, default=str).encode()) + 2
        if len(rows) == max_rows or size > max_bytes:
            return QueryResult(columns, rows, True)
        rows.append(value)
    return QueryResult(columns, rows)


class SQLiteExecutor:
    dialect = "sqlite"

    def __init__(self, con: sqlite3.Connection, timeout: float = 10):
        self.con = con
        self.timeout = timeout
        self.cancelled = Event()
        self.deadline = 0.0
        con.execute("PRAGMA query_only = ON")

    @classmethod
    def open(cls, path: str, timeout: float = 10) -> "SQLiteExecutor":
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=min(timeout, 1))
        con.row_factory = sqlite3.Row
        return cls(con, timeout)

    def cancel(self) -> None:
        self.cancelled.set()
        self.con.interrupt()

    def _progress(self) -> int:
        return int(self.cancelled.is_set() or time.monotonic() >= self.deadline)

    @staticmethod
    def _authorize(action: int, arg1: str | None, arg2: str | None,
                   database: str | None, source: str | None) -> int:
        # Schema introspection happens before this guard is installed.
        return (sqlite3.SQLITE_OK if action in {
            sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
            sqlite3.SQLITE_RECURSIVE,
        } else sqlite3.SQLITE_DENY)

    def query(self, sql: str, max_rows: int = 1000,
              max_bytes: int = 2 * 1024 * 1024) -> QueryResult:
        if self.cancelled.is_set():
            raise sqlite3.OperationalError("cancelled")
        self.deadline = time.monotonic() + self.timeout
        self.con.set_authorizer(self._authorize)
        self.con.set_progress_handler(self._progress, 1000)
        cursor = self.con.cursor()
        try:
            cursor.execute(sql)
            return collect(cursor, max_rows, max_bytes)
        finally:
            cursor.close()
            self.con.set_progress_handler(None, 0)
            self.con.set_authorizer(None)

    def explain(self, sql: str) -> None:
        self.query("EXPLAIN QUERY PLAN " + sql)


class PostgreSQLExecutor:
    """Use a dedicated connection and a server cursor to bound client memory.

    Administrators must approve views/functions and provision a restricted DB role.
    The adapter never creates or migrates target objects.
    """

    dialect = "postgres"

    def __init__(self, dsn: str, timeout: float = 10):
        self.con = psycopg.connect(dsn, connect_timeout=5)
        self.con.read_only = True
        self.timeout_ms = max(1, int(timeout * 1000))
        self.cancelled = Event()
        try:
            with self.con.transaction():
                self._configure()
                unsafe = self.con.execute("""
                    SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls
                        OR has_schema_privilege(current_user, 'public', 'CREATE')
                        OR has_database_privilege(current_user, current_database(), 'CREATE')
                    FROM pg_roles WHERE rolname = current_user
                """).fetchone()
                if unsafe is None or unsafe[0]:
                    raise ValueError("unsafe_database_role")
        except BaseException:
            self.con.close()
            raise

    def _configure(self) -> None:
        self.con.execute("SET LOCAL search_path = pg_catalog, public")
        self.con.execute("SELECT set_config('statement_timeout', %s, true)",
                         (str(self.timeout_ms),))
        self.con.execute("SELECT set_config('lock_timeout', '1000', true)")

    def catalog(self) -> dict[str, list[str]]:
        with self.con.transaction():
            self._configure()
            rows = self.con.execute("""
                SELECT table_name, column_name FROM information_schema.columns
                WHERE table_schema = 'public' ORDER BY table_name, ordinal_position
            """).fetchall()
        result: dict[str, list[str]] = {}
        for table, column in rows:
            result.setdefault(table, []).append(column)
        return result

    def cancel(self) -> None:
        self.cancelled.set()
        self.con.cancel()

    def query(self, sql: str, max_rows: int = 1000,
              max_bytes: int = 2 * 1024 * 1024) -> QueryResult:
        if self.cancelled.is_set():
            raise psycopg.OperationalError("cancelled")
        with self.con.transaction():
            self._configure()
            with self.con.cursor(name="vcsql_result") as cursor:
                cursor.itersize = 1
                cursor.execute(sql)
                return collect(cursor, max_rows, max_bytes)

    def explain(self, sql: str) -> None:
        if self.cancelled.is_set():
            raise psycopg.OperationalError("cancelled")
        with self.con.transaction():
            self._configure()
            self.con.execute("EXPLAIN (FORMAT JSON) " + sql).fetchall()
