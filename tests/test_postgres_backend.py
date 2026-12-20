"""Opt-in PostgreSQL checks restricted to a disposable test schema."""

import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor
from contextlib import nullcontext
from types import SimpleNamespace
from uuid import uuid4

import pytest

from pyarallel import Limiter, PostgresLimiterBackend, RateLimit


def connect():
    import psycopg

    return psycopg.connect(
        os.environ["PYARALLEL_TEST_POSTGRES_DSN"],
        connect_timeout=20,
        options="-c statement_timeout=20000",
    )


@pytest.fixture
def schema():
    if not os.getenv("PYARALLEL_TEST_POSTGRES_DSN", "").strip():
        pytest.skip("Set PYARALLEL_TEST_POSTGRES_DSN to a disposable database")
    name = "pyarallel_" + uuid4().hex
    with connect() as db:
        db.execute(f"CREATE SCHEMA {name}")
        db.execute(f"""CREATE TABLE {name}.pyarallel_quota (
            key text PRIMARY KEY, next_allowed double precision NOT NULL,
            not_before double precision NOT NULL)""")
        db.commit()
        try:
            yield name
        finally:
            db.execute(f"DROP SCHEMA {name} CASCADE")
            assert db.execute("SELECT to_regnamespace(%s)", (name,)).fetchone() == (
                None,
            )


def reserve(schema: str) -> float:
    return PostgresLimiterBackend(connect, schema=schema).acquire(
        "a", RateLimit(1, 600)
    )


def test_processes_share_one_grant_without_reserving_denials(schema):
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(3, timeout=20)
    with ProcessPoolExecutor(3, mp_context=ctx, initializer=barrier.wait) as pool:
        waits = sorted(pool.map(reserve, [schema] * 6))
    assert waits[0] == 0
    assert 450 < waits[1] <= waits[-1] <= 600
    backend = PostgresLimiterBackend(connect, schema=schema)
    assert Limiter(RateLimit(1, 600), backend=backend, key="b").wait(timeout=30)


def test_pause_extends_and_drains_burst(schema):
    backend = PostgresLimiterBackend(connect, schema=schema)
    rate = RateLimit(1, 600, burst=3)
    assert [backend.acquire("x", rate) for _ in range(3)] == [0, 0, 0]
    assert 500 < backend.acquire("x", rate) <= 600
    backend.pause("a", 600)
    backend.pause("a", 1)
    assert (
        500 < PostgresLimiterBackend(connect, schema=schema).acquire("a", rate) <= 600
    )
    # Move the deadline just into the past without sleeping for ten minutes.
    with connect() as db:
        db.execute(f"""UPDATE {schema}.pyarallel_quota
            SET not_before=extract(epoch FROM clock_timestamp())-1 WHERE key='a'""")
    assert backend.acquire("a", rate) == 0
    assert 500 < backend.acquire("a", rate) <= 600


def test_missing_table_fails_closed(schema):
    import psycopg

    with connect() as db:
        db.execute(f"DROP TABLE {schema}.pyarallel_quota")
    with pytest.raises(psycopg.errors.UndefinedTable):
        reserve(schema)


def test_invalid_schema_and_pause_rejected_before_io():
    with pytest.raises(ValueError):
        PostgresLimiterBackend(connect, schema="bad.name")
    with pytest.raises(ValueError):
        PostgresLimiterBackend(connect, schema="ok").pause("a", float("nan"))


def test_existing_transaction_cannot_turn_a_grant_into_a_savepoint():
    busy = SimpleNamespace(info=SimpleNamespace(transaction_status=2))
    backend = PostgresLimiterBackend(lambda: nullcontext(busy), schema="quotas")
    with pytest.raises(RuntimeError, match="idle"):
        backend.acquire("api", RateLimit(1, "second"))
