"""Copy Northwind into a fresh PostgreSQL database without changing the source."""

import os
import sqlite3
from datetime import date, datetime
from pathlib import Path

import psycopg
from psycopg import sql

TYPES = {"INTEGER": "bigint", "TEXT": "text", "BLOB": "bytea", "DATE": "date",
         "DATETIME": "timestamp", "NUMERIC": "numeric", "REAL": "double precision"}


def identifier(name: str) -> str:
    return name.lower().replace(" ", "_")


def convert(value: object, kind: str) -> object:
    if value is None:
        return None
    if kind in {"DATE", "DATETIME"}:
        if not value:
            return None
        text = str(value)
        return date.fromisoformat(text[:10]) if kind == "DATE" else datetime.fromisoformat(text)
    if kind == "BLOB" and isinstance(value, str):
        return value.encode()
    return value


def main() -> None:
    source = sqlite3.connect(Path("/data/northwind.db").as_uri() + "?mode=ro", uri=True)
    try:
        tables = [r[0] for r in source.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        with psycopg.connect(os.environ["NORTHWIND_ADMIN_DSN"]) as target:
            if target.execute("SELECT 1 FROM information_schema.tables WHERE table_schema='public'").fetchone():
                expected = {identifier(t) for t in tables}
                actual = {r[0] for r in target.execute(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema='public'")}
                if actual != expected:
                    raise RuntimeError("Target schema differs; refusing to overwrite tables")
                for table in tables:
                    source_count = source.execute(
                        'SELECT COUNT(*) FROM "' + table.replace('"', '""') + '"').fetchone()[0]
                    count = target.execute(sql.SQL("SELECT COUNT(*) FROM {}").format(
                        sql.Identifier(identifier(table)))).fetchone()[0]
                    if count != source_count:
                        raise RuntimeError(f"Row count differs for {table}; refusing to overwrite data")
                print("Existing Northwind matches source table counts; import skipped.", flush=True)
                return
            for table in tables:
                columns = source.execute("SELECT name,type,pk FROM pragma_table_info(?)", (table,)).fetchall()
                definitions = [sql.SQL("{} {}").format(sql.Identifier(identifier(name)),
                               sql.SQL(TYPES[kind.upper()])) for name, kind, _ in columns]
                primary = sorted((position, name) for name, _, position in columns if position)
                if primary:
                    definitions.append(sql.SQL("PRIMARY KEY ({})").format(sql.SQL(", ").join(
                        sql.Identifier(identifier(name)) for _, name in primary)))
                target.execute(sql.SQL("CREATE TABLE {} ({})").format(
                    sql.Identifier(identifier(table)), sql.SQL(", ").join(definitions)))
                with target.cursor().copy(sql.SQL("COPY {} FROM STDIN").format(
                        sql.Identifier(identifier(table)))) as copy:
                    for row in source.execute('SELECT * FROM "' + table.replace('"', '""') + '"'):
                        copy.write_row(tuple(convert(value, columns[i][1].upper())
                                             for i, value in enumerate(row)))
                count = target.execute(sql.SQL("SELECT COUNT(*) FROM {}").format(
                    sql.Identifier(identifier(table)))).fetchone()[0]
                print(f"{identifier(table)}: {count}", flush=True)
            for table in tables:
                for _, _, parent, column, referenced, *_ in source.execute(
                        "SELECT * FROM pragma_foreign_key_list(?)", (table,)):
                    target.execute(sql.SQL("ALTER TABLE {} ADD FOREIGN KEY ({}) REFERENCES {} ({})").format(
                        sql.Identifier(identifier(table)), sql.Identifier(identifier(column)),
                        sql.Identifier(identifier(parent)), sql.Identifier(identifier(referenced))))
            target.execute(sql.SQL("CREATE ROLE northwind_reader LOGIN PASSWORD {}").format(
                sql.Literal(os.environ["NORTHWIND_READER_PASSWORD"])))
            target.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
            target.execute("REVOKE CREATE, TEMPORARY ON DATABASE northwind FROM PUBLIC")
            target.execute("GRANT CONNECT ON DATABASE northwind TO northwind_reader")
            target.execute("GRANT USAGE ON SCHEMA public TO northwind_reader")
            target.execute("GRANT SELECT ON ALL TABLES IN SCHEMA public TO northwind_reader")
            target.execute("ALTER ROLE northwind_reader SET default_transaction_read_only = on")
            target.execute("ANALYZE")
        print("Northwind import committed; read-only role configured.", flush=True)
    finally:
        source.close()


if __name__ == "__main__":
    main()
