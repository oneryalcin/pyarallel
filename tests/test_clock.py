"""Tests for the Clock protocol and pyarallel.testing.FakeClock (#66)."""

from __future__ import annotations

import asyncio
import math
import threading
import time
from typing import Any

import pytest

from pyarallel import (
    Clock,
    KeyedBreaker,
    Limiter,
    RateLimit,
    Retry,
    RunStatus,
    SqliteLimiterBackend,
    StopToken,
    async_parallel,
    async_parallel_iter,
    async_parallel_map,
    async_parallel_starmap,
    parallel,
    parallel_iter,
    parallel_map,
    parallel_starmap,
)
from pyarallel.testing import FakeClock


class _FakeHttpResponse:
    def __init__(self, status_code: int, retry_after: str | None = None) -> None:
        self.status_code = status_code
        self.headers = {"Retry-After": retry_after} if retry_after is not None else {}


class _FakeHttpError(Exception):
    def __init__(self, status_code: int, retry_after: str | None = None) -> None:
        super().__init__(f"HTTP {status_code}")
        self.response = _FakeHttpResponse(status_code, retry_after)


class TestFakeClock:
    def test_satisfies_clock_protocol(self) -> None:
        clock = FakeClock()
        assert isinstance(clock, Clock)
        assert clock.now() == 0.0

    def test_start_advance_and_sleep(self) -> None:
        clock = FakeClock(start=100.0)
        assert clock.now() == 100.0
        clock.advance(2.5)
        assert clock.now() == 102.5
        clock.sleep(7.5)
        assert clock.now() == 110.0
        # Non-positive sleep is a no-op
        clock.sleep(0.0)
        clock.sleep(-5.0)
        assert clock.now() == 110.0

    def test_asleep_advances_and_yields(self) -> None:
        async def _run() -> float:
            clock = FakeClock()
            await clock.asleep(3.25)
            await clock.asleep(0.0)
            await clock.asleep(-1.0)
            return clock.now()

        assert asyncio.run(_run()) == 3.25

    @pytest.mark.parametrize("bad", [True, False, math.nan, math.inf, -math.inf])
    def test_rejects_invalid_start(self, bad: Any) -> None:
        with pytest.raises(ValueError, match="finite"):
            FakeClock(start=bad)

    @pytest.mark.parametrize("bad", [True, False, -0.1, math.nan, math.inf])
    def test_rejects_invalid_advance(self, bad: Any) -> None:
        clock = FakeClock()
        with pytest.raises(ValueError, match="finite"):
            clock.advance(bad)

    @pytest.mark.parametrize("bad", [True, False, math.nan, math.inf, -math.inf])
    def test_rejects_invalid_sleep_and_asleep(self, bad: Any) -> None:
        clock = FakeClock()
        with pytest.raises(ValueError, match="finite"):
            clock.sleep(bad)

        async def _bad_asleep() -> None:
            await clock.asleep(bad)

        with pytest.raises(ValueError, match="finite"):
            asyncio.run(_bad_asleep())

    def test_thread_safe_concurrent_advances(self) -> None:
        clock = FakeClock()

        def worker() -> None:
            for _ in range(100):
                clock.advance(1.0)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert clock.now() == 400.0


