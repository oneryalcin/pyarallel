"""Rate limiter runtime: turns a ``RateLimit`` spec into enforced pacing.

``RateLimit`` is the spec; ``Limiter`` is the runtime state that enforces it.
Passing a ``RateLimit`` (or a plain number) to an entry point creates a
private ``Limiter`` for that call. Passing a ``Limiter`` instance shares one
budget across calls and functions — the right model when a quota belongs to
an API key rather than to a single operation.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import os
import re
import sqlite3
import stat
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from .clock import _SYSTEM_CLOCK, Clock
from .policies import RateLimit

KeyType = str | int | bytes

_MAX_SYSTEM_SLEEP = 86400.0  # avoid platform time_t OverflowError on huge waits


def _sleep_chunk(delay: float, clock: Clock) -> float:
    return min(delay, _MAX_SYSTEM_SLEEP) if clock is _SYSTEM_CLOCK else delay


@runtime_checkable
class LimiterBackend(Protocol):
    """Storage protocol for cross-process ``Limiter`` state.

    Implementations must fail closed (raise on backend/storage errors) rather
    than falling back to unlimited throughput.
    """

    def acquire(self, key: str, rate: RateLimit) -> float:
        """Claim one slot for *key* under *rate*.

        Return ``0.0`` when granted, or the positive seconds to wait before
        retrying (consuming nothing when denied).
        """
        ...

    def pause(self, key: str, seconds: float) -> None:
        """Hold all slots for *key* for *seconds* (server-mandated backoff)."""
        ...


class PostgresBusy(BlockingIOError):
    """Ownership denied. retry_after is seconds or None for a live holder."""

    def __init__(self, retry_after: float | None) -> None:
        self.retry_after = retry_after
        super().__init__(retry_after)

    def __str__(self) -> str:
        if self.retry_after is None:
            return "another session owns this key"
        return f"retry admission in {self.retry_after:g} seconds"


class StaleFence(RuntimeError):
    """A write no longer belongs to the current owner of this key."""


class PostgresLimiterBackend:
    """Share rate budgets, pauses and optional exclusive ownership across hosts.

    Supply a factory for an idle Psycopg 3 connection context. Provision the
    schema's pyarallel_quota table before use. Each grant commits before it
    reaches the caller. Exclusive holds need a dedicated session until exit.
    """

    def __init__(
        self,
        connect: Callable[[], contextlib.AbstractContextManager[Any]],
        *,
        schema: str,
    ) -> None:
        if not re.fullmatch("[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError("schema must be a lowercase ASCII PostgreSQL identifier")
        self._table = f'"{schema}".pyarallel_quota'
        self._connect = connect

    @contextlib.contextmanager
    def _locked(self, db: Any, key: str) -> Iterator[tuple[float, float]]:
        if db.info.transaction_status != 0:  # Psycopg TransactionStatus.IDLE
            raise RuntimeError("expected an idle PostgreSQL connection")
        with db.transaction():
            db.execute(
                f"INSERT INTO {self._table} (key, next_allowed, not_before) "
                "VALUES (%s, 0, 0) ON CONFLICT (key) DO NOTHING",
                (key,),
            )
            next_allowed, not_before = db.execute(
                f"SELECT next_allowed, not_before FROM {self._table} "
                "WHERE key = %s FOR UPDATE",
                (key,),
            ).fetchone()
            yield next_allowed, not_before

    @staticmethod
    def _now(db: Any) -> float:
        # Read the primary clock only after the relevant locks are held.
        (now,) = db.execute(
            "SELECT extract(epoch FROM clock_timestamp())::float8"
        ).fetchone()
        return float(now)

    def _live(self, db: Any, key: str, token: int) -> bool:
        # A contender's lock must never validate an older token, even if
        # its grant rolls back before its session lock is released. Use a
        # distinct advisory ID per generation, derived from schema and key.
        # The pg_locks view splits a bigint lock into two 32-bit fields.
        return (
            db.execute(
                "SELECT 1 FROM pg_catalog.pg_locks WHERE locktype = 'advisory' "
                "AND granted AND mode = 'ExclusiveLock' AND objsubid = 1 "
                "AND database = (SELECT oid FROM pg_catalog.pg_database "
                "WHERE datname = current_database()) "
                "AND ((classid::bigint << 32) | objid::bigint) "
                "= (hashtextextended(%s, 0) # %s::bigint)",
                (f"{self._table}:{key}", token),
            ).fetchone()
            is not None
        )

    def _admit(
        self,
        db: Any,
        key: str,
        rate: RateLimit | None,
        now: float,
        next_allowed: float,
        not_before: float,
    ) -> float:
        if rate is None:
            return max(0.0, not_before - now)
        interval = 1.0 / rate.per_second
        allowance = (rate.burst - 1) * interval
        if not_before:
            # At the end of a pause release one slot, never a full burst.
            next_allowed = max(next_allowed, not_before + allowance)
        wait = max(not_before, next_allowed - allowance) - now
        if wait > 0:
            return wait
        new_next = max(now, next_allowed) + interval
        if not math.isfinite(new_next) or new_next <= max(now, next_allowed):
            raise ValueError("rate exceeds PostgreSQL clock precision")
        result = db.execute(
            f"UPDATE {self._table} SET next_allowed = %s, not_before = 0 "
            "WHERE key = %s",
            (new_next, key),
        )
        if result.rowcount != 1:
            raise RuntimeError("quota update failed")
        return 0.0

    def acquire(self, key: str, rate: RateLimit) -> float:
        """Grant one slot or return a retry delay without reserving capacity."""
        with self._connect() as db, self._locked(db, key) as state:
            return self._admit(db, key, rate, self._now(db), *state)

    def pause(self, key: str, seconds: float) -> None:
        """Extend the shared pause by a duration measured from database time."""
        if not math.isfinite(seconds):
            raise ValueError("pause seconds must be finite")
        if seconds > 0:
            self._pause(key, seconds, relative=True)

    def pause_until(self, key: str, epoch_seconds: float) -> None:
        """Extend the pause to an absolute Unix timestamp, in seconds."""
        if not math.isfinite(epoch_seconds):
            raise ValueError("pause deadline must be finite")
        self._pause(key, epoch_seconds, relative=False)

    def _pause(self, key: str, value: float, *, relative: bool) -> None:
        with self._connect() as db, self._locked(db, key) as (_, not_before):
            now = self._now(db)
            deadline = now + value if relative else value
            if deadline > max(now, not_before):
                result = db.execute(
                    f"UPDATE {self._table} SET not_before = %s WHERE key = %s",
                    (deadline, key),
                )
                if result.rowcount != 1:
                    raise RuntimeError("quota update failed")

    def _finish(
        self, db: Any, key: str, token: int, now: float, cooldown: float
    ) -> None:
        # Compare the token even on cleanup. A resumed old worker may never
        # shorten or clear the next owner's pending completion delay.
        result = db.execute(
            f"UPDATE {self._table} SET pending_cooldown = NULL, "
            "not_before = greatest(not_before, %s) "
            "WHERE key = %s AND fence = %s AND pending_cooldown IS NOT NULL",
            (now + cooldown if cooldown else 0.0, key, token),
        )
        if result.rowcount != 1:
            raise StaleFence("ownership changed before release")

    @contextlib.contextmanager
    def hold(
        self,
        key: str,
        rate: RateLimit | None = None,
        *,
        cooldown: float = 0.0,
    ) -> Iterator[int]:
        """Claim one exclusive session and yield its durable fencing token.

        Raises PostgresBusy on contention, pacing or pause. Set cooldown to
        enforce end-to-start spacing in addition to any admission rate.
        Use fenced(key, token) for each protected write transaction.
        """
        if isinstance(cooldown, bool) or not math.isfinite(cooldown) or cooldown < 0:
            raise ValueError("cooldown must be nonnegative and finite")
        name = f"{self._table}:{key}"
        with self._connect() as db:
            acquired: bool | None = False
            try:
                # Always lock the row first. A writer holding the row can
                # finish before the session changes hands, never afterward.
                with self._locked(db, key) as (next_allowed, not_before):
                    previous, pending = db.execute(
                        f"SELECT fence, pending_cooldown FROM {self._table} "
                        "WHERE key = %s",
                        (key,),
                    ).fetchone()
                    if pending is not None and self._live(db, key, previous):
                        raise PostgresBusy(None)
                    lock = (name, previous + 1)
                    acquired = None  # unknown if connection fails during query
                    (acquired,) = db.execute(
                        "SELECT pg_try_advisory_lock(hashtextextended(%s, 0) "
                        "# %s::bigint)",
                        lock,
                    ).fetchone()
                    if not acquired:
                        raise PostgresBusy(None)
                    now = self._now(db)
                    if pending is not None:
                        # A previous session died. Its actual completion time
                        # is unknown, so start its cooldown now, exactly once.
                        self._finish(db, key, previous, now, pending)
                        if pending:
                            not_before = max(not_before, now + pending)
                    wait = self._admit(db, key, rate, now, next_allowed, not_before)
                    if not wait:
                        (token,) = db.execute(
                            f"UPDATE {self._table} SET fence = fence + 1, "
                            "pending_cooldown = %s WHERE key = %s RETURNING fence",
                            (cooldown, key),
                        ).fetchone()
                # Commit a recovered cooldown even if this attempt was denied.
                if wait:
                    raise PostgresBusy(wait)
                try:
                    yield token
                finally:
                    with self._locked(db, key):
                        self._finish(db, key, token, self._now(db), cooldown)
            finally:
                if acquired is None:
                    db.close()
                elif acquired:
                    # Never return a session with an uncertain lock to a pool.
                    try:
                        with db.transaction():
                            (released,) = db.execute(
                                "SELECT pg_advisory_unlock(hashtextextended(%s, 0) "
                                "# %s::bigint)",
                                lock,
                            ).fetchone()
                            if not released:
                                raise StaleFence("session no longer owns the key")
                    except BaseException:
                        db.close()
                        raise

    def remaining_pause(self, key: str, token: int) -> float:
        """Recheck a queued grant immediately before dispatch, without charging."""
        with self.fenced(key, token) as db:
            (wait,) = db.execute(
                "SELECT not_before - extract(epoch FROM clock_timestamp())::float8 "
                f"FROM {self._table} WHERE key = %s",
                (key,),
            ).fetchone()
            return max(0.0, float(wait))

    @contextlib.contextmanager
    def fenced(self, key: str, token: int) -> Iterator[Any]:
        """Open a write transaction only for a live, current ownership token.

        The connection is separate from the checked-out holder session.
        Keep all protected writes inside the context and let it commit.
        """
        if isinstance(token, bool) or not isinstance(token, int) or token <= 0:
            raise ValueError("expected a positive fencing token")
        with self._connect() as db:
            if db.info.transaction_status != 0:
                raise RuntimeError("expected an idle PostgreSQL connection")
            with db.transaction():
                row = db.execute(
                    f"SELECT fence, pending_cooldown FROM {self._table} "
                    "WHERE key = %s FOR UPDATE",
                    (key,),
                ).fetchone()
                if row is None or row[0] != token or row[1] is None:
                    raise StaleFence("ownership token is no longer current")
                if not self._live(db, key, token):
                    raise StaleFence("owner session disconnected")
                yield db


class SqliteLimiterBackend:
    """SQLite-backed ``LimiterBackend`` for sharing one quota across processes.

    Uses a single-row GCRA reservation model under ``BEGIN IMMEDIATE`` and
    SQLite's ``unixepoch('subsec')`` clock so multiple processes on one machine
    share one rate budget and ``Retry-After`` pauses without read-modify-write
    races. Creates the database with ``0o600`` permissions (POSIX) and fails
    closed on SQLite errors.

    Example::

        from datetime import timedelta

        backend = SqliteLimiterBackend("quota.db")
        limiter = Limiter(
            RateLimit(600, timedelta(minutes=5)),
            backend=backend,
            key="companies-house",
        )
    """

    __slots__ = ("_path", "_busy_timeout_ms", "_lock", "_conn", "_has_subsec")

    def __init__(self, path: str | Path, *, busy_timeout: float = 10.0) -> None:
        if (
            isinstance(busy_timeout, bool)
            or not math.isfinite(busy_timeout)
            or busy_timeout < 0
        ):
            raise ValueError(
                f"busy_timeout must be >= 0 and finite, got {busy_timeout}"
            )
        if str(path) == ":memory:":
            raise ValueError(
                "SqliteLimiterBackend requires a filesystem path (':memory:' "
                "cannot be shared across processes)"
            )
        self._path = Path(path)
        self._busy_timeout_ms = math.ceil(busy_timeout * 1000)
        self._lock = threading.Lock()
        self._ensure_private_file()
        self._conn = sqlite3.connect(
            self._path,
            timeout=busy_timeout,
            isolation_level=None,
            check_same_thread=False,
        )
        try:
            self._conn.execute(f"PRAGMA busy_timeout={self._busy_timeout_ms}")
            try:
                self._conn.execute("SELECT unixepoch('subsec')").fetchone()
                self._has_subsec = True
            except sqlite3.OperationalError:
                self._has_subsec = False
            # SQLite returns SQLITE_BUSY immediately (ignoring busy_timeout)
            # when two processes simultaneously transition a new DB into WAL
            # mode. Retry bounded by busy_timeout on cold-start contention.
            init_deadline = time.monotonic() + max(busy_timeout, 0.0)
            while True:
                try:
                    self._conn.execute("PRAGMA journal_mode=WAL")
                    self._conn.execute("PRAGMA synchronous=NORMAL")
                    self._conn.execute(
                        "CREATE TABLE IF NOT EXISTS quota ("
                        " key TEXT PRIMARY KEY,"
                        " next_allowed REAL NOT NULL,"
                        " not_before REAL NOT NULL)"
                    )
                    break
                except sqlite3.OperationalError as exc:
                    if (
                        "locked" not in str(exc).lower()
                        and "busy" not in str(exc).lower()
                    ) or time.monotonic() >= init_deadline:
                        raise
                    time.sleep(0.01)
        except Exception:
            self._conn.close()
            raise

    def _now_locked(self) -> float:
        if self._has_subsec:
            row = self._conn.execute("SELECT unixepoch('subsec')").fetchone()
            assert row is not None
            return float(row[0])
        return time.time()

    def _ensure_private_file(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR
        try:
            fd = os.open(self._path, flags, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            return
        os.close(fd)

    def acquire(self, key: str, rate: RateLimit) -> float:
        """Reserve one slot for *key* using GCRA under ``BEGIN IMMEDIATE``."""
        interval = 1.0 / rate.per_second
        burst_allowance = (rate.burst - 1) * interval
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                now = self._now_locked()
                eps = max(_GRANT_EPSILON, math.ulp(now) * 4)
                row = self._conn.execute(
                    "SELECT next_allowed, not_before FROM quota WHERE key = ?",
                    (key,),
                ).fetchone()
                if row is None:
                    next_allowed, not_before = 0.0, 0.0
                else:
                    next_allowed, not_before = float(row[0]), float(row[1])

                # A pause empties the burst at `not_before` so exactly 1 slot
                # is granted at the deadline and traffic resumes at `interval`.
                effective_next = (
                    max(next_allowed, not_before + burst_allowance)
                    if not_before > 0.0
                    else next_allowed
                )

                if not_before > now:
                    extra = max(0.0, (effective_next - burst_allowance) - not_before)
                    self._conn.execute("ROLLBACK")
                    return max((not_before - now) + extra, _MIN_WAIT)

                earliest = effective_next - burst_allowance
                if now < earliest - eps:
                    self._conn.execute("ROLLBACK")
                    return max(earliest - now, _MIN_WAIT)

                new_next = max(effective_next, now) + interval
                self._conn.execute(
                    "INSERT INTO quota (key, next_allowed, not_before)"
                    " VALUES (?, ?, ?)"
                    " ON CONFLICT(key) DO UPDATE SET"
                    " next_allowed = excluded.next_allowed,"
                    " not_before = excluded.not_before",
                    (key, new_next, 0.0),
                )
                self._conn.execute("COMMIT")
                return 0.0
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.execute("ROLLBACK")
                raise

    def pause(self, key: str, seconds: float) -> None:
        """Hold all slots for *key* for *seconds* across every process."""
        if not math.isfinite(seconds):
            raise ValueError(f"pause seconds must be finite, got {seconds}")
        if seconds <= 0:
            return
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                now = self._now_locked()
                deadline = now + seconds
                row = self._conn.execute(
                    "SELECT next_allowed, not_before FROM quota WHERE key = ?",
                    (key,),
                ).fetchone()
                if row is None:
                    next_allowed, not_before = 0.0, 0.0
                else:
                    next_allowed, not_before = float(row[0]), float(row[1])
                if deadline > not_before:
                    self._conn.execute(
                        "INSERT INTO quota (key, next_allowed, not_before)"
                        " VALUES (?, ?, ?)"
                        " ON CONFLICT(key) DO UPDATE SET"
                        " next_allowed = excluded.next_allowed,"
                        " not_before = excluded.not_before",
                        (key, max(next_allowed, deadline), deadline),
                    )
                self._conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.execute("ROLLBACK")
                raise

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()

    def __enter__(self) -> SqliteLimiterBackend:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


# Grant when within this fraction of a full token — avoids a float-precision
# spin where a caller is repeatedly told to wait ~1e-17s for the remainder.
_GRANT_EPSILON = 1e-9
# Never tell a caller to sleep less than this; guarantees the clock advances
# between acquire attempts.
_MIN_WAIT = 1e-6
# AIMD defaults (validated in #53/#54): halve on throttle, floor at 2% of
# ceiling, and recover from 50% -> 100% of ceiling in ~30s of successes.
_AIMD_DECREASE = 0.5
_AIMD_FLOOR_FRAC = 0.02
_AIMD_RECOVER_SECONDS = 30.0
# Cap single-success jump at 5% of ceiling so low-rate / floored limiters
# ramp smoothly instead of jumping straight back to ceiling in one call.
_AIMD_MAX_STEP_FRAC = 0.05


class Limiter:
    """Shareable token-bucket rate limiter.

    Up to ``rate_limit.burst`` calls may proceed immediately; sustained
    throughput is capped at the spec's rate. One instance may be used from
    many threads and event loops at once — the internal lock is held only
    for bookkeeping, never while sleeping.

    A token is consumed only at the moment a caller is *granted* its slot.
    A caller that gives up while waiting (timeout, cancellation) consumes
    nothing, and sleeping callers re-check shared state when they wake — a
    ``pause()`` issued while they slept is honored, never bypassed. Waiters
    are not queued FIFO; under heavy contention grant order is not
    guaranteed, only the aggregate rate.

    ``pause(seconds)`` holds *all* slots until the deadline passes and
    empties the bucket, so traffic resumes at the refill rate — one call at
    the deadline, then paced — rather than bursting into a server that just
    said stop. This is the hook for server-mandated backoff (HTTP 429
    ``Retry-After``): one task's throttle signal slows the whole pool.

    Example::

        limiter = Limiter(RateLimit(100, "minute"))
        users  = parallel_map(fetch_user,  user_ids,  rate_limit=limiter)
        orders = parallel_map(fetch_order, order_ids, rate_limit=limiter)
    """

    __slots__ = (
        "_spec",
        "_rate",
        "_ceiling",
        "_floor",
        "_adaptive",
        "_ai_per_s",
        "_last_cut",
        "_capacity",
        "_tokens",
        "_updated",
        "_not_before",
        "_lock",
        "_clock",
        "_backend",
        "_key",
    )

    def __init__(
        self,
        rate_limit: RateLimit,
        *,
        adaptive: bool = False,
        backend: LimiterBackend | None = None,
        key: str = "default",
        clock: Clock | None = None,
    ) -> None:
        if not isinstance(key, str) or not key:
            raise ValueError(f"Limiter key must be a non-empty str, got {key!r}")
        if adaptive and backend is not None:
            raise ValueError(
                "adaptive=True cannot be combined with a shared backend "
                "(process-local rate cuts would diverge across processes)"
            )
        if clock is not None and backend is not None:
            raise ValueError(
                "clock= cannot be combined with a shared backend "
                "(backend pacing uses the backend's own wall clock)"
            )
        if clock is not None and not isinstance(clock, Clock):
            raise TypeError(
                f"Limiter clock must satisfy the Clock protocol, "
                f"got {type(clock).__name__}"
            )
        self._spec = rate_limit
        self._rate = rate_limit.per_second
        self._ceiling = self._rate
        self._floor = max(self._ceiling * _AIMD_FLOOR_FRAC, 1e-12)
        self._adaptive = adaptive
        self._ai_per_s = self._ceiling * (1.0 - _AIMD_DECREASE) / _AIMD_RECOVER_SECONDS
        self._last_cut = -math.inf
        self._capacity = float(rate_limit.burst)
        self._tokens = self._capacity
        self._lock = threading.Lock()
        self._clock: Clock = clock if clock is not None else _SYSTEM_CLOCK
        self._updated = self._clock.now()
        self._not_before = 0.0
        self._backend = backend
        self._key = key

    @property
    def rate(self) -> float:
        """Current effective ops/second (fixed unless ``adaptive=True``)."""
        with self._lock:
            return self._rate

    def _set_rate_locked(self, new_rate: float, now: float) -> None:
        elapsed = max(0.0, now - self._updated)
        self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
        self._updated = max(self._updated, now)
        self._rate = min(self._ceiling, max(self._floor, new_rate))

    def _has_active_pacing(self, now: float) -> bool:
        """True when this in-process limiter still holds pause or refill debt."""
        if self._backend is not None:
            return False
        with self._lock:
            if self._not_before > now:
                return True
            elapsed = max(0.0, now - self._updated)
            current = min(self._capacity, self._tokens + elapsed * self._rate)
            return current < self._capacity

    def _set_rate(self, spec: RateLimit) -> None:
        """Update the limiter's rate spec live while preserving accrued tokens."""
        with self._lock:
            now = self._clock.now()
            elapsed = max(0.0, now - self._updated)
            self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
            self._updated = max(self._updated, now)
            self._spec = spec
            self._rate = spec.per_second
            self._ceiling = self._rate
            self._floor = max(self._ceiling * _AIMD_FLOOR_FRAC, 1e-12)
            self._ai_per_s = (
                self._ceiling * (1.0 - _AIMD_DECREASE) / _AIMD_RECOVER_SECONDS
            )
            self._capacity = float(spec.burst)
            self._tokens = min(self._tokens, self._capacity)

    def _on_throttle(self, sent_at: float | None = None) -> None:
        """Record an upstream throttle signal (multiplicative decrease when adaptive).

        When *sent_at* (from ``self._clock()``) is at or before the last rate
        cut, the signal is ignored so concurrent in-flight 429s from one
        overload event produce at most one halving. No-op when ``adaptive=False``.
        """
        if not self._adaptive:
            return
        with self._lock:
            now = self._clock.now()
            if sent_at is not None and sent_at <= self._last_cut:
                return
            self._last_cut = now
            self._set_rate_locked(self._rate * _AIMD_DECREASE, now)

    def _on_success(self) -> None:
        """Record a successful call (additive increase toward ceiling when adaptive).

        No-op when ``adaptive=False``.
        """
        if not self._adaptive:
            return
        with self._lock:
            if self._rate >= self._ceiling:
                return
            now = self._clock.now()
            step = min(self._ai_per_s / self._rate, self._ceiling * _AIMD_MAX_STEP_FRAC)
            self._set_rate_locked(self._rate + step, now)

    def _try_acquire(self) -> float:
        """Take one token if available now.

        Returns 0.0 on success (the token is consumed) or the seconds to
        sleep before trying again (nothing is consumed — no debt, so a
        caller that abandons the wait leaks no capacity).
        """
        if self._backend is not None:
            raw = self._backend.acquire(self._key, self._spec)
            if (
                isinstance(raw, bool)
                or not isinstance(raw, (int, float))
                or not math.isfinite(raw)
                or raw < 0
            ):
                raise ValueError(
                    f"LimiterBackend.acquire() must return a finite delay >= 0, "
                    f"got {raw!r}"
                )
            return float(raw)
        with self._lock:
            now = self._clock.now()
            if self._not_before > now:
                return self._not_before - now
            elapsed = max(0.0, now - self._updated)
            self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
            self._updated = max(self._updated, now)
            if self._tokens >= 1.0 - _GRANT_EPSILON:
                self._tokens -= 1.0
                return 0.0
            return max((1.0 - self._tokens) / self._rate, _MIN_WAIT)

    def _wait_interruptible(
        self,
        timeout: float | None = None,
        stop_wait: Callable[[float], bool] | None = None,
    ) -> bool:
        """Block until a token is granted, waking immediately on *stop_wait*.

        If *stop_wait* is provided (e.g. ``stop._event.wait``), sleeps wait on
        that event rather than ``time.sleep`` so cancellation wakes up
        immediately with zero polling and zero token consumption.
        """
        deadline = (self._clock.now() + timeout) if timeout is not None else None
        while True:
            if stop_wait is not None and stop_wait(0.0):
                return False
            delay = self._try_acquire()
            if delay <= 0:
                return True
            if deadline is not None and self._clock.now() + delay > deadline:
                return False
            if stop_wait is not None and self._clock is _SYSTEM_CLOCK:
                if stop_wait(_sleep_chunk(delay, self._clock)):
                    return False
            else:
                self._clock.sleep(_sleep_chunk(delay, self._clock))

    def wait(self, timeout: float | None = None) -> bool:
        """Block the calling thread until a token is granted.

        With *timeout*, give up once a grant cannot happen within the
        budget — consuming nothing — and return ``False``. Token accrual
        is deterministic (a ``pause()`` can only push it further out), so
        a predicted wait beyond the budget returns immediately instead of
        sleeping the budget away. This is what lets a driver honor a
        total ``timeout=`` while pacing submissions.
        """
        return self._wait_interruptible(timeout=timeout)

    async def _wait_async_deadline(self, deadline: float | None = None) -> bool:
        """Await until a token is granted, or return ``False`` if *deadline* expires."""
        while True:
            if self._backend is not None:
                delay = await asyncio.to_thread(self._try_acquire)
            else:
                delay = self._try_acquire()
            if delay <= 0:
                return True
            if deadline is not None and self._clock.now() + delay > deadline:
                return False
            await self._clock.asleep(_sleep_chunk(delay, self._clock))

    async def wait_async(self) -> None:
        """Await until a token is granted."""
        await self._wait_async_deadline()

    async def _pause_async(self, seconds: float) -> None:
        if self._backend is not None:
            await asyncio.to_thread(self.pause, seconds)
        else:
            self.pause(seconds)

    def pause(self, seconds: float) -> None:
        """Hold all slots for *seconds* (server-mandated backoff).

        Concurrent pauses don't stack — the furthest deadline wins. The
        bucket is left with exactly one token at the deadline: the retrying
        task proceeds the moment the server allows, everyone else resumes
        at the refill pace.
        """
        if not math.isfinite(seconds):
            raise ValueError(f"pause seconds must be finite, got {seconds}")
        if seconds <= 0:
            return
        if self._backend is not None:
            self._backend.pause(self._key, seconds)
            return
        with self._lock:
            now = self._clock.now()
            deadline = now + seconds
            if deadline > self._not_before:
                if self._updated < now:
                    tokens = min(
                        self._capacity,
                        self._tokens + (now - self._updated) * self._rate,
                    )
                    accrued = tokens + (deadline - now) * self._rate
                else:
                    accrued = self._tokens + (deadline - self._updated) * self._rate
                self._not_before = deadline
                self._tokens = min(1.0, accrued)
                self._updated = deadline

    def _probe(self) -> float:
        """Current wait a new caller would face, without consuming anything.

        Test seam — like ``_try_acquire`` but side-effect-free on grant.
        """
        if self._backend is not None:
            raise NotImplementedError(
                "_probe() is only supported for in-memory Limiters"
            )
        with self._lock:
            now = self._clock.now()
            if self._not_before > now:
                extra = (
                    0.0
                    if self._tokens >= 1.0 - _GRANT_EPSILON
                    else (1.0 - self._tokens) / self._rate
                )
                return (self._not_before - now) + extra
            elapsed = max(0.0, now - self._updated)
            tokens = min(self._capacity, self._tokens + elapsed * self._rate)
            if tokens >= 1.0 - _GRANT_EPSILON:
                return 0.0
            return (1.0 - tokens) / self._rate


