"""Tests for adaptive (AIMD) rate limiting (#53)."""

from __future__ import annotations

import pickle

import pytest

from pyarallel import (
    Limiter,
    RateLimit,
    Retry,
    async_parallel_map,
    parallel_map,
)


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _HttpError(Exception):
    def __init__(self, status: int, retry_after: str | None = None) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        self.headers = {} if retry_after is None else {"retry-after": retry_after}


class TestAdaptiveLimiterUnit:
    def test_fixed_limiter_ignores_feedback_by_default(self) -> None:
        limiter = Limiter(RateLimit(100, "second"))
        assert limiter.rate == pytest.approx(100.0)
        limiter._on_throttle()
        assert limiter.rate == pytest.approx(100.0)
        limiter._on_success()
        assert limiter.rate == pytest.approx(100.0)

    def test_multiplicative_decrease_doubles_pacing_delay_and_clamps_floor(
        self,
    ) -> None:
        clock = _FakeClock()
        limiter = Limiter._with_clock(
            RateLimit(100, "second", burst=1), clock, adaptive=True
        )
        assert limiter._try_acquire() == 0.0
        assert limiter._probe() == pytest.approx(0.01)  # 1/100s

        limiter._on_throttle(sent_at=clock())
        assert limiter.rate == pytest.approx(50.0)
        # Actual pacing cost doubled: 1/50s = 0.02s
        assert limiter._probe() == pytest.approx(0.02)

        clock.advance(1.0)
        limiter._on_throttle(sent_at=clock())
        assert limiter.rate == pytest.approx(25.0)

        for _ in range(20):
            clock.advance(1.0)
            limiter._on_throttle(sent_at=clock())
        assert limiter.rate == pytest.approx(2.0)

    def test_debounces_same_tick_and_pre_cut_concurrent_throttles(self) -> None:
        clock = _FakeClock(start=10.0)
        limiter = Limiter._with_clock(RateLimit(100, "second"), clock, adaptive=True)
        # Same-tick concurrent throttles (sent_at == now): at most one cut.
        limiter._on_throttle(sent_at=10.0)
        limiter._on_throttle(sent_at=10.0)
        assert limiter.rate == pytest.approx(50.0)

        # Pre-cut batch arriving later: still ignored.
        clock.advance(0.1)
        limiter._on_throttle(sent_at=9.9)
        assert limiter.rate == pytest.approx(50.0)

        # Fresh request sent strictly after last_cut (10.1 > 10.0) cuts again.
        fresh_sent = clock()
        clock.advance(0.1)
        limiter._on_throttle(sent_at=fresh_sent)
        assert limiter.rate == pytest.approx(25.0)

    def test_low_rate_and_floored_limiter_ramps_smoothly(self) -> None:
        """Regression: 1 success at low rate / floor must not jump to ceiling."""
        clock = _FakeClock()
        for spec in (RateLimit(1, "second"), RateLimit(10, "minute")):
            limiter = Limiter._with_clock(spec, clock, adaptive=True)
            ceiling = spec.per_second
            for _ in range(10):
                clock.advance(1.0)
                limiter._on_throttle(sent_at=clock())
            before = limiter.rate
            limiter._on_success()
            assert limiter.rate - before <= ceiling * 0.05 + 1e-12
            assert limiter.rate < ceiling

    def test_additive_increase_recovers_to_ceiling_and_never_exceeds(self) -> None:
        clock = _FakeClock()
        limiter = Limiter._with_clock(RateLimit(100, "second"), clock, adaptive=True)
        limiter._on_throttle(sent_at=clock())
        assert limiter.rate == pytest.approx(50.0)

        prev = limiter.rate
        for _ in range(5000):
            clock.advance(0.02)
            limiter._on_success()
            assert limiter.rate >= prev
            assert limiter.rate <= 100.0 + 1e-9
            prev = limiter.rate
        assert limiter.rate == pytest.approx(100.0)

    def test_throttle_before_pause_accrues_at_post_cut_rate(self) -> None:
        clock = _FakeClock(start=10.0)
        limiter = Limiter._with_clock(
            RateLimit(10, "second", burst=1), clock, adaptive=True
        )
        assert limiter._try_acquire() == 0.0  # tokens = 0
        limiter._on_throttle(sent_at=clock())  # rate: 10 -> 5
        limiter.pause(0.1)  # 0.1s * 5/s = 0.5 tokens at deadline
        clock.advance(0.1)
        # Still needs 0.5 tokens at 5/s = 0.1s more
        assert limiter._probe() == pytest.approx(0.1)


