"""Rate limiter runtime: turns a ``RateLimit`` spec into enforced pacing.

``RateLimit`` is the spec; ``Limiter`` is the runtime state that enforces it.
Passing a ``RateLimit`` (or a plain number) to an entry point creates a
private ``Limiter`` for that call. Passing a ``Limiter`` instance shares one
budget across calls and functions — the right model when a quota belongs to
an API key rather than to a single operation.
"""

from __future__ import annotations

import asyncio
import math
import threading
import time
from collections.abc import Callable

from .policies import RateLimit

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
    )

    def __init__(self, rate_limit: RateLimit, *, adaptive: bool = False) -> None:
        self._rate = rate_limit.per_second
        self._ceiling = self._rate
        self._floor = max(self._ceiling * _AIMD_FLOOR_FRAC, 1e-12)
        self._adaptive = adaptive
        self._ai_per_s = self._ceiling * (1.0 - _AIMD_DECREASE) / _AIMD_RECOVER_SECONDS
        self._last_cut = -math.inf
        self._capacity = float(rate_limit.burst)
        self._tokens = self._capacity
        self._lock = threading.Lock()
        self._clock: Callable[[], float] = time.monotonic
        self._updated = self._clock()
        self._not_before = 0.0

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
            now = self._clock()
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
            now = self._clock()
            step = min(self._ai_per_s / self._rate, self._ceiling * _AIMD_MAX_STEP_FRAC)
            self._set_rate_locked(self._rate + step, now)

    def _try_acquire(self) -> float:
        """Take one token if available now.

        Returns 0.0 on success (the token is consumed) or the seconds to
        sleep before trying again (nothing is consumed — no debt, so a
        caller that abandons the wait leaks no capacity).
        """
        with self._lock:
            now = self._clock()
            if self._not_before > now:
                return self._not_before - now
            elapsed = max(0.0, now - self._updated)
            self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
            self._updated = max(self._updated, now)
            if self._tokens >= 1.0 - _GRANT_EPSILON:
                self._tokens -= 1.0
                return 0.0
            return max((1.0 - self._tokens) / self._rate, _MIN_WAIT)

    @classmethod
    def _with_clock(
        cls,
        rate_limit: RateLimit,
        clock: Callable[[], float],
        *,
        adaptive: bool = False,
    ) -> Limiter:
        """Construct a ``Limiter`` bound to a custom monotonic clock (test seam)."""
        inst = cls(rate_limit, adaptive=adaptive)
        inst._clock = clock
        inst._updated = clock()
        return inst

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
        deadline = (self._clock() + timeout) if timeout is not None else None
        while True:
            if stop_wait is not None and stop_wait(0.0):
                return False
            delay = self._try_acquire()
            if delay <= 0:
                return True
            if deadline is not None and self._clock() + delay > deadline:
                return False
            if stop_wait is not None:
                if stop_wait(delay):
                    return False
            else:
                time.sleep(delay)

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

    async def wait_async(self) -> None:
        """Await until a token is granted."""
        while True:
            delay = self._try_acquire()
            if delay <= 0:
                return
            await asyncio.sleep(delay)

    def pause(self, seconds: float) -> None:
        """Hold all slots for *seconds* (server-mandated backoff).

        Concurrent pauses don't stack — the furthest deadline wins. The
        bucket is left with exactly one token at the deadline: the retrying
        task proceeds the moment the server allows, everyone else resumes
        at the refill pace.
        """
        if seconds <= 0:
            return
        with self._lock:
            now = self._clock()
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
        with self._lock:
            now = self._clock()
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
) -> Limiter | None:
    """Normalize the ``rate_limit`` argument into a ``Limiter`` (or None)."""
    if rate_limit is None:
        return None
    if isinstance(rate_limit, Limiter):
        return rate_limit
    if isinstance(rate_limit, (int, float)):
        rate_limit = RateLimit(rate_limit)
    return Limiter(rate_limit)
