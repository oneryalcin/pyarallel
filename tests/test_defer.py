"""Tests for Defer, Deferred, Starved, and ParallelResult.deferred() (#62)."""

from __future__ import annotations

import asyncio
import math
from typing import Any

import pytest

from pyarallel import (
    Defer,
    Deferred,
    KeyedLimiter,
    RateLimit,
    Retry,
    RunStatus,
    Starved,
    StopToken,
    async_parallel_iter,
    async_parallel_map,
    parallel_iter,
    parallel_map,
)
from pyarallel.testing import FakeClock


class TestDeferAcceptance:
    """Acceptance tests from issue #62."""

    @pytest.mark.parametrize("sequential", [True, False])
    def test_item_deferred_3_times_then_succeeds_with_attempts_1(
        self, sequential: bool
    ) -> None:
        """Deferred 3 times -> succeeds with attempts == 1; other items progress."""
        clock = FakeClock()
        defer_seen = 0
        other_ran_before_finish: list[int] = []

        def helper_check(item: int) -> None:
            nonlocal defer_seen
            if item == 0 and defer_seen < 3:
                defer_seen += 1
                raise Defer(until=clock.now() + 5.0, reason="cooldown")

        def work(item: int) -> int:
            helper_check(item)
            if item > 0 and defer_seen < 3:
                other_ran_before_finish.append(item)
            return item * 10

        result = parallel_map(
            work,
            [0, 1, 2],
            workers=2,
            retry=Retry(attempts=5, backoff=0, jitter=False),
            clock=clock,
            sequential=sequential,
        )

        assert result.ok
        assert result.values() == [0, 10, 20]
        assert defer_seen == 3
        # Deferral never spent a retry attempt
        assert result.item_results()[0].attempts == 1
        assert clock.now() >= 15.0
        # Other items progressed while item 0 was deferred
        assert len(other_ran_before_finish) >= 1

    def test_async_item_deferred_3_times_then_succeeds_with_attempts_1(self) -> None:
        async def _run() -> tuple[list[int], int, float, list[int]]:
            clock = FakeClock()
            defer_seen = 0
            progressed: list[int] = []

            async def work(item: int) -> int:
                nonlocal defer_seen
                if item == 0 and defer_seen < 3:
                    defer_seen += 1
                    raise Defer(until=clock.now() + 5.0, reason="cooldown")
                if item > 0 and defer_seen < 3:
                    progressed.append(item)
                return item * 10

            result = await async_parallel_map(
                work,
                [0, 1, 2],
                concurrency=2,
                retry=Retry(attempts=5, backoff=0, jitter=False),
                clock=clock,
            )
            assert result.ok
            return (
                result.values(),
                result.item_results()[0].attempts,
                clock.now(),
                progressed,
            )

        vals, attempts0, now, progressed = asyncio.run(_run())
        assert vals == [0, 10, 20]
        assert attempts0 == 1
        assert now >= 15.0
        assert len(progressed) >= 1

    @pytest.mark.parametrize("sequential", [True, False])
    def test_max_deferrals_exceeded_turns_into_starved(self, sequential: bool) -> None:
        clock = FakeClock()

        def always_defer(item: int) -> int:
            raise Defer(until=clock.now() + 1.0, reason="never-ready")

        result = parallel_map(
            always_defer,
            [0],
            max_deferrals=3,
            clock=clock,
            sequential=sequential,
        )

        assert result.status is RunStatus.COMPLETED
        assert not result.ok
        assert len(result.failures()) == 1
        idx, err = result.failures()[0]
        assert idx == 0
        assert isinstance(err, Starved)
        assert isinstance(err, RuntimeError)
        assert err.deferrals == 4
        assert err.reason == "never-ready"

    def test_async_max_deferrals_exceeded_turns_into_starved(self) -> None:
        async def _run() -> Exception:
            clock = FakeClock()

            async def always_defer(item: int) -> int:
                raise Defer(until=clock.now() + 1.0, reason="never-ready")

            res = await async_parallel_map(
                always_defer, [0], concurrency=1, max_deferrals=3, clock=clock
            )
            assert res.status is RunStatus.COMPLETED
            return res.failures()[0][1]

        err = asyncio.run(_run())
        assert isinstance(err, Starved)
        assert err.deferrals == 4
        assert err.reason == "never-ready"

    @pytest.mark.parametrize("sequential", [True, False])
    def test_timeout_with_deferred_items_reports_deferred_and_resume_reruns(
        self, sequential: bool, tmp_path: Any
    ) -> None:
        ckpt = tmp_path / "defer.ckpt"
        clock = FakeClock()
        state = {"defer": True}
        calls: list[int] = []

        def work(item: int) -> int:
            calls.append(item)
            if item == 0 and state["defer"]:
                raise Defer(until=clock.now() + 100.0, reason="origin_cooldown")
            return item * 10

        r1 = parallel_map(
            work,
            [0, 1],
            workers=2,
            timeout=10.0,
            checkpoint=ckpt,
            clock=clock,
            sequential=sequential,
        )
        assert r1.status is RunStatus.TIMED_OUT
        assert r1.ok_values() == [10]
        deferred_list = r1.deferred()
        assert len(deferred_list) == 1
        d_idx, d_err = deferred_list[0]
        assert d_idx == 0
        assert isinstance(d_err, Deferred)
        assert isinstance(d_err, RuntimeError)
        assert d_err.until == 100.0
        assert d_err.reason == "origin_cooldown"

        # Resume: item 1 comes from checkpoint, item 0 re-runs and succeeds!
        state["defer"] = False
        calls.clear()
        r2 = parallel_map(
            work,
            [0, 1],
            workers=2,
            checkpoint=ckpt,
            clock=clock,
            sequential=sequential,
        )
        assert r2.ok
        assert r2.values() == [0, 10]
        assert calls == [0]

    def test_async_timeout_with_deferred_items_reports_deferred(
        self, tmp_path: Any
    ) -> None:
        async def _run() -> None:
            ckpt = tmp_path / "adefer.ckpt"
            clock = FakeClock()
            state = {"defer": True}
            calls: list[int] = []

            async def work(item: int) -> int:
                calls.append(item)
                if item == 0 and state["defer"]:
                    raise Defer(until=clock.now() + 100.0, reason="origin_cooldown")
                return item * 10

            r1 = await async_parallel_map(
                work,
                [0, 1],
                concurrency=2,
                timeout=10.0,
                checkpoint=ckpt,
                clock=clock,
            )
            assert r1.status is RunStatus.TIMED_OUT
            assert r1.ok_values() == [10]
            deferred_list = r1.deferred()
            assert len(deferred_list) == 1
            assert deferred_list[0][0] == 0
            assert isinstance(deferred_list[0][1], Deferred)
            assert deferred_list[0][1].reason == "origin_cooldown"

            state["defer"] = False
            calls.clear()
            r2 = await async_parallel_map(
                work, [0, 1], concurrency=2, checkpoint=ckpt, clock=clock
            )
            assert r2.values() == [0, 10]
            assert calls == [0]

        asyncio.run(_run())

    def test_defer_in_streaming_iter_and_combined_with_keyed_limiter(self) -> None:
        clock = FakeClock()
        limiter = KeyedLimiter(
            key=lambda x: x % 2,
            rate=RateLimit(1, "second", burst=1),
            clock=clock,
        )
        seen: dict[int, int] = {}

        def work(item: int) -> int:
            seen[item] = seen.get(item, 0) + 1
            if item == 0 and seen[item] == 1:
                raise Defer(until=clock.now() + 3.0, reason="wait")
            return item * 10

        out = list(
            parallel_iter(
                work,
                [0, 1, 2],
                workers=2,
                rate_limit=limiter,
                clock=clock,
            )
        )
        assert sorted(r.value for r in out) == [0, 10, 20]

        async def _async_stream() -> list[int]:
            aclock = FakeClock()
            alim = KeyedLimiter(
                key=lambda x: x % 2,
                rate=RateLimit(1, "second", burst=1),
                clock=aclock,
            )
            aseen: dict[int, int] = {}

            async def awork(item: int) -> int:
                aseen[item] = aseen.get(item, 0) + 1
                if item == 0 and aseen[item] == 1:
                    raise Defer(until=aclock.now() + 3.0, reason="wait")
                return item * 10

            return sorted(
                [
                    r.value
                    async for r in async_parallel_iter(
                        awork, [0, 1, 2], concurrency=2, rate_limit=alim, clock=aclock
                    )
                ]
            )

        assert asyncio.run(_async_stream()) == [0, 10, 20]

    def test_stop_token_with_deferred_item_reports_deferred(self) -> None:
        clock = FakeClock()
        token = StopToken()

        def work(item: int) -> int:
            if item == 0:
                raise Defer(until=clock.now() + 50.0, reason="waiting")
            token.stop()
            return item

        res = parallel_map(work, [0, 1], stop=token, clock=clock, sequential=True)
        assert res.status is RunStatus.CANCELLED
        assert len(res.deferred()) == 1
        assert res.deferred()[0][0] == 0

    @pytest.mark.parametrize("bad_until", [True, False, math.nan, math.inf, -math.inf])
    def test_defer_rejects_invalid_until(self, bad_until: Any) -> None:
        with pytest.raises(ValueError, match="finite"):
            Defer(until=bad_until)

    @pytest.mark.parametrize("bad_max", [-1, True, False, 1.5])
    def test_max_deferrals_validation(self, bad_max: Any) -> None:
        with pytest.raises(ValueError, match="max_deferrals"):
            parallel_map(lambda x: x, [1], max_deferrals=bad_max, sequential=True)


