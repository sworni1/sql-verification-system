"""Integration tests require a real, explicitly provisioned read-only target."""

import os
import threading
import time

import psycopg
import pytest

from vcsql.barriers import Verifier
from vcsql.execution import PostgreSQLExecutor

pytestmark = pytest.mark.skipif(not os.getenv("VCSQL_TEST_POSTGRES"), reason="VCSQL_TEST_POSTGRES is not configured")


def test_real_postgres_read_only_planning_and_once():
    executor = PostgreSQLExecutor(os.environ["VCSQL_TEST_POSTGRES"])
    try:
        verifier = Verifier(executor, grants={"regions": "*"}, metrics=[])
        assert all(v.ok for v in verifier.check("SELECT name FROM public.regions", mode="verify"))
        assert verifier.result is None
        assert all(v.ok for v in verifier.check("SELECT name FROM regions"))
        assert len(verifier.result.rows) == 3
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction), executor.con.transaction():
            executor.con.execute("INSERT INTO regions VALUES (4, 'write')")
        with pytest.raises(psycopg.errors.InsufficientPrivilege), executor.con.transaction():
            executor.con.execute("SET TRANSACTION READ WRITE")
            executor.con.execute("INSERT INTO regions VALUES (4, 'write')")
    finally:
        executor.con.close()


def test_real_postgres_timeout_and_cancel():
    executor = PostgreSQLExecutor(os.environ["VCSQL_TEST_POSTGRES"], timeout=0.1)
    try:
        with pytest.raises(psycopg.errors.QueryCanceled):
            executor.query("SELECT pg_sleep(10)")
        executor.timeout_ms = 10000
        errors = []

        def run():
            try:
                executor.query("SELECT pg_sleep(10)")
            except psycopg.errors.QueryCanceled:
                errors.append("cancelled")

        thread = threading.Thread(target=run)
        thread.start()
        time.sleep(0.1)
        executor.cancel()
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert errors == ["cancelled"]
        with pytest.raises(psycopg.OperationalError, match="cancelled"):
            executor.query("SELECT 1")
    finally:
        executor.con.close()
