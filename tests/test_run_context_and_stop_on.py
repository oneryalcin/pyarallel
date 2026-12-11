"""Tests for current_run() / RunContext (#64) and stop_on= / unified stop (#65)."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

import pytest

from pyarallel import (
    Aborted,
    Limiter,
    RateLimit,
    Retry,
    RunContext,
    RunStatus,
    StopToken,
    async_parallel,
    async_parallel_iter,
    async_parallel_map,
    async_parallel_starmap,
    current_run,
    parallel,
    parallel_iter,
    parallel_map,
    parallel_starmap,
)
from pyarallel.testing import FakeClock


class _AuthError(Exception):
    def __init__(self, status: int = 401, message: str = "revoked key") -> None:
        super().__init__(message)
        self.status = status


class TestCurrentRunAndPerRequestLimiter:
    """Issue #64: current_run().limiter for multi-request items."""

    def test_current_run_is_none_outside_run(self) -> None:
        assert current_run() is None

    @pytest.mark.parametrize("sequential", [True, False])
    def test_sync_3_requests_per_item_30_items_at_60_per_min(
        self, sequential: bool
    ) -> None:
        """#64 acceptance: 30 items x 3 req/item at 60/min takes >= 89s virtual."""
        clock = FakeClock()
        limiter = Limiter(RateLimit(60, "minute", burst=1), clock=clock)
        request_times: list[float] = []
        lock = threading.Lock()

        def fetch_profile_and_pages(item: int) -> int:
            ctx = current_run()
            assert isinstance(ctx, RunContext)
            assert ctx.limiter is limiter
            with lock:
                request_times.append(clock.now())
            # 2 extra requests per item (1st token was paid at admission)
            for _ in range(2):
                assert ctx.limiter is not None
                ctx.limiter.wait()
                with lock:
                    request_times.append(clock.now())
            return item

        wall_start = time.perf_counter()
        result = parallel_map(
            fetch_profile_and_pages,
            range(30),
            workers=1,
            rate_limit=limiter,
            clock=clock,
            sequential=sequential,
        )
        wall_elapsed = time.perf_counter() - wall_start

        assert result.ok
        assert len(request_times) == 90
        # 90 requests at 1 req/s with burst=1 spans >= 89.0s of virtual time
        # (exact when sequential; FakeClock sleeps are additive under concurrency).
        if sequential:
            assert clock.now() == pytest.approx(89.0, abs=1e-6)
        else:
            assert clock.now() >= 89.0 - 1e-6
        assert wall_elapsed < 0.5
        assert current_run() is None

    def test_async_3_requests_per_item_30_items_at_60_per_min(self) -> None:
        async def _run() -> tuple[int, float]:
            clock = FakeClock()
            limiter = Limiter(RateLimit(60, "minute", burst=1), clock=clock)
            request_times: list[float] = []

            async def fetch(item: int) -> int:
                ctx = current_run()
                assert isinstance(ctx, RunContext)
                assert ctx.limiter is limiter
                request_times.append(clock.now())
                for _ in range(2):
                    assert ctx.limiter is not None
                    await ctx.limiter.wait_async()
                    request_times.append(clock.now())
                return item

            result = await async_parallel_map(
                fetch,
                range(30),
                concurrency=1,
                rate_limit=limiter,
                clock=clock,
            )
            assert result.ok
            assert current_run() is None
            return len(request_times), clock.now()

        wall_start = time.perf_counter()
        total_reqs, virtual_elapsed = asyncio.run(_run())
        assert total_reqs == 90
        assert virtual_elapsed == pytest.approx(89.0, abs=1e-6)
        assert time.perf_counter() - wall_start < 0.5

    def test_current_run_does_not_leak_across_iter_yield(self) -> None:
        seen_in_task: list[bool] = []

        def work(x: int) -> int:
            seen_in_task.append(current_run() is not None)
            return x

        for item in parallel_iter(work, [1, 2, 3], sequential=True):
            assert item.ok
            assert current_run() is None
        assert seen_in_task == [True, True, True]

        async def _async_check() -> None:
            seen_async: list[bool] = []

            async def awork(x: int) -> int:
                seen_async.append(current_run() is not None)
                return x

            async for item in async_parallel_iter(awork, [1, 2, 3], concurrency=2):
                assert item.ok
                assert current_run() is None
            assert seen_async == [True, True, True]

        asyncio.run(_async_check())