def _validate_limiter_key(value: object) -> KeyType:
    if not isinstance(value, bool) and isinstance(value, (str, int, bytes)):
        return value
    raise TypeError(
        f"KeyedLimiter key must return str, int, or bytes, got {type(value).__name__}"
    )


def _backend_key_str(key: KeyType) -> str:
    if isinstance(key, str):
        return f"s:{key}"
    if isinstance(key, bytes):
        return f"b:{key.hex()}"
    return f"i:{key}"


class _KeyBucket:
    __slots__ = ("limiter", "in_flight", "waiters")

    def __init__(self, limiter: Limiter | None) -> None:
        self.limiter = limiter
        self.in_flight = 0
        self.waiters = 0


class KeyedLimiter:
    """Per-key rate and in-flight concurrency limiter without head-of-line blocking.

    Maps each item to a key (e.g. hostname or tenant) via *key* and enforces:

    - optional per-key pacing (*rate*, changeable live per key via ``set_rate``),
    - optional per-key concurrency cap (*max_in_flight*, in-process),
    - per-key server backoff via ``pause(key, seconds)`` (one throttled key
      never pauses other keys),
    - optional cross-process ``backend=`` for per-key pacing (in-flight counts
      remain in-process),
    - LRU eviction of idle keys bounded by *max_keys*.

    Example::

        from urllib.parse import urlsplit
        from pyarallel import KeyedLimiter, RateLimit, parallel_map

        limiter = KeyedLimiter(
            key=lambda url: urlsplit(url).hostname or "",
            rate=RateLimit(1, "second"),
            max_in_flight=1,
        )
        result = parallel_map(fetch, urls, workers=50, rate_limit=limiter)
    """

    __slots__ = (
        "_key_fn",
        "_default_rate",
        "_max_in_flight",
        "_max_keys",
        "_backend",
        "_clock",
        "_lock",
        "_cond",
        "_async_waiters",
        "_release_seq",
        "_keys",
        "_rate_overrides",
    )

    def __init__(
        self,
        *,
        key: Callable[[Any], KeyType],
        rate: RateLimit | float | None = None,
        max_in_flight: int | None = None,
        max_keys: int = 10_000,
        backend: LimiterBackend | None = None,
        clock: Clock | None = None,
    ) -> None:
        if rate is None and max_in_flight is None:
            raise ValueError(
                "KeyedLimiter requires at least one of rate= or max_in_flight="
            )
        if isinstance(rate, bool) or (
            rate is not None and not isinstance(rate, (RateLimit, int, float))
        ):
            raise TypeError(
                f"KeyedLimiter rate must be RateLimit or float, got {rate!r}"
            )
        if isinstance(rate, (int, float)):
            rate = RateLimit(rate)
        if max_in_flight is not None and (
            isinstance(max_in_flight, bool)
            or not isinstance(max_in_flight, int)
            or max_in_flight < 1
        ):
            raise ValueError(
                f"KeyedLimiter max_in_flight must be an int >= 1, got {max_in_flight!r}"
            )
        if isinstance(max_keys, bool) or not isinstance(max_keys, int) or max_keys < 1:
            raise ValueError(
                f"KeyedLimiter max_keys must be an int >= 1, got {max_keys!r}"
            )
        if clock is not None and backend is not None:
            raise ValueError(
                "clock= cannot be combined with a shared backend "
                "(backend pacing uses the backend's own wall clock)"
            )
        if clock is not None and not isinstance(clock, Clock):
            raise TypeError(
                f"KeyedLimiter clock must satisfy the Clock protocol, "
                f"got {type(clock).__name__}"
            )
        self._key_fn = key
        self._default_rate: RateLimit | None = rate
        self._max_in_flight = max_in_flight
        self._max_keys = max_keys
        self._backend = backend
        self._clock: Clock = clock if clock is not None else _SYSTEM_CLOCK
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._async_waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = (
            set()
        )
        self._release_seq = 0
        self._keys: OrderedDict[KeyType, _KeyBucket] = OrderedDict()
        self._rate_overrides: dict[KeyType, RateLimit] = {}

    def _extract_key(self, item: Any) -> KeyType:
        return _validate_limiter_key(self._key_fn(item))

    def _make_limiter_locked(self, key: KeyType) -> Limiter | None:
        spec = self._rate_overrides.get(key, self._default_rate)
        if spec is None:
            return None
        if self._backend is not None:
            return Limiter(spec, backend=self._backend, key=_backend_key_str(key))
        return Limiter(spec, clock=self._clock)

    def _evict_if_full_locked(self, *, exclude: KeyType | None = None) -> None:
        now = self._clock.now()
        while len(self._keys) > self._max_keys:
            victim: KeyType | None = None
            skipped: list[KeyType] = []
            for candidate, entry in self._keys.items():
                if candidate == exclude or entry.in_flight > 0 or entry.waiters > 0:
                    skipped.append(candidate)
                    if len(skipped) >= 8:
                        break
                    continue
                if entry.limiter is not None and entry.limiter._has_active_pacing(now):
                    skipped.append(candidate)
                    if len(skipped) >= 8:
                        break
                    continue
                victim = candidate
                break
            for k in skipped:
                self._keys.move_to_end(k)
            if victim is None:
                # Oldest sampled keys are still in-flight, paused, or owing
                # refill time; rotated to tail so idle keys surface next time.
                break
            self._keys.pop(victim, None)

    def _get_entry_locked(self, key: KeyType) -> _KeyBucket:
        entry = self._keys.get(key)
        if entry is None:
            entry = _KeyBucket(self._make_limiter_locked(key))
            self._keys[key] = entry
            self._evict_if_full_locked(exclude=key)
        else:
            self._keys.move_to_end(key)
            if len(self._keys) > self._max_keys:
                self._evict_if_full_locked(exclude=key)
        return entry

    def set_rate(self, key: KeyType, rate: RateLimit | float) -> None:
        """Update the pacing rate for *key* live (safe mid-run)."""
        _validate_limiter_key(key)
        if isinstance(rate, bool) or not isinstance(rate, (RateLimit, int, float)):
            raise TypeError(f"rate must be RateLimit or float, got {rate!r}")
        spec = RateLimit(rate) if isinstance(rate, (int, float)) else rate
        with self._lock:
            self._rate_overrides[key] = spec
            entry = self._keys.get(key)
            if entry is None:
                return
            if self._backend is not None or entry.limiter is None:
                entry.limiter = self._make_limiter_locked(key)
                return
            entry.limiter._set_rate(spec)

    def pause(self, key: KeyType, seconds: float) -> None:
        """Hold all slots for *key* only for *seconds* (e.g. HTTP 429 Retry-After)."""
        _validate_limiter_key(key)
        if not math.isfinite(seconds):
            raise ValueError(f"pause seconds must be finite, got {seconds}")
        if seconds <= 0:
            return
        if self._backend is not None:
            self._backend.pause(_backend_key_str(key), seconds)
            return
        with self._lock:
            entry = self._get_entry_locked(key)
            if entry.limiter is not None:
                entry.limiter.pause(seconds)

    async def _pause_async(self, key: KeyType, seconds: float) -> None:
        if self._backend is not None:
            await asyncio.to_thread(self.pause, key, seconds)
        else:
            self.pause(key, seconds)

    def _try_admit(self, key: KeyType) -> tuple[bool, float]:
        """Try to admit one item for *key* without blocking.

        Returns ``(True, 0.0)`` when admitted (in-flight incremented and rate
        token consumed), or ``(False, delay)`` when not ready (``math.inf``
        when blocked by ``max_in_flight``, or positive seconds until the next
        rate token).
        """
        with self._lock:
            entry = self._get_entry_locked(key)
            if (
                self._max_in_flight is not None
                and entry.in_flight >= self._max_in_flight
            ):
                return False, math.inf
            lim = entry.limiter
            if lim is None:
                entry.in_flight += 1
                return True, 0.0
            if lim._backend is None:
                delay = lim._try_acquire()
                if delay <= 0:
                    entry.in_flight += 1
                    return True, 0.0
                return False, delay
            # Backend-backed limiter: reserve in-flight slot optimistically
            # before releasing self._lock for backend I/O, rolling back on denial.
            entry.in_flight += 1
        try:
            delay = lim._try_acquire()
        except Exception:
            self._release(key)
            raise
        if delay <= 0:
            return True, 0.0
        self._release(key)
        return False, delay

    async def _try_admit_async(self, key: KeyType) -> tuple[bool, float]:
        if self._backend is not None:
            task = asyncio.create_task(asyncio.to_thread(self._try_admit, key))
            try:
                return await asyncio.shield(task)
            except BaseException:
                # Caller was cancelled while backend I/O was in flight: if the
                # worker thread still grants a reservation, roll it back.
                def _rollback(done: asyncio.Task[tuple[bool, float]]) -> None:
                    if not done.cancelled() and done.exception() is None:
                        admitted, _delay = done.result()
                        if admitted:
                            self._release(key)

                task.add_done_callback(_rollback)
                raise
        return self._try_admit(key)

    def _release(self, key: KeyType) -> None:
        """Release one in-flight slot for *key* (safe to call from finally)."""
        waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()
        with self._cond:
            entry = self._keys.get(key)
            if entry is not None and entry.in_flight > 0:
                entry.in_flight -= 1
                self._release_seq += 1
                self._cond.notify_all()
                if self._async_waiters:
                    waiters, self._async_waiters = self._async_waiters, set()
        for loop, ev in waiters:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(ev.set)

    def _release_all(self, in_flight: dict[int, KeyType]) -> None:
        """Release every tracked in-flight slot and clear *in_flight*."""
        if not in_flight:
            return
        for kkey in list(in_flight.values()):
            self._release(kkey)
        in_flight.clear()

    def _wait_for_release(self, timeout: float | None = None) -> None:
        """Wait for another thread to release a ``max_in_flight`` slot."""
        wait_for = 0.02 if timeout is None else min(max(0.0, timeout), 0.02)
        if wait_for <= 0:
            return
        with self._cond:
            self._cond.wait(timeout=wait_for)

    async def _wait_for_release_async(
        self,
        max_wait: float | None = None,
        *,
        since_seq: int | None = None,
        stop_event: asyncio.Event | None = None,
    ) -> None:
        """Wait until another coroutine/thread releases a ``max_in_flight`` slot."""
        if max_wait is not None and max_wait <= 0:
            return
        if stop_event is not None and stop_event.is_set():
            return
        loop = asyncio.get_running_loop()
        ev = asyncio.Event()
        entry = (loop, ev)
        with self._lock:
            if since_seq is not None and self._release_seq != since_seq:
                return
            self._async_waiters.add(entry)
        try:
            wait_for = 0.05 if max_wait is None else min(max_wait, 0.05)
            if stop_event is not None:
                rel_t = asyncio.create_task(ev.wait())
                stop_t = asyncio.create_task(stop_event.wait())
                try:
                    await asyncio.wait(
                        {rel_t, stop_t},
                        timeout=wait_for,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for t in (rel_t, stop_t):
                        if not t.done():
                            t.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await t
            else:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(ev.wait(), timeout=wait_for)
        finally:
            with self._lock:
                self._async_waiters.discard(entry)

    def _limiter_for_key(self, key: KeyType) -> Limiter | None:
        with self._lock:
            if self._default_rate is None and key not in self._rate_overrides:
                return None
            entry = self._get_entry_locked(key)
            return entry.limiter

    def _pin_key_limiter(
        self, key: KeyType
    ) -> tuple[_KeyBucket | None, Limiter | None]:
        """Return ``(entry, limiter)`` with *entry* pinned against LRU eviction."""
        with self._lock:
            if self._default_rate is None and key not in self._rate_overrides:
                return None, None
            entry = self._get_entry_locked(key)
            if entry.limiter is None:
                return None, None
            entry.waiters += 1
            return entry, entry.limiter

    def _unpin_key_limiter(self, entry: _KeyBucket | None) -> None:
        if entry is None:
            return
        with self._lock:
            entry.waiters = max(0, entry.waiters - 1)

    def in_flight(self, key: KeyType) -> int:
        """Current number of in-flight items for *key*."""
        with self._lock:
            entry = self._keys.get(key)
            return entry.in_flight if entry is not None else 0


def _fixed_bulkhead_key(_item: Any) -> str:
    return "bulkhead"


class Bulkhead(KeyedLimiter):
    """Reusable cross-operation concurrency cap (thin wrapper over ``KeyedLimiter``).

    Limits how many items may run concurrently across one or more
    ``parallel_map`` / ``async_parallel_map`` calls sharing the same
    ``Bulkhead`` instance.

    Example::

        db_pool = Bulkhead(8)
        r1 = parallel_map(query_a, items_a, workers=16, rate_limit=db_pool)
        r2 = parallel_map(query_b, items_b, workers=16, rate_limit=db_pool)
    """

    def __init__(self, max_in_flight: int) -> None:
        super().__init__(key=_fixed_bulkhead_key, max_in_flight=max_in_flight)


def _as_limiter(
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None,
    *,
    clock: Clock | None = None,
) -> Limiter | None:
    """Normalize a non-keyed ``rate_limit`` argument into a ``Limiter`` (or None)."""
    if rate_limit is None or isinstance(rate_limit, KeyedLimiter):
        return None
    if isinstance(rate_limit, Limiter):
        return rate_limit
    if isinstance(rate_limit, (int, float)):
        rate_limit = RateLimit(rate_limit)
    return Limiter(rate_limit, clock=clock)
