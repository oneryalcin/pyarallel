"""Clock protocol for deterministic time and sleep injection (#66).

Production code uses the default system clock (``time.monotonic``,
``time.sleep``, ``asyncio.sleep``). Tests and simulators can pass a
``Clock`` — such as ``pyarallel.testing.FakeClock`` — to ``Limiter``,
``Retry``, and ``parallel_map`` / ``async_parallel_map`` so rate-limit
pacing, ``Retry-After`` pauses, and backoff delays run in microseconds
of virtual time without monkeypatching globals.
"""

from __future__ import annotations

import asyncio
import time
from typing import Protocol, runtime_checkable


@runtime_checkable
class Clock(Protocol):
    """Monotonic clock + sleeper protocol for sync and async pacing/retry."""

    def now(self) -> float:
        """Return the current monotonic time in seconds."""
        ...

    def sleep(self, seconds: float) -> None:
        """Sleep for *seconds* (sync paths)."""
        ...

    async def asleep(self, seconds: float) -> None:
        """Sleep for *seconds* (async paths)."""
        ...


class _SystemClock:
    """Default production clock backed by stdlib ``time`` and ``asyncio``."""

    __slots__ = ()

    def now(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    async def asleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


_SYSTEM_CLOCK = _SystemClock()