class TestStopOnFatalError:
    """Issue #65: stop_on= stops immediately, never retries, attaches stop_error."""

    @pytest.mark.parametrize("sequential", [False, True])
    def test_sync_200_items_4_workers_401_stops_immediately_zero_retries(
        self, sequential: bool
    ) -> None:
        calls = 0
        lock = threading.Lock()

        def call(item: int) -> int:
            nonlocal calls
            with lock:
                calls += 1
            raise _AuthError(401, "revoked API key")

        result = parallel_map(
            call,
            range(200),
            workers=4,
            window_size=4,
            retry=Retry(attempts=5, backoff=0, jitter=False),
            stop_on=(_AuthError,),
            sequential=sequential,
        )

        assert result.status is RunStatus.ABORTED
        assert result.aborted
        assert isinstance(result.stop_error, _AuthError)
        assert calls <= (1 if sequential else 4)
        # No item was retried
        for ir in result.item_results():
            assert ir.attempts <= 1
        with pytest.raises(Aborted) as exc_info:
            result.values()
        assert exc_info.value.__cause__ is result.stop_error

    def test_async_200_items_4_workers_401_stops_immediately_zero_retries(self) -> None:
        async def _run() -> None:
            calls = 0

            async def call(item: int) -> int:
                nonlocal calls
                calls += 1
                raise _AuthError(401, "revoked API key")

            result = await async_parallel_map(
                call,
                range(200),
                concurrency=4,
                window_size=4,
                retry=Retry(attempts=5, backoff=0, jitter=False),
                stop_on=(_AuthError,),
            )

            assert result.status is RunStatus.ABORTED
            assert isinstance(result.stop_error, _AuthError)
            assert calls <= 4
            for ir in result.item_results():
                assert ir.attempts <= 1
            with pytest.raises(Aborted) as exc_info:
                result.values()
            assert exc_info.value.__cause__ is result.stop_error

        asyncio.run(_run())

    def test_stop_on_predicate_form_and_non_matching_still_retried(self) -> None:
        attempts: dict[int, int] = {}

        def call(item: int) -> int:
            attempts[item] = attempts.get(item, 0) + 1
            if item == 0 and attempts[item] == 1:
                raise ConnectionError("transient")
            if item == 1:
                raise _AuthError(403, "forbidden")
            return item

        result = parallel_map(
            call,
            range(20),
            retry=Retry(attempts=3, backoff=0, jitter=False),
            stop_on=lambda exc: getattr(exc, "status", None) in (401, 403),
            sequential=True,
        )

        assert result.status is RunStatus.ABORTED
        assert isinstance(result.stop_error, _AuthError)
        assert result.ok_values() == [0]
        assert attempts[0] == 2  # non-matching ConnectionError was retried
        assert attempts[1] == 1  # matching 403 was NOT retried
        assert 2 not in attempts

    def test_stop_on_starmap_iter_and_decorators(self) -> None:
        res = parallel_starmap(
            lambda a, b: (_ for _ in ()).throw(_AuthError()) if a == 1 else a + b,
            [(0, 1), (1, 2), (2, 3), (3, 4)],
            stop_on=(_AuthError,),
            sequential=True,
        )
        assert res.status is RunStatus.ABORTED
        assert isinstance(res.stop_error, _AuthError)
        assert res.ok_values() == [1]

        streamed = list(
            parallel_iter(
                lambda x: (_ for _ in ()).throw(_AuthError()) if x == 1 else x,
                range(20),
                stop_on=(_AuthError,),
                sequential=True,
            )
        )
        assert len(streamed) == 2
        assert streamed[0].value == 0
        assert isinstance(streamed[1].error, _AuthError)

        @parallel(stop_on=(_AuthError,))
        def guarded(x: int) -> int:
            if x == 0:
                raise _AuthError()
            return x

        dec_res = guarded.map(range(10), sequential=True)
        assert dec_res.status is RunStatus.ABORTED
        assert isinstance(dec_res.stop_error, _AuthError)

        async def _async_surfaces() -> None:
            async def astar(a: int, b: int) -> int:
                if a == 1:
                    raise _AuthError()
                return a + b

            ares = await async_parallel_starmap(
                astar, [(0, 1), (1, 2), (2, 3)], concurrency=1, stop_on=(_AuthError,)
            )
            assert ares.status is RunStatus.ABORTED
            assert isinstance(ares.stop_error, _AuthError)

            @async_parallel(concurrency=1, stop_on=(_AuthError,))
            async def aguarded(x: int) -> int:
                if x == 1:
                    raise _AuthError()
                return x

            adres = await aguarded.map(range(10))
            assert adres.status is RunStatus.ABORTED
            assert isinstance(adres.stop_error, _AuthError)

            aitems = [
                r
                async for r in async_parallel_iter(
                    aguarded, range(10), concurrency=1, stop_on=(_AuthError,)
                )
            ]
            assert len(aitems) == 2
            assert isinstance(aitems[1].error, _AuthError)

        asyncio.run(_async_surfaces())

    @pytest.mark.parametrize(
        "bad",
        [_AuthError, (), (int,), ("not_a_type",), 123],
    )
    def test_stop_on_validation_rejects_invalid_specs(self, bad: Any) -> None:
        with pytest.raises(TypeError, match="stop_on="):
            parallel_map(lambda x: x, [1], stop_on=bad, sequential=True)