class TestLimiterWithFakeClock:
    def test_sync_wait_advances_virtual_time_without_real_sleep(self) -> None:
        clock = FakeClock()
        limiter = Limiter(RateLimit(1, "second", burst=1), clock=clock)
        wall_start = time.perf_counter()
        for _ in range(10):
            assert limiter.wait() is True
        wall_elapsed = time.perf_counter() - wall_start
        assert clock.now() == pytest.approx(9.0, abs=1e-6)
        assert wall_elapsed < 0.2

    def test_sync_pause_and_wait_on_fake_clock(self) -> None:
        clock = FakeClock()
        limiter = Limiter(RateLimit(10, "second"), clock=clock)
        assert limiter.wait() is True
        limiter.pause(7.0)
        assert limiter.wait() is True
        assert clock.now() >= 7.0

    def test_async_wait_advances_virtual_time(self) -> None:
        async def _run() -> float:
            clock = FakeClock()
            limiter = Limiter(RateLimit(2, "second", burst=1), clock=clock)
            for _ in range(5):
                await limiter.wait_async()
            return clock.now()

        wall_start = time.perf_counter()
        virtual_elapsed = asyncio.run(_run())
        assert virtual_elapsed == pytest.approx(2.0, abs=1e-6)
        assert time.perf_counter() - wall_start < 0.2

    def test_invalid_clock_raises_type_error(self) -> None:
        with pytest.raises(TypeError, match="Clock"):
            Limiter(RateLimit(10), clock=object())  # type: ignore[arg-type]


class TestIssue66AcceptanceRetryAfter:
    """Issue #66 acceptance: 429 + Retry-After: 7 pauses limiter and retries in ms."""

    @pytest.mark.parametrize("sequential", [False, True])
    def test_sync_429_retry_after_7_runs_in_milliseconds(
        self, sequential: bool
    ) -> None:
        clock = FakeClock()
        limiter = Limiter(RateLimit(10, "second"), clock=clock)
        retry = Retry.for_http(
            on=(_FakeHttpError,),
            attempts=3,
            jitter=False,
            clock=clock,
        )
        attempts: dict[int, int] = {}

        def call(item: int) -> int:
            n = attempts.get(item, 0) + 1
            attempts[item] = n
            if item == 0 and n == 1:
                raise _FakeHttpError(429, retry_after="7")
            return item * 10

        wall_start = time.perf_counter()
        result = parallel_map(
            call,
            [0, 1, 2],
            workers=2,
            rate_limit=limiter,
            retry=retry,
            clock=clock,
            sequential=sequential,
        )
        wall_elapsed = time.perf_counter() - wall_start

        assert result.ok
        assert result.values() == [0, 10, 20]
        assert result.item_results()[0].attempts == 2
        assert clock.now() >= 7.0
        assert wall_elapsed < 0.5

    def test_async_429_retry_after_7_runs_in_milliseconds(self) -> None:
        async def _run() -> tuple[list[int], int, float]:
            clock = FakeClock()
            limiter = Limiter(RateLimit(10, "second"), clock=clock)
            retry = Retry.for_http(
                on=(_FakeHttpError,),
                attempts=3,
                jitter=False,
                clock=clock,
            )
            attempts: dict[int, int] = {}

            async def call(item: int) -> int:
                n = attempts.get(item, 0) + 1
                attempts[item] = n
                if item == 0 and n == 1:
                    raise _FakeHttpError(429, retry_after="7")
                return item * 10

            result = await async_parallel_map(
                call,
                [0, 1, 2],
                concurrency=2,
                rate_limit=limiter,
                retry=retry,
                clock=clock,
            )
            assert result.ok
            return result.values(), result.item_results()[0].attempts, clock.now()

        wall_start = time.perf_counter()
        values, item0_attempts, virtual_now = asyncio.run(_run())
        wall_elapsed = time.perf_counter() - wall_start

        assert values == [0, 10, 20]
        assert item0_attempts == 2
        assert virtual_now >= 7.0
        assert wall_elapsed < 0.5