class TestAdaptiveIntegration:
    def test_sync_429_without_retry_after_cuts_rate_and_recovers(self) -> None:
        limiter = Limiter(RateLimit(1000, "second", burst=10), adaptive=True)
        retry = Retry.for_http(
            on=(_HttpError, ConnectionError),
            attempts=3,
            backoff=0,
            jitter=False,
        )
        throttled_once = False

        def work(x: int) -> int:
            nonlocal throttled_once
            if x == 0 and not throttled_once:
                throttled_once = True
                raise _HttpError(429)  # NO Retry-After header
            return x

        res = parallel_map(
            work, range(20), sequential=True, rate_limit=limiter, retry=retry
        )
        assert res.ok
        assert 500.0 < limiter.rate < 600.0

    def test_connection_error_and_http_500_do_not_cut_adaptive_rate(self) -> None:
        limiter = Limiter(RateLimit(1000, "second", burst=10), adaptive=True)
        retry = Retry.for_http(
            on=(_HttpError, ConnectionError),
            statuses={429, 500},
            attempts=3,
            backoff=0,
            jitter=False,
        )
        seen: set[int] = set()

        def work(x: int) -> int:
            if x not in seen:
                seen.add(x)
                if x == 0:
                    raise ConnectionError("network blip")
                if x == 1:
                    raise _HttpError(500)
            return x

        res = parallel_map(
            work, [0, 1], sequential=True, rate_limit=limiter, retry=retry
        )
        assert res.ok
        assert limiter.rate == pytest.approx(1000.0)

    def test_zero_server_wait_does_not_cut_rate(self) -> None:
        limiter = Limiter(RateLimit(1000, "second", burst=10), adaptive=True)
        retry = Retry(
            attempts=2,
            backoff=0,
            jitter=False,
            wait_from=lambda _e: 0.0,
        )
        first = True

        def work(x: int) -> int:
            nonlocal first
            if first:
                first = False
                raise RuntimeError("transient")
            return x

        res = parallel_map(work, [1], sequential=True, rate_limit=limiter, retry=retry)
        assert res.ok
        assert limiter.rate == pytest.approx(1000.0)

    def test_single_attempt_throttle_still_cuts_rate(self) -> None:
        limiter = Limiter(RateLimit(1000, "second", burst=10), adaptive=True)
        retry = Retry.for_http(on=(_HttpError,), attempts=1, backoff=0, jitter=False)

        def work(x: int) -> int:
            raise _HttpError(429)

        res = parallel_map(work, [1], sequential=True, rate_limit=limiter, retry=retry)
        assert not res.ok
        assert limiter.rate == pytest.approx(500.0)

    async def test_async_429_without_retry_after_cuts_rate(self) -> None:
        limiter = Limiter(RateLimit(1000, "second", burst=10), adaptive=True)
        retry = Retry.for_http(
            on=(_HttpError, ConnectionError),
            attempts=3,
            backoff=0,
            jitter=False,
        )
        throttled_once = False

        async def work(x: int) -> int:
            nonlocal throttled_once
            if x == 0 and not throttled_once:
                throttled_once = True
                raise _HttpError(429)
            return x

        res = await async_parallel_map(
            work, range(5), concurrency=1, rate_limit=limiter, retry=retry
        )
        assert res.ok
        assert 500.0 < limiter.rate < 600.0

    def test_custom_throttle_if_works_for_non_http_errors(self) -> None:
        class GrpcError(Exception):
            def __init__(self, code: str) -> None:
                super().__init__(code)
                self.code = code

        limiter = Limiter(RateLimit(200, "second", burst=5), adaptive=True)
        retry = Retry(
            attempts=2,
            backoff=0,
            jitter=False,
            on=(GrpcError,),
            throttle_if=lambda e: (
                isinstance(e, GrpcError) and e.code == "RESOURCE_EXHAUSTED"
            ),
        )
        first = True

        def work(x: int) -> int:
            nonlocal first
            if first:
                first = False
                raise GrpcError("RESOURCE_EXHAUSTED")
            return x

        res = parallel_map(work, [1], sequential=True, rate_limit=limiter, retry=retry)
        assert res.ok
        assert 100.0 < limiter.rate < 120.0

    def test_retry_for_http_remains_picklable_for_process_executor(self) -> None:
        retry = Retry.for_http(on=(_HttpError, ConnectionError))
        roundtripped = pickle.loads(pickle.dumps(retry))
        assert roundtripped._is_throttle(_HttpError(429))
        assert not roundtripped._is_throttle(ConnectionError("blip"))