class TestUnifiedStopState:
    """Every early end sets both current_run().stopped and caller's StopToken."""

    @pytest.mark.parametrize("sequential", [True, False])
    def test_max_errors_sets_caller_stop_token(self, sequential: bool) -> None:
        token = StopToken()

        def boom(x: int) -> int:
            raise ValueError("fail")

        res = parallel_map(
            boom,
            range(10),
            workers=2,
            max_errors=1,
            stop=token,
            sequential=sequential,
        )
        assert res.status is RunStatus.ABORTED
        assert token.stopped is True

    @pytest.mark.parametrize("sequential", [True, False])
    def test_stop_on_sets_caller_stop_token(self, sequential: bool) -> None:
        token = StopToken()

        def boom(x: int) -> int:
            raise _AuthError()

        res = parallel_map(
            boom,
            range(10),
            workers=2,
            stop_on=(_AuthError,),
            stop=token,
            sequential=sequential,
        )
        assert res.status is RunStatus.ABORTED
        assert token.stopped is True

    def test_timeout_sets_caller_stop_token(self) -> None:
        clock = FakeClock()
        token = StopToken()
        res = parallel_map(
            lambda x: x,
            range(10),
            rate_limit=RateLimit(1, "second"),
            timeout=1.5,
            stop=token,
            clock=clock,
            sequential=True,
        )
        assert res.status is RunStatus.TIMED_OUT
        assert token.stopped is True

    @pytest.mark.parametrize("sequential", [True, False])
    def test_current_run_stop_cancels_run_and_sets_caller_token(
        self, sequential: bool
    ) -> None:
        token = StopToken()
        observed_reason: list[str | None] = []

        def work(x: int) -> int:
            ctx = current_run()
            assert ctx is not None
            if x == 1:
                ctx.stop("done enough")
                observed_reason.append(ctx.stop_reason)
                assert ctx.stopped is True
            return x

        res = parallel_map(
            work,
            range(20),
            workers=1,
            window_size=1,
            stop=token,
            sequential=sequential,
        )
        assert res.status is RunStatus.CANCELLED
        assert token.stopped is True
        assert observed_reason == ["done enough"]
        assert len(res.ok_values()) <= 2

    def test_async_unified_stop_state_for_all_early_ends(self) -> None:
        async def _run() -> None:
            # 1. max_errors
            t1 = StopToken()

            async def fail(x: int) -> int:
                raise ValueError("boom")

            r1 = await async_parallel_map(fail, range(10), max_errors=1, stop=t1)
            assert r1.status is RunStatus.ABORTED
            assert t1.stopped is True

            # 2. stop_on
            t2 = StopToken()

            async def auth_fail(x: int) -> int:
                raise _AuthError()

            r2 = await async_parallel_map(
                auth_fail, range(10), stop_on=(_AuthError,), stop=t2
            )
            assert r2.status is RunStatus.ABORTED
            assert t2.stopped is True

            # 3. timeout
            t3 = StopToken()
            clock = FakeClock()

            async def ok(x: int) -> int:
                return x

            r3 = await async_parallel_map(
                ok,
                range(10),
                concurrency=1,
                rate_limit=RateLimit(1, "second"),
                timeout=1.5,
                stop=t3,
                clock=clock,
            )
            assert r3.status is RunStatus.TIMED_OUT
            assert t3.stopped is True

            # 4. current_run().stop()
            t4 = StopToken()

            async def self_stop(x: int) -> int:
                ctx = current_run()
                assert ctx is not None
                if x == 0:
                    ctx.stop("enough")
                    assert ctx.stopped is True
                    assert ctx.stop_reason == "enough"
                return x

            r4 = await async_parallel_map(
                self_stop, range(10), concurrency=1, window_size=1, stop=t4
            )
            assert r4.status is RunStatus.CANCELLED
            assert t4.stopped is True

        asyncio.run(_run())


