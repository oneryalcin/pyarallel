"""Testing utilities for ``pyarallel`` (zero runtime dependencies)."""

from __future__ import annotations

import asyncio
import math
import threading

__all__ = ["FakeClock"]


class FakeClock:
    """Thread-safe virtual ``Clock`` that advances time on ``sleep`` / ``asleep``.

    Pass one ``FakeClock`` instance to ``Limiter``, ``Retry``, and
    ``parallel_map`` / ``async_parallel_map`` to test rate limiting,
    ``Retry-After`` pauses, and retry backoff deterministically in
    milliseconds without monkeypatching ``time.sleep``.

    Example::

        from pyarallel import Limiter, RateLimit, Retry, parallel_map
        from pyarallel.testing import FakeClock

        clock = FakeClock()
        limiter = Limiter(RateLimit(10, "second"), clock=clock)
        retry = Retry.for_http(on=(MyHttpError,), clock=clock)
        result = parallel_map(call, items, rate_limit=limiter, retry=retry, clock=clock)
        assert clock.now() >= 7.0
    """

    __slots__ = ("_lock", "_now")

    def __init__(self, start: float = 0.0) -> None:
        if isinstance(start, bool) or not math.isfinite(start):
            raise ValueError(f"FakeClock start must be finite, got {start!r}")
        self._lock = threading.Lock()
        self._now = float(start)

    def now(self) -> float:
        """Return the current virtual time in seconds."""
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> None:
        """Advance virtual time by *seconds* (>= 0)."""
        if isinstance(seconds, bool) or not math.isfinite(seconds) or seconds < 0:
            raise ValueError(
                f"FakeClock advance must be >= 0 and finite, got {seconds!r}"
            )
        with self._lock:
            self._now += float(seconds)

    def sleep(self, seconds: float) -> None:
        """Advance virtual time by *seconds* without blocking."""
        if isinstance(seconds, bool) or not math.isfinite(seconds):
            raise ValueError(f"FakeClock sleep must be finite, got {seconds!r}")
        if seconds <= 0:
            return
        self.advance(seconds)

    async def asleep(self, seconds: float) -> None:
        """Advance virtual time by *seconds* and yield once to the event loop."""
        if isinstance(seconds, bool) or not math.isfinite(seconds):
            raise ValueError(f"FakeClock asleep must be finite, got {seconds!r}")
        if seconds > 0:
            self.advance(seconds)
        await asyncio.sleep(0)