class TestDeferColdReviewRegressions:
    """Regressions from cold adversarial review of PR #75."""

    def test_ordered_parallel_iter_with_defer_does_not_deadlock(self) -> None:
        clock = FakeClock()
        deferred_once = False

        def work(item: int) -> int:
            nonlocal deferred_once
            if item == 0 and not deferred_once:
                deferred_once = True
                raise Defer(until=clock.now() + 2.0, reason="wait")
            return item * 10

        out = list(
            parallel_iter(
                work,
                [0, 1, 2, 3],
                workers=2,
                window_size=2,
                ordered=True,
                clock=clock,
            )
        )
        assert [r.value for r in out] == [0, 10, 20, 30]

    def test_ordered_async_parallel_iter_with_defer_does_not_deadlock(self) -> None:
        async def _run() -> list[int]:
            clock = FakeClock()
            deferred_once = False

            async def work(item: int) -> int:
                nonlocal deferred_once
                if item == 0 and not deferred_once:
                    deferred_once = True
                    raise Defer(until=clock.now() + 2.0, reason="wait")
                return item * 10

            return [
                r.value
                async for r in async_parallel_iter(
                    work,
                    [0, 1, 2, 3],
                    concurrency=2,
                    window_size=2,
                    ordered=True,
                    clock=clock,
                )
            ]

        assert asyncio.run(_run()) == [0, 10, 20, 30]

    def test_ordered_iter_max_errors_with_deferred_item_terminates(self) -> None:
        clock = FakeClock()

        def work(item: int) -> int:
            if item == 0:
                raise Defer(until=clock.now() + 100.0, reason="slow")
            raise ValueError("boom")

        out = list(
            parallel_iter(
                work,
                [0, 1, 2],
                workers=2,
                window_size=2,
                ordered=True,
                max_errors=1,
                clock=clock,
            )
        )
        # Terminates cleanly without hanging on deferred item 0
        assert len(out) <= 2

        async def _async() -> list[Any]:
            aclock = FakeClock()

            async def awork(item: int) -> int:
                if item == 0:
                    raise Defer(until=aclock.now() + 100.0, reason="slow")
                raise ValueError("boom")

            return [
                r
                async for r in async_parallel_iter(
                    awork,
                    [0, 1, 2],
                    concurrency=2,
                    window_size=2,
                    ordered=True,
                    max_errors=1,
                    clock=aclock,
                )
            ]

        aout = asyncio.run(_async())
        assert len(aout) <= 2

    def test_deferrals_bound_unbounded_generator_without_stalling_runnable(
        self,
    ) -> None:
        """Issue #91 + bounded memory: deferrals use a separate max_deferred cap."""
        # 1. Runnable items (4..23) must NOT stall behind 4 deferred items (workers=2).
        clock = FakeClock()
        seen: dict[int, int] = {}
        done_at: dict[int, float] = {}

        def work_mixed(i: int) -> int:
            seen[i] = seen.get(i, 0) + 1
            if i < 4 and seen[i] == 1:
                raise Defer.after(2.0, reason="later", clock=clock)
            done_at[i] = clock.now()
            return i

        res = parallel_map(work_mixed, range(24), workers=2, clock=clock)
        assert res.values() == list(range(24))
        assert max(done_at[i] for i in range(4, 24)) < 0.5

        # 2. Unbounded 500-item generator stays bounded to max_deferred.
        pulled = 0
        seen_stream: set[int] = set()
        sclock = FakeClock()

        def gen():
            nonlocal pulled
            for i in range(500):
                pulled += 1
                yield i

        def work_all_defer(item: int) -> int:
            if item not in seen_stream:
                seen_stream.add(item)
                raise Defer.after(1.0, reason="wait", clock=sclock)
            return item

        it = parallel_iter(
            work_all_defer, gen(), workers=1, window_size=1, clock=sclock
        )
        first = next(it)
        assert first.value == 0
        assert pulled <= 70  # bounded by max_deferred (64), far below 500
        it.close()

        async def _async_stream() -> None:
            aclock = FakeClock()
            apull = 0
            aseen: set[int] = set()

            def agen():
                nonlocal apull
                for i in range(500):
                    apull += 1
                    yield i

            async def awork(item: int) -> int:
                if item not in aseen:
                    aseen.add(item)
                    raise Defer.after(1.0, reason="wait", clock=aclock)
                return item

            ait = async_parallel_iter(
                awork, agen(), concurrency=1, window_size=1, clock=aclock
            )
            first_a = await anext(ait)
            assert first_a.value == 0
            assert apull <= 70
            await ait.aclose()

        asyncio.run(_async_stream())

    def test_defer_preserves_cumulative_attempts_across_retries(self) -> None:
        """Issue #93.3: attempts before Defer carry into ItemResult.attempts."""
        clock = FakeClock()
        calls = 0

        def work(x: int) -> int:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ConnectionError("transient")
            if calls == 2:
                raise Defer.after(1.0, reason="wait", clock=clock)
            return x * 10

        res = parallel_map(
            work,
            [7],
            retry=Retry(attempts=3, backoff=0, jitter=False, clock=clock),
            clock=clock,
            sequential=True,
        )
        assert res.values() == [70]
        # 1 failed ConnectionError + 1 successful call after Defer = 2 attempts.
        assert res.item_results()[0].attempts == 2

    def test_defer_after_validation(self) -> None:
        clock = FakeClock(start=10.0)
        sig = Defer.after(5.0, reason="cool", clock=clock)
        assert sig.until == 15.0
        assert sig.reason == "cool"
        with pytest.raises(ValueError, match="seconds"):
            Defer.after(-1.0)
        with pytest.raises(ValueError, match="seconds"):
            Defer.after(float("nan"))

    def test_defer_cumulative_attempts_on_timeout_and_streaming(self) -> None:
        """Timed-out deferred items and streaming runs preserve prior retry attempts."""
        clock = FakeClock()
        calls = 0

        def fail_then_defer_long(x: int) -> int:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ConnectionError("transient")
            raise Defer.after(100.0, reason="far", clock=clock)

        res = parallel_map(
            fail_then_defer_long,
            [1],
            retry=Retry(attempts=3, backoff=0, jitter=False, clock=clock),
            timeout=1.0,
            clock=clock,
            sequential=True,
        )
        assert res.status is RunStatus.TIMED_OUT
        assert len(res.deferred()) == 1
        assert res.item_results()[0].attempts == 1

        # Streaming sync & async also preserve cumulative attempts across Defer.
        sclock = FakeClock()
        scalls = 0

        def swork(x: int) -> int:
            nonlocal scalls
            scalls += 1
            if scalls == 1:
                raise ConnectionError("transient")
            if scalls == 2:
                raise Defer.after(1.0, reason="wait", clock=sclock)
            return x * 2

        sitems = list(
            parallel_iter(
                swork,
                [5],
                workers=1,
                retry=Retry(attempts=3, backoff=0, jitter=False, clock=sclock),
                clock=sclock,
            )
        )
        assert len(sitems) == 1
        assert sitems[0].value == 10
        assert sitems[0].attempts == 2

        async def _async_stream() -> None:
            aclock = FakeClock()
            acalls = 0

            async def awork(x: int) -> int:
                nonlocal acalls
                acalls += 1
                if acalls == 1:
                    raise ConnectionError("transient")
                if acalls == 2:
                    raise Defer.after(1.0, reason="wait", clock=aclock)
                return x * 3

            aitems = [
                r
                async for r in async_parallel_iter(
                    awork,
                    [5],
                    concurrency=1,
                    retry=Retry(attempts=3, backoff=0, jitter=False, clock=aclock),
                    clock=aclock,
                )
            ]
            assert len(aitems) == 1
            assert aitems[0].value == 15
            assert aitems[0].attempts == 2

        asyncio.run(_async_stream())

    def test_sequential_iter_starved_does_not_double_count_attempts(self) -> None:
        """Sequential streaming must count prior attempts once when Starved."""
        clock = FakeClock()
        calls = 0

        def work(x: int) -> int:
            nonlocal calls
            calls += 1
            if calls % 2 == 1:
                raise ConnectionError("transient")
            raise Defer.after(1.0, reason="still busy", clock=clock)

        items = list(
            parallel_iter(
                work,
                [1],
                retry=Retry(attempts=3, backoff=0, jitter=False, clock=clock),
                clock=clock,
                max_deferrals=1,
                sequential=True,
            )
        )
        assert len(items) == 1
        assert isinstance(items[0].error, Starved)
        # 2 transient failures interleaved with 2 deferrals -> 2 attempts, not 4.
        assert items[0].attempts == 2