class TestRetryBackoffAndEntriesWithFakeClock:
    def test_exponential_backoff_uses_clock(self) -> None:
        clock = FakeClock()
        retry = Retry(attempts=3, backoff=10.0, jitter=False, clock=clock)
        calls = 0

        def flaky(x: int) -> int:
            nonlocal calls
            calls += 1
            if calls < 3:
                raise RuntimeError("transient")
            return x

        wall_start = time.perf_counter()
        result = parallel_map(flaky, [42], retry=retry, sequential=True)
        assert result.values() == [42]
        assert result.item_results()[0].attempts == 3
        # Attempt 0 fails -> sleep(10), attempt 1 fails -> sleep(20)
        assert clock.now() == pytest.approx(30.0)
        assert result.item_results()[0].duration == pytest.approx(30.0)
        assert time.perf_counter() - wall_start < 0.2

    @pytest.mark.parametrize("sequential", [True, False])
    def test_map_clock_drives_private_rate_limit_and_timeout(
        self, sequential: bool
    ) -> None:
        clock = FakeClock()
        result = parallel_map(
            lambda x: x,
            range(10),
            workers=1,
            window_size=1,
            rate_limit=RateLimit(1, "second"),
            timeout=3.5,
            clock=clock,
            sequential=sequential,
        )
        assert result.status is RunStatus.TIMED_OUT
        # t=0 (item 0), t=1 (item 1), t=2 (item 2), t=3 (item 3); item 4 needs t=4 > 3.5
        assert len(result.ok_values()) == 4
        assert clock.now() <= 3.5

    def test_async_map_clock_drives_private_rate_limit_and_timeout(self) -> None:
        async def _run() -> tuple[RunStatus, int, float]:
            clock = FakeClock()

            async def work(x: int) -> int:
                return x

            result = await async_parallel_map(
                work,
                range(10),
                concurrency=1,
                rate_limit=RateLimit(1, "second"),
                timeout=3.5,
                clock=clock,
            )
            return result.status, len(result.ok_values()), clock.now()

        status, ok_count, virtual_now = asyncio.run(_run())
        assert status is RunStatus.TIMED_OUT
        assert ok_count == 4
        assert virtual_now <= 3.5

    def test_async_all_succeeded_does_not_mark_timed_out_at_boundary(self) -> None:
        """Regression: finishing the final item at/past deadline must stay COMPLETED."""

        async def _run() -> RunStatus:
            clock = FakeClock()

            async def work(x: int) -> int:
                await clock.asleep(5.0)
                return x

            result = await async_parallel_map(
                work, [1], concurrency=1, timeout=4.0, clock=clock
            )
            assert result.values() == [1]
            return result.status

        assert asyncio.run(_run()) is RunStatus.COMPLETED

    def test_stop_token_with_fake_clock(self) -> None:
        clock = FakeClock()
        token = StopToken()
        calls = 0

        def work(x: int) -> int:
            nonlocal calls
            calls += 1
            if calls == 1:
                token.stop()
                raise RuntimeError("trigger cancel before backoff")
            return x

        res = parallel_map(
            work,
            [1, 2],
            retry=Retry(attempts=3, backoff=60.0, jitter=False, clock=clock),
            stop=token,
            clock=clock,
            sequential=True,
        )
        assert res.status is RunStatus.CANCELLED
        assert clock.now() == 0.0  # cancelled before sleeping 60s

    def test_clock_mismatch_and_backend_clock_rejected(self, tmp_path: Any) -> None:
        c1, c2 = FakeClock(), FakeClock()
        with pytest.raises(ValueError, match="does not match"):
            parallel_map(
                lambda x: x,
                [1],
                rate_limit=Limiter(RateLimit(10), clock=c1),
                clock=c2,
                sequential=True,
            )
        with pytest.raises(ValueError, match="does not match"):
            parallel_map(
                lambda x: x,
                [1],
                retry=Retry(clock=c1),
                clock=c2,
                sequential=True,
            )
        with pytest.raises(ValueError, match="does not match"):
            parallel_map(
                lambda x: x,
                [1],
                breaker=KeyedBreaker(key=str, trip_on=lambda _: True, clock=c1),
                clock=c2,
                sequential=True,
            )
        with (
            SqliteLimiterBackend(tmp_path / "q.db") as backend,
            pytest.raises(ValueError, match="shared backend"),
        ):
            Limiter(RateLimit(10), backend=backend, clock=c1)

        async def _async_mismatch() -> None:
            async def noop(x: int) -> int:
                return x

            await async_parallel_map(
                noop,
                [1],
                rate_limit=Limiter(RateLimit(10), clock=c1),
                clock=c2,
            )

        with pytest.raises(ValueError, match="does not match"):
            asyncio.run(_async_mismatch())

    def test_starmap_iter_and_decorators_forward_clock(self) -> None:
        clock = FakeClock()
        res = parallel_starmap(
            lambda a, b: a + b,
            [(1, 2), (3, 4), (5, 6)],
            rate_limit=RateLimit(1, "second"),
            clock=clock,
            sequential=True,
        )
        assert res.values() == [3, 7, 11]
        assert clock.now() == pytest.approx(2.0, abs=1e-6)

        clock2 = FakeClock()
        streamed = list(
            parallel_iter(
                lambda x: x * 2,
                [1, 2, 3],
                rate_limit=RateLimit(1, "second"),
                clock=clock2,
                sequential=True,
            )
        )
        assert [r.value for r in streamed] == [2, 4, 6]
        assert clock2.now() == pytest.approx(2.0, abs=1e-6)

        clock3 = FakeClock()

        @parallel(rate_limit=RateLimit(1, "second"), clock=clock3)
        def inc(x: int) -> int:
            return x + 1

        assert inc.map([1, 2, 3], sequential=True).values() == [2, 3, 4]
        assert clock3.now() == pytest.approx(2.0, abs=1e-6)

    def test_async_starmap_iter_and_decorator_forward_clock(self) -> None:
        async def _run() -> None:
            clock = FakeClock()

            async def add(a: int, b: int) -> int:
                return a + b

            res = await async_parallel_starmap(
                add,
                [(1, 2), (3, 4), (5, 6)],
                concurrency=1,
                rate_limit=RateLimit(1, "second"),
                clock=clock,
            )
            assert res.values() == [3, 7, 11]
            assert clock.now() == pytest.approx(2.0, abs=1e-6)

            clock2 = FakeClock()

            async def dbl(x: int) -> int:
                return x * 2

            items = [
                r.value
                async for r in async_parallel_iter(
                    dbl,
                    [1, 2, 3],
                    concurrency=1,
                    rate_limit=RateLimit(1, "second"),
                    clock=clock2,
                )
            ]
            assert items == [2, 4, 6]
            assert clock2.now() == pytest.approx(2.0, abs=1e-6)

            clock3 = FakeClock()

            @async_parallel(
                concurrency=1, rate_limit=RateLimit(1, "second"), clock=clock3
            )
            async def inc(x: int) -> int:
                return x + 1

            assert (await inc.map([1, 2, 3])).values() == [2, 3, 4]
            assert clock3.now() == pytest.approx(2.0, abs=1e-6)

        asyncio.run(_run())

    def test_clock_validation_rejects_bad_type_and_process_executor(self) -> None:
        with pytest.raises(TypeError, match="Clock"):
            Retry(clock=object())  # type: ignore[arg-type]

        with pytest.raises(TypeError, match="Clock"):
            parallel_map(lambda x: x, [1], clock=object())  # type: ignore[arg-type]

        with pytest.raises(ValueError, match="executor='thread'"):
            parallel_map(lambda x: x, [1], executor="process", clock=FakeClock())

        with pytest.raises(ValueError, match="executor='thread'"):
            parallel_map(lambda x: x, [1], executor="interpreter", clock=FakeClock())

        with pytest.raises(ValueError, match="executor='thread'"):
            parallel_map(
                lambda x: x,
                [1],
                executor="process",
                retry=Retry(clock=FakeClock()),
            )

        with pytest.raises(ValueError, match="executor='thread'"):
            list(parallel_iter(lambda x: x, [1], executor="process", clock=FakeClock()))

        async def _bad_async() -> None:
            async def noop(x: int) -> int:
                return x

            await async_parallel_map(noop, [1], clock=object())  # type: ignore[arg-type]

        with pytest.raises(TypeError, match="Clock"):
            asyncio.run(_bad_async())
