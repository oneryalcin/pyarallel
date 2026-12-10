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
import sqlite3
import stat
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Protocol, runtime_checkable

from .clock import _SYSTEM_CLOCK, Clock
from .policies import RateLimit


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


class SqliteLimiterBackend:
    """SQLite-backed ``LimiterBackend`` for sharing one quota across processes.

    Uses a single-row GCRA reservation model under ``BEGIN IMMEDIATE`` and
    SQLite's ``unixepoch('subsec')`` clock so multiple processes on one machine
    share one rate budget and ``Retry-After`` pauses without read-modify-write
    races. Creates the database with ``0o600`` permissions (POSIX) and fails
    closed on SQLite errors.

    Example::

        backend = SqliteLimiterBackend("quota.db")
        limiter = Limiter(
            RateLimit(600, "minute"),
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
            return max(0.0, float(self._backend.acquire(self._key, self._spec)))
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
                if stop_wait(delay):
                    return False
            else:
                self._clock.sleep(delay)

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
            await self._clock.asleep(delay)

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


def _as_limiter(
    rate_limit: Limiter | RateLimit | float | None,
    *,
    clock: Clock | None = None,
) -> Limiter | None:
    """Normalize the ``rate_limit`` argument into a ``Limiter`` (or None)."""
    if rate_limit is None:
        return None
    if isinstance(rate_limit, Limiter):
        return rate_limit
    if isinstance(rate_limit, (int, float)):
        rate_limit = RateLimit(rate_limit)
    return Limiter(rate_limit, clock=clock)
