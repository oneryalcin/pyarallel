"""Opt-in PostgreSQL checks restricted to a disposable test schema."""

import multiprocessing
import os
import time
from concurrent.futures import ProcessPoolExecutor
from contextlib import nullcontext
from types import SimpleNamespace
from uuid import uuid4

import pytest

from pyarallel import (
    Limiter,
    PostgresBusy,
    PostgresLimiterBackend,
    RateLimit,
    StaleFence,
)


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
            not_before double precision NOT NULL,
            fence bigint NOT NULL DEFAULT 0,
            pending_cooldown double precision)""")
        db.execute(f"CREATE TABLE {name}.results (value text)")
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


def _own_until_killed(schema, child, cooldown):
    backend = PostgresLimiterBackend(connect, schema=schema)
    with backend.hold("api", cooldown=cooldown) as token:
        child.send(token)
        child.recv()


def _pause_and_exit(schema):
    PostgresLimiterBackend(connect, schema=schema).pause("api", 600)


def test_owner_death_releases_lock_and_fences_stale_writes(schema):
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    backend = PostgresLimiterBackend(connect, schema=schema)
    rate = RateLimit(1, 600)
    worker = ctx.Process(target=_own_until_killed, args=(schema, child, 0))
    worker.start()
    child.close()
    try:
        assert parent.poll(20)
        first = parent.recv()
        with pytest.raises(PostgresBusy) as busy, backend.hold("api", rate):
            pytest.fail("same-key holder slipped through")
        assert busy.value.retry_after is None
        with backend.hold("independent", rate) as other:
            assert other > 0
        with backend.fenced("api", first) as db:
            db.execute(f"INSERT INTO {schema}.results VALUES ('first')")
    finally:
        if worker.is_alive():
            worker.kill()
        worker.join(timeout=20)
        parent.close()
    assert not worker.is_alive()
    # An advisory lock can take a moment to disappear after the process exits.
    deadline = time.monotonic() + 10
    while True:
        try:
            with backend.hold("api", rate) as second:
                assert second > first
                with pytest.raises(StaleFence), backend.fenced("api", first) as db:
                    db.execute(f"INSERT INTO {schema}.results VALUES ('stale')")
                with backend.fenced("api", second) as db:
                    db.execute(f"INSERT INTO {schema}.results VALUES ('second')")
            break
        except PostgresBusy as exc:
            if exc.retry_after is not None or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)
    with pytest.raises(StaleFence), backend.fenced("api", second):
        pytest.fail("cleanly released token accepted")
    with connect() as db:
        assert db.execute(
            f"SELECT value FROM {schema}.results ORDER BY 1"
        ).fetchall() == [("first",), ("second",)]


def test_external_pause_is_durable_and_denials_consume_nothing(schema, monkeypatch):
    ctx = multiprocessing.get_context("spawn")
    worker = ctx.Process(target=_pause_and_exit, args=(schema,))
    worker.start()
    worker.join(timeout=20)
    assert worker.exitcode == 0
    backend = PostgresLimiterBackend(connect, schema=schema)
    rate = RateLimit(1, 600)
    monkeypatch.setattr(time, "time", lambda: 9_999_999_999.0)
    for _ in range(2):
        with pytest.raises(PostgresBusy) as busy, backend.hold("api", rate):
            pytest.fail("pause was ignored")
        assert 450 < busy.value.retry_after <= 600
    assert 450 < backend.acquire("api", rate) <= 600
    with connect() as db:
        assert db.execute(f"""SELECT fence, next_allowed, pending_cooldown
            FROM {schema}.pyarallel_quota WHERE key='api'""").fetchone() == (0, 0, None)
        (now,) = db.execute(
            "SELECT extract(epoch FROM clock_timestamp())::float8"
        ).fetchone()
    backend.pause_until("api", now + 900)
    backend.pause_until("api", now + 1)
    assert 800 < backend.acquire("api", rate) <= 900


@pytest.mark.parametrize("failure", [False, True])
def test_end_to_start_delay_runs_on_success_and_exception(schema, failure):
    backend = PostgresLimiterBackend(connect, schema=schema)
    rate = RateLimit(1, 0.5)
    expected = pytest.raises(LookupError) if failure else nullcontext()
    with expected, backend.hold("slow", rate, cooldown=60):
        with connect() as db:
            # Simulate slow work by aging the admission deadline.
            db.execute(f"""UPDATE {schema}.pyarallel_quota SET next_allowed=0
                WHERE key='slow'""")
            (ended,) = db.execute(
                "SELECT extract(epoch FROM clock_timestamp())::float8"
            ).fetchone()
        if failure:
            raise LookupError
    with pytest.raises(PostgresBusy) as busy, backend.hold("slow", rate):
        pytest.fail("a second holder ignored the completion delay")
    assert 0 < busy.value.retry_after <= 60
    assert 0 < backend.acquire("slow", rate) <= 60
    with connect() as db:
        (deadline,) = db.execute(f"""SELECT not_before FROM {schema}.pyarallel_quota
            WHERE key='slow'""").fetchone()
    assert deadline >= ended + 60


def test_completion_never_shortens_an_admission_or_retry_after(schema):
    backend = PostgresLimiterBackend(connect, schema=schema)
    rate = RateLimit(1, 600)
    with backend.hold("api", rate, cooldown=5):
        pass
    assert 500 < backend.acquire("api", rate) <= 600
    with backend.hold("other", rate, cooldown=5):
        backend.pause("other", 900)
    assert 800 < backend.acquire("other", rate) <= 900


def test_stalled_owner_cannot_write_or_release_after_session_loss(schema):
    import psycopg

    dedicated = connect()
    owner = PostgresLimiterBackend(lambda: nullcontext(dedicated), schema=schema)
    successor = PostgresLimiterBackend(connect, schema=schema)
    with pytest.raises(psycopg.Error), owner.hold("api") as token:
        dedicated.close()
        with pytest.raises(StaleFence), successor.fenced("api", token):
            pytest.fail("lost session retained write access")
        with successor.hold("api") as new_token:
            assert new_token > token
            with pytest.raises(StaleFence), successor.fenced("api", token) as db:
                db.execute(f"INSERT INTO {schema}.results VALUES ('old')")
    with connect() as db:
        assert db.execute(f"SELECT value FROM {schema}.results").fetchall() == []


def test_disconnected_holder_leaves_conservative_completion_delay(schema):
    import psycopg

    dedicated = connect()
    owner = PostgresLimiterBackend(lambda: nullcontext(dedicated), schema=schema)
    with pytest.raises(psycopg.Error), owner.hold("api", cooldown=90):
        dedicated.close()
    backend = PostgresLimiterBackend(connect, schema=schema)
    with pytest.raises(PostgresBusy) as busy, backend.hold("api"):
        pytest.fail("a dead owner lost its cooldown")
    assert 80 < busy.value.retry_after <= 90
    with connect() as db:
        first = db.execute(f"""SELECT not_before, pending_cooldown
            FROM {schema}.pyarallel_quota WHERE key='api'""").fetchone()
    assert first[1] is None
    with pytest.raises(PostgresBusy), backend.hold("api"):
        pytest.fail("a subsequent caller ignored the cooldown")
    with connect() as db:
        assert (
            db.execute(f"""SELECT not_before, pending_cooldown
            FROM {schema}.pyarallel_quota WHERE key='api'""").fetchone()
            == first
        )


def test_invalid_cooldown_deadline_and_token_fail_before_io():
    def no_io():
        pytest.fail("unexpected database call")

    backend = PostgresLimiterBackend(no_io, schema="quota")
    for seconds in (float("nan"), float("inf"), -1, True):
        with pytest.raises(ValueError), backend.hold("api", cooldown=seconds):
            pass
    with pytest.raises(ValueError):
        backend.pause_until("api", float("inf"))
    for token in (0, -1, True, 1.5):
        with pytest.raises(ValueError), backend.fenced("api", token):
            pass


def test_queued_grant_observes_later_pause_before_dispatch(schema):
    backend = PostgresLimiterBackend(connect, schema=schema)
    with backend.hold("api", RateLimit(1, 600)) as token:
        assert backend.remaining_pause("api", token) == 0
        PostgresLimiterBackend(connect, schema=schema).pause("api", 120)
        assert 60 < backend.remaining_pause("api", token) <= 120
    with pytest.raises(StaleFence):
        backend.remaining_pause("api", token)


def test_protected_transaction_rolls_back_and_key_is_reusable(schema):
    backend = PostgresLimiterBackend(connect, schema=schema)
    with (
        backend.hold("api") as first,
        pytest.raises(RuntimeError, match="rollback"),
        backend.fenced("api", first) as db,
    ):
        db.execute(f"INSERT INTO {schema}.results VALUES ('uncommitted')")
        raise RuntimeError("rollback")
    with backend.hold("api") as second:
        assert second > first
        with backend.fenced("api", second) as db:
            assert db.execute(f"SELECT * FROM {schema}.results").fetchall() == []


def test_session_reuse_must_not_reenter_the_same_lock(schema):
    with connect() as db:
        shared = PostgresLimiterBackend(lambda: nullcontext(db), schema=schema)
        backend = PostgresLimiterBackend(connect, schema=schema)
        with shared.hold("api") as first:
            with pytest.raises(PostgresBusy), shared.hold("api"):
                pytest.fail("PostgreSQL advisory locks are reentrant on one session")
            assert backend.remaining_pause("api", first) == 0
        with shared.hold("api") as second:
            assert second > first


class _ConnectionHook:
    """Interleave a deterministic action at one SQL boundary of a checkout."""

    def __init__(self, db, before):
        self.db = db
        self.before = before

    def __getattr__(self, name):
        return getattr(self.db, name)

    def execute(self, sql, *params):
        self.before(sql)
        return self.db.execute(sql, *params)


def test_recovery_clock_starts_after_owner_loss(schema):
    import psycopg

    previous = connect()
    owner = PostgresLimiterBackend(lambda: nullcontext(previous), schema=schema)
    with connect() as contender:
        detected = []

        def before(sql):
            if "FROM pg_catalog.pg_locks" in sql and not detected:
                previous.close()
                (now,) = contender.execute(
                    "SELECT extract(epoch FROM clock_timestamp())::float8"
                ).fetchone()
                detected.append(now)

        hook = _ConnectionHook(contender, before)
        backend = PostgresLimiterBackend(lambda: nullcontext(hook), schema=schema)
        with (
            pytest.raises(psycopg.Error),
            owner.hold("api", cooldown=90),
            pytest.raises(PostgresBusy),
            backend.hold("api"),
        ):
            pytest.fail("a failed holder must leave a cooldown")
        (deadline,) = (
            contender.execute(f"""SELECT not_before FROM {schema}.pyarallel_quota
            WHERE key='api'""").fetchone()
        )
        assert deadline >= detected[0] + 90


def test_rolled_back_takeover_does_not_revive_abandoned_token(schema):
    import psycopg

    previous = connect()
    owner = PostgresLimiterBackend(lambda: nullcontext(previous), schema=schema)
    writer = PostgresLimiterBackend(connect, schema=schema)
    with connect() as contender:
        checked = []

        def before(sql):
            if "RETURNING fence" in sql:
                raise LookupError("abort takeover")
            if "pg_advisory_unlock" in sql:
                # The failed grant has already rolled back the row change,
                # while its session still owns a lock.
                with pytest.raises(StaleFence), writer.fenced("api", token) as db:
                    db.execute(f"INSERT INTO {schema}.results VALUES ('stale')")
                checked.append(True)

        hook = _ConnectionHook(contender, before)
        backend = PostgresLimiterBackend(lambda: nullcontext(hook), schema=schema)
        with pytest.raises(psycopg.Error), owner.hold("api") as token:
            previous.close()
            with (
                pytest.raises(LookupError, match="abort takeover"),
                backend.hold("api"),
            ):
                pytest.fail("unexpected grant")
        assert checked == [True]