class TestColdReviewRegressions:
    """Regressions from cold adversarial review of PR #74."""

    @pytest.mark.parametrize("ordered", [False, True])
    def test_parallel_iter_never_drops_fatal_item_under_concurrency(
        self, ordered: bool
    ) -> None:
        gate = threading.Event()

        def work(x: int) -> int:
            if x == 1:
                gate.set()
                raise _AuthError(401)
            if x == 0:
                gate.wait(timeout=1.0)
            return x

        items = list(
            parallel_iter(
                work,
                range(20),
                workers=2,
                window_size=2,
                ordered=ordered,
                stop_on=(_AuthError,),
            )
        )
        assert any(isinstance(r.error, _AuthError) for r in items)

    @pytest.mark.parametrize("ordered", [False, True])
    def test_async_parallel_iter_never_drops_fatal_item_under_concurrency(
        self, ordered: bool
    ) -> None:
        async def _run() -> list[Any]:
            gate = asyncio.Event()

            async def work(x: int) -> int:
                if x == 1:
                    gate.set()
                    raise _AuthError(401)
                if x == 0:
                    await gate.wait()
                return x

            return [
                r
                async for r in async_parallel_iter(
                    work,
                    range(20),
                    concurrency=2,
                    window_size=2,
                    ordered=ordered,
                    stop_on=(_AuthError,),
                )
            ]

        items = asyncio.run(_run())
        assert any(isinstance(r.error, _AuthError) for r in items)

    @pytest.mark.parametrize("sequential", [False, True])
    def test_on_result_and_on_progress_receive_fatal_item_without_leaking_context(
        self, sequential: bool
    ) -> None:
        seen_results: list[Any] = []
        seen_progress: list[tuple[int, int]] = []
        leaks: list[str] = []

        def src() -> Any:
            for i in range(5):
                if current_run() is not None:
                    leaks.append("source")
                yield i

        def key_fn(x: int) -> str:
            if current_run() is not None:
                leaks.append("item_key")
            return f"k-{x}"

        def on_res(ir: Any) -> None:
            if current_run() is not None:
                leaks.append("on_result")
            seen_results.append(ir)

        def on_prog(done: int, total: int) -> None:
            if current_run() is not None:
                leaks.append("on_progress")
            seen_progress.append((done, total))

        def work(x: int) -> int:
            assert current_run() is not None
            if x == 0:
                raise _AuthError(401)
            return x

        res = parallel_map(
            work,
            src(),
            workers=1,
            window_size=1,
            item_key=key_fn,
            on_result=on_res,
            on_progress=on_prog,
            stop_on=(_AuthError,),
            sequential=sequential,
        )
        assert res.status is RunStatus.ABORTED
        assert leaks == []
        assert any(isinstance(r.error, _AuthError) for r in seen_results)
        assert len(seen_progress) >= 1

    def test_starmap_process_sequential_allows_lambda_stop_on(self) -> None:
        res = parallel_starmap(
            lambda a, b: a + b,
            [(1, 2), (3, 4)],
            executor="process",
            stop_on=lambda e: isinstance(e, _AuthError),
            sequential=True,
        )
        assert res.values() == [3, 7]

    @pytest.mark.parametrize("sequential", [True, False])
    def test_raising_stop_on_predicate_is_consistent_across_engines(
        self, sequential: bool
    ) -> None:
        def bad_pred(exc: Exception) -> bool:
            raise KeyError("bad predicate")

        def boom(x: int) -> int:
            raise ValueError("orig")

        res = parallel_map(boom, [1], stop_on=bad_pred, sequential=sequential)
        assert res.status is RunStatus.COMPLETED
        assert isinstance(res.failures()[0][1], KeyError)

        async def _async() -> Any:
            async def aboom(x: int) -> int:
                raise ValueError("orig")

            return await async_parallel_map(aboom, [1], stop_on=bad_pred)

        ares = asyncio.run(_async())
        assert ares.status is RunStatus.COMPLETED
        assert isinstance(ares.failures()[0][1], KeyError)

    def test_nested_parallel_map_isolates_current_run(self) -> None:
        outer_lim = Limiter(RateLimit(100))
        inner_lim = Limiter(RateLimit(200))

        def inner(x: int) -> int:
            ctx = current_run()
            assert ctx is not None and ctx.limiter is inner_lim
            return x * 2

        def outer(x: int) -> list[int]:
            ctx_before = current_run()
            assert ctx_before is not None and ctx_before.limiter is outer_lim
            vals = parallel_map(
                inner, [x, x + 1], rate_limit=inner_lim, sequential=True
            )
            ctx_after = current_run()
            assert ctx_after is ctx_before
            return vals.values()

        res = parallel_map(outer, [1, 10], rate_limit=outer_lim, sequential=True)
        assert res.values() == [[2, 4], [20, 22]]
        assert current_run() is None

    def test_current_run_wait_wakes_immediately_on_stop_during_long_pause(self) -> None:
        """Issue #90: ctx.wait() / ctx.wait_async() must wake immediately on stop."""
        lim = Limiter(RateLimit(100, "second"))
        tok = StopToken()
        out: dict[str, Any] = {}

        def task(i: int) -> int:
            ctx = current_run()
            assert ctx is not None and ctx.limiter is not None
            ctx.limiter.pause(5.0)
            threading.Timer(0.05, tok.stop).start()
            t0 = time.monotonic()
            granted = ctx.wait()
            out.update(
                waited=time.monotonic() - t0,
                granted=granted,
                stopped=ctx.stopped,
            )
            return i

        res = parallel_map(task, [0], workers=1, rate_limit=lim, stop=tok, drain=0.5)
        assert res.status is RunStatus.CANCELLED
        assert out["granted"] is False
        assert out["stopped"] is True
        assert out["waited"] < 0.5  # woke on stop, did NOT sleep 5.0s

        async def _async_case() -> None:
            alim = Limiter(RateLimit(100, "second"))
            atok = StopToken()
            aout: dict[str, Any] = {}

            async def atask(i: int) -> int:
                ctx = current_run()
                assert ctx is not None and ctx.limiter is not None
                ctx.limiter.pause(5.0)
                loop = asyncio.get_running_loop()
                loop.call_later(0.05, atok.stop)
                t0 = time.monotonic()
                granted = await ctx.wait_async()
                aout.update(
                    waited=time.monotonic() - t0,
                    granted=granted,
                    stopped=ctx.stopped,
                )
                return i

            ares = await async_parallel_map(
                atask, [0], concurrency=1, rate_limit=alim, stop=atok, drain=0.5
            )
            assert ares.status is RunStatus.CANCELLED
            assert aout["granted"] is False
            assert aout["stopped"] is True
            assert aout["waited"] < 0.5

        asyncio.run(_async_case())

    def test_run_context_wait_validates_timeout(self) -> None:
        tok = StopToken()
        ctx = RunContext(limiter=None, token=tok)
        for bad in (-1.0, float("nan"), float("inf"), True):
            with pytest.raises(ValueError, match="timeout"):
                ctx.wait(timeout=bad)
            with pytest.raises(ValueError, match="timeout"):
                asyncio.run(ctx.wait_async(timeout=bad))
        assert ctx.wait(timeout=0.0) is True
        assert asyncio.run(ctx.wait_async(timeout=0.0)) is True
        tok.stop()
        assert ctx.wait(timeout=0.0) is False
        assert asyncio.run(ctx.wait_async(timeout=0.0)) is False
