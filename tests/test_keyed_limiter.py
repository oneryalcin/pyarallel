"""Tests for KeyedLimiter (#59) and Bulkhead (#46)."""

from __future__ import annotations

import asyncio
import threading
import time
from collections import defaultdict
from typing import Any

import pytest

from pyarallel import (
    Bulkhead,
    KeyedLimiter,
    RateLimit,
    Retry,
    SqliteLimiterBackend,
    async_parallel,
    async_parallel_iter,
    async_parallel_map,
    parallel,
    parallel_iter,
    parallel_map,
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


class TestKeyedLimiterAcceptance:
    """Acceptance tests from issue #59."""

    def test_no_head_of_line_blocking_1000_A_then_10_B_sync(self) -> None:
        """2 hosts, 1000 items for A then 10 for B, per-key 1/s: B finishes early."""
        clock = FakeClock()
        limiter = KeyedLimiter(
            key=lambda item: item[0],
            rate=RateLimit(1, "second", burst=1),
            max_in_flight=1,
            clock=clock,
        )
        items = [("A", i) for i in range(1000)] + [("B", i) for i in range(10)]
        b_times: list[float] = []
        a_order: list[int] = []
        b_order: list[int] = []
        lock = threading.Lock()

        def fetch(item: tuple[str, int]) -> tuple[str, int]:
            host, idx = item
            t = clock.now()
            with lock:
                if host == "B":
                    b_times.append(t)
                    b_order.append(idx)
                else:
                    a_order.append(idx)
            return item

        result = parallel_map(
            fetch,
            items,
            workers=8,
            rate_limit=limiter,
            clock=clock,
            sequential=True,
        )
        assert result.ok
        assert len(b_times) == 10
        # B finishes around t=9..10s, NOT after A's 1000s!
        assert max(b_times) < 25.0
        # Per-key FIFO preserved
        assert a_order == list(range(1000))
        assert b_order == list(range(10))

    def test_no_head_of_line_blocking_1000_A_then_10_B_async(self) -> None:
        async def _run() -> tuple[list[float], list[int], list[int]]:
            clock = FakeClock()
            limiter = KeyedLimiter(
                key=lambda item: item[0],
                rate=RateLimit(1, "second", burst=1),
                max_in_flight=1,
                clock=clock,
            )
            items = [("A", i) for i in range(1000)] + [("B", i) for i in range(10)]
            b_times: list[float] = []
            a_order: list[int] = []
            b_order: list[int] = []

            async def fetch(item: tuple[str, int]) -> tuple[str, int]:
                host, idx = item
                if host == "B":
                    b_times.append(clock.now())
                    b_order.append(idx)
                else:
                    a_order.append(idx)
                return item

            result = await async_parallel_map(
                fetch,
                items,
                concurrency=8,
                rate_limit=limiter,
                clock=clock,
            )
            assert result.ok
            return b_times, a_order, b_order

        b_times, a_order, b_order = asyncio.run(_run())
        assert len(b_times) == 10
        assert max(b_times) < 25.0
        assert a_order == list(range(1000))
        assert b_order == list(range(10))

    def test_max_in_flight_per_key_enforced_under_concurrency(self) -> None:
        limiter = KeyedLimiter(key=lambda item: item[0], max_in_flight=1)
        active: dict[str, int] = defaultdict(int)
        peak: dict[str, int] = defaultdict(int)
        lock = threading.Lock()

        def work(item: tuple[str, int]) -> int:
            host, i = item
            with lock:
                active[host] += 1
                peak[host] = max(peak[host], active[host])
            time.sleep(0.01)
            with lock:
                active[host] -= 1
            return i

        items = [("A", i) for i in range(5)] + [("B", i) for i in range(5)]
        res = parallel_map(work, items, workers=10, rate_limit=limiter)
        assert res.ok
        assert peak["A"] == 1
        assert peak["B"] == 1
        assert limiter.in_flight("A") == 0
        assert limiter.in_flight("B") == 0

    def test_429_pause_on_key_A_does_not_pause_key_B(self) -> None:
        clock = FakeClock()
        limiter = KeyedLimiter(
            key=lambda item: item[0],
            rate=RateLimit(10, "second", burst=1),
            max_in_flight=1,
            clock=clock,
        )
        retry = Retry.for_http(
            on=(_FakeHttpError,),
            attempts=3,
            jitter=False,
            clock=clock,
        )
        a_attempts = 0
        b_times: list[float] = []

        def fetch(item: tuple[str, int]) -> tuple[str, int]:
            nonlocal a_attempts
            host, _idx = item
            if host == "A":
                a_attempts += 1
                if a_attempts == 1:
                    raise _FakeHttpError(429, retry_after="20")
            else:
                b_times.append(clock.now())
            return item

        items = [("A", 0), ("B", 0), ("B", 1), ("B", 2), ("A", 1)]
        res = parallel_map(
            fetch,
            items,
            workers=2,
            rate_limit=limiter,
            retry=retry,
            clock=clock,
            sequential=False,
        )
        assert res.ok
        # All B items ran cleanly without waiting 20s for A's Retry-After
        assert len(b_times) == 3
        assert clock.now() >= 20.0

    def test_memory_bounded_with_100k_distinct_keys(self) -> None:
        clock = FakeClock()
        limiter = KeyedLimiter(
            key=lambda i: f"host-{i}",
            rate=RateLimit(10, "second"),
            max_keys=100,
            clock=clock,
        )
        for i in range(100_000):
            admitted, _ = limiter._try_admit(f"host-{i}")
            assert admitted
            limiter._release(f"host-{i}")
            # Advance virtual time so older hosts finish refilling and become
            # genuinely idle (evicting active refill debt would break #88).
            clock.advance(0.01)
        assert len(limiter._keys) <= 100

    def test_live_set_rate_slows_specific_key_mid_run(self) -> None:
        clock = FakeClock()
        limiter = KeyedLimiter(
            key=lambda item: item[0],
            rate=RateLimit(10, "second", burst=1),
            clock=clock,
        )
        times: dict[str, list[float]] = defaultdict(list)

        def work(item: tuple[str, int]) -> tuple[str, int]:
            host, i = item
            times[host].append(clock.now())
            if host == "slow" and i == 0:
                # Mid-run: slow this key down to 1 request every 2 seconds
                limiter.set_rate("slow", RateLimit(0.5, "second", burst=1))
            return item

        items = [("slow", 0), ("slow", 1), ("slow", 2), ("fast", 0), ("fast", 1)]
        res = parallel_map(
            work, items, rate_limit=limiter, clock=clock, sequential=True
        )
        assert res.ok
        # Gap between slow[0] and slow[1] is 2.0s; slow[1] to slow[2] is 2.0s
        assert times["slow"][1] - times["slow"][0] == pytest.approx(2.0, abs=1e-6)
        assert times["slow"][2] - times["slow"][1] == pytest.approx(2.0, abs=1e-6)
        # Fast key unaffected (0.1s spacing)
        assert times["fast"][1] - times["fast"][0] == pytest.approx(0.1, abs=1e-6)

    def test_backend_delegates_per_key_spacing_while_in_flight_stays_local(
        self, tmp_path: Any
    ) -> None:
        db = tmp_path / "keyed_quota.db"
        with SqliteLimiterBackend(db) as backend:
            lim1 = KeyedLimiter(
                key=lambda x: x,
                rate=RateLimit(5, "second", burst=1),
                max_in_flight=1,
                backend=backend,
            )
            lim2 = KeyedLimiter(
                key=lambda x: x,
                rate=RateLimit(5, "second", burst=1),
                max_in_flight=1,
                backend=backend,
            )
            admitted1, _ = lim1._try_admit("net-a")
            assert admitted1
            lim1._release("net-a")
            # Second limiter sharing the backend sees net-a is paced
            admitted2, delay2 = lim2._try_admit("net-a")
            assert not admitted2
            assert delay2 > 0
            # Different key net-b is immediately admitted
            admitted_b, _ = lim2._try_admit("net-b")
            assert admitted_b
            lim2._release("net-b")

    def test_iter_checkpoint_and_decorators_with_keyed_limiter(
        self, tmp_path: Any
    ) -> None:
        ckpt = tmp_path / "keyed.ckpt"
        clock = FakeClock()
        limiter = KeyedLimiter(
            key=lambda x: x % 2,
            rate=RateLimit(2, "second", burst=1),
            clock=clock,
        )
        r1 = parallel_map(
            lambda x: x * 10,
            range(6),
            workers=2,
            rate_limit=limiter,
            checkpoint=ckpt,
            clock=clock,
        )
        assert r1.values() == [0, 10, 20, 30, 40, 50]

        streamed = list(
            parallel_iter(
                lambda x: x + 1,
                range(4),
                workers=2,
                rate_limit=limiter,
                clock=clock,
            )
        )
        assert sorted(r.value for r in streamed) == [1, 2, 3, 4]

        @parallel(workers=2, rate_limit=limiter, clock=clock)
        def inc(x: int) -> int:
            return x + 1

        assert inc.map([1, 2, 3]).values() == [2, 3, 4]

        async def _async_iter_and_dec() -> None:
            aclock = FakeClock()
            alim = KeyedLimiter(
                key=lambda x: x % 2,
                rate=RateLimit(2, "second", burst=1),
                clock=aclock,
            )

            @async_parallel(concurrency=2, rate_limit=alim, clock=aclock)
            async def ainc(x: int) -> int:
                return x + 1

            assert (await ainc.map([1, 2, 3])).values() == [2, 3, 4]
            ais = [
                r.value
                async for r in async_parallel_iter(
                    ainc, [1, 2, 3], concurrency=2, rate_limit=alim, clock=aclock
                )
            ]
            assert sorted(ais) == [2, 3, 4]

        asyncio.run(_async_iter_and_dec())


class TestBulkhead:
    """Issue #46: Bulkhead(n) as a thin wrapper over KeyedLimiter."""

    def test_bulkhead_caps_concurrency_across_two_concurrent_maps(self) -> None:
        bulkhead = Bulkhead(2)
        assert isinstance(bulkhead, KeyedLimiter)
        active = 0
        peak = 0
        lock = threading.Lock()

        def work(x: int) -> int:
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.02)
            with lock:
                active -= 1
            return x

        results: list[list[int]] = []

        def run_job(offset: int) -> None:
            r = parallel_map(
                work, range(offset, offset + 4), workers=4, rate_limit=bulkhead
            )
            results.append(r.values())

        t1 = threading.Thread(target=run_job, args=(0,))
        t2 = threading.Thread(target=run_job, args=(10,))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert peak <= 2
        assert sorted(v for r in results for v in r) == [0, 1, 2, 3, 10, 11, 12, 13]


class TestKeyedLimiterValidation:
    def test_validation_errors(self, tmp_path: Any) -> None:
        with pytest.raises(ValueError, match="rate="):
            KeyedLimiter(key=str)
        with pytest.raises(ValueError, match="max_in_flight"):
            KeyedLimiter(key=str, max_in_flight=0)
        with pytest.raises(ValueError, match="max_in_flight"):
            KeyedLimiter(key=str, max_in_flight=True)
        with pytest.raises(ValueError, match="max_keys"):
            KeyedLimiter(key=str, rate=1, max_keys=0)
        with pytest.raises(TypeError, match="Clock"):
            KeyedLimiter(key=str, rate=1, clock=object())  # type: ignore[arg-type]
        with (
            SqliteLimiterBackend(tmp_path / "b.db") as backend,
            pytest.raises(ValueError, match="shared backend"),
        ):
            KeyedLimiter(key=str, rate=1, backend=backend, clock=FakeClock())
        with pytest.raises(ValueError, match="executor='thread'"):
            parallel_map(
                lambda x: x,
                [1],
                executor="process",
                rate_limit=KeyedLimiter(key=str, rate=1),
            )


class TestKeyedLimiterColdReviewRegressions:
    """Regressions from cold adversarial review of PR #75."""

    def test_async_shared_bulkhead_does_not_deadlock_event_loop(self) -> None:
        async def _run() -> tuple[list[int], list[int], int]:
            bulkhead = Bulkhead(2)
            active = 0
            peak = 0

            async def work(x: int) -> int:
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.01)
                active -= 1
                return x

            r1, r2 = await asyncio.gather(
                async_parallel_map(work, [0, 1, 2], concurrency=4, rate_limit=bulkhead),
                async_parallel_map(
                    work, [10, 11, 12], concurrency=4, rate_limit=bulkhead
                ),
            )
            return r1.values(), r2.values(), peak

        v1, v2, peak = asyncio.run(_run())
        assert v1 == [0, 1, 2]
        assert v2 == [10, 11, 12]
        assert peak <= 2

    def test_sequential_shared_bulkhead_waits_without_pending_crash(self) -> None:
        bulkhead = Bulkhead(1)
        out: list[list[int]] = []

        def slow(x: int) -> int:
            time.sleep(0.02)
            return x

        def run_bg() -> None:
            r = parallel_map(slow, [1, 2], workers=2, rate_limit=bulkhead)
            out.append(r.values())

        t = threading.Thread(target=run_bg)
        t.start()
        r_seq = parallel_map(slow, [10, 11], rate_limit=bulkhead, sequential=True)
        t.join()
        assert r_seq.values() == [10, 11]
        assert out == [[1, 2]]
        assert bulkhead.in_flight("bulkhead") == 0

    def test_bulkhead_works_with_fake_clock(self) -> None:
        clock = FakeClock()
        bh = Bulkhead(2)
        res = parallel_map(lambda x: x * 2, [1, 2, 3], rate_limit=bh, clock=clock)
        assert res.values() == [2, 4, 6]

        async def _async() -> list[int]:
            async def dbl(x: int) -> int:
                return x * 2

            r = await async_parallel_map(dbl, [1, 2, 3], rate_limit=bh, clock=clock)
            return r.values()

        assert asyncio.run(_async()) == [2, 4, 6]

    def test_backend_keys_do_not_collide_across_types(self, tmp_path: Any) -> None:
        with SqliteLimiterBackend(tmp_path / "types.db") as backend:
            lim = KeyedLimiter(
                key=lambda x: x,
                rate=RateLimit(1, "second", burst=1),
                backend=backend,
            )
            # int 1, str "1", and bytes b"1" must have distinct backend quotas
            for k in (1, "1", b"1"):
                adm, _ = lim._try_admit(k)
                assert adm is True
                lim._release(k)

    def test_invalid_string_rate_rejected_with_type_error(self) -> None:
        with pytest.raises(TypeError, match="RateLimit"):
            KeyedLimiter(key=str, rate="10/s")  # type: ignore[arg-type]
        lim = KeyedLimiter(key=str, rate=1)
        with pytest.raises(TypeError, match="RateLimit"):
            lim.set_rate("a", "10/s")  # type: ignore[arg-type]

    def test_bulkhead_holds_reservation_until_cancelled_worker_finishes(self) -> None:
        """Early stop must hold Bulkhead slot while a sync worker still runs."""
        from pyarallel import RunStatus, StopToken

        bh = Bulkhead(1)
        started = threading.Event()
        release = threading.Event()
        active = 0
        peak = 0
        lock = threading.Lock()

        def blocker(x: int) -> int:
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            started.set()
            try:
                release.wait(timeout=2.0)
                return x
            finally:
                with lock:
                    active -= 1

        stop = StopToken()
        res_box: list[Any] = []
        t1 = threading.Thread(
            target=lambda: res_box.append(
                parallel_map(blocker, [1], workers=1, rate_limit=bh, stop=stop)
            )
        )
        t1.start()
        assert started.wait(timeout=2.0)
        stop.stop()
        t1.join(timeout=2.0)
        assert res_box and res_box[0].status is RunStatus.CANCELLED
        # Worker 1 is still blocked on `release`, so Bulkhead(1) must still be held.
        assert bh.in_flight("bulkhead") == 1

        second_started = threading.Event()

        def second_worker(x: int) -> int:
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            second_started.set()
            with lock:
                active -= 1
            return x * 10

        t2 = threading.Thread(
            target=lambda: parallel_map(second_worker, [2], workers=1, rate_limit=bh)
        )
        t2.start()
        assert not second_started.wait(timeout=0.05)
        release.set()
        t2.join(timeout=2.0)
        assert second_started.is_set()
        assert peak == 1
        assert bh.in_flight("bulkhead") == 0

    def test_streaming_bulkhead_holds_reservation_after_early_close(self) -> None:
        """Closing parallel_iter early must hold Bulkhead slot until worker finishes."""
        bh = Bulkhead(2)
        started = threading.Event()
        release = threading.Event()

        def work(x: int) -> int:
            if x == 1:
                started.set()
                release.wait(timeout=2.0)
            return x

        it = parallel_iter(work, [0, 1], workers=2, window_size=2, rate_limit=bh)
        first = next(it)
        assert first.value == 0
        assert started.wait(timeout=2.0)
        it.close()
        # Item 1 is still blocked on `release`, so its slot must still be held.
        assert bh.in_flight("bulkhead") == 1
        release.set()
        deadline = time.monotonic() + 2.0
        while bh.in_flight("bulkhead") != 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert bh.in_flight("bulkhead") == 0

    def test_breaker_skip_callback_error_does_not_double_release_bulkhead(
        self,
    ) -> None:
        """A raising on_result on a breaker skip must not double-release a slot."""
        from pyarallel import KeyedBreaker

        bh = Bulkhead(2)
        breaker = KeyedBreaker(
            key=lambda x: "hot" if x == 1 else "ok",
            trip_on=lambda exc: isinstance(exc, RuntimeError),
            threshold=1,
            cooldown=60.0,
        )
        # Trip the "hot" key before the run starts.
        breaker._on_exception("hot", RuntimeError("trip"), is_probe=False)

        started = threading.Event()
        release = threading.Event()

        def work(x: int) -> int:
            started.set()
            release.wait(timeout=2.0)
            return x

        def bad_on_result(r: Any) -> None:
            if not r.ok:
                raise KeyError("callback boom")

        # Sync: item 0 holds 1 slot, item 1 is skipped by breaker and raises.
        with pytest.raises(KeyError, match="callback boom"):
            parallel_map(
                work,
                [0, 1],
                workers=2,
                window_size=2,
                rate_limit=bh,
                breaker=breaker,
                on_result=bad_on_result,
            )
        assert started.wait(timeout=2.0)
        # Item 0 is still running — bulkhead must still hold 1 reservation, not 0!
        assert bh.in_flight("bulkhead") == 1
        release.set()
        deadline = time.monotonic() + 2.0
        while bh.in_flight("bulkhead") != 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert bh.in_flight("bulkhead") == 0

        # Async mirror: same invariant when on_result raises on a breaker skip.
        async def _async_case() -> None:
            abh = Bulkhead(2)
            astarted = asyncio.Event()
            arelease = asyncio.Event()

            async def awork(x: int) -> int:
                astarted.set()
                await arelease.wait()
                return x

            with pytest.raises(KeyError, match="callback boom"):
                await async_parallel_map(
                    awork,
                    [0, 1],
                    concurrency=2,
                    window_size=2,
                    rate_limit=abh,
                    breaker=breaker,
                    on_result=bad_on_result,
                )
            assert abh.in_flight("bulkhead") == 0

        asyncio.run(_async_case())

    def test_async_bulkhead_holds_reservation_during_cancellation_cleanup(
        self,
    ) -> None:
        """Async cleanup must cancel & await tasks before releasing Bulkhead."""
        from pyarallel import RunStatus, StopToken

        async def _run() -> None:
            bh = Bulkhead(1)
            started = asyncio.Event()
            cleanup_started = asyncio.Event()
            cleanup_done = asyncio.Event()
            observed_in_flight: list[int] = []

            async def work(x: int) -> int:
                started.set()
                try:
                    await asyncio.sleep(10.0)
                    return x
                except asyncio.CancelledError:
                    cleanup_started.set()
                    await asyncio.sleep(0.03)
                    observed_in_flight.append(bh.in_flight("bulkhead"))
                    cleanup_done.set()
                    raise

            stop = StopToken()
            task = asyncio.create_task(
                async_parallel_map(work, [1], concurrency=1, rate_limit=bh, stop=stop)
            )
            await started.wait()
            stop.stop()
            res = await task
            assert res.status is RunStatus.CANCELLED
            assert cleanup_done.is_set()
            assert observed_in_flight == [1]
            assert bh.in_flight("bulkhead") == 0

        asyncio.run(_run())

    def test_async_backend_admit_cancellation_rolls_back_reservation(self) -> None:
        """Cancelling _try_admit_async mid-backend I/O must roll back the grant."""
        entered = threading.Event()
        unblock = threading.Event()

        class BlockingBackend:
            def acquire(self, key: str, spec: RateLimit) -> float:
                entered.set()
                unblock.wait(timeout=2.0)
                return 0.0

            def pause(self, key: str, seconds: float) -> None:
                pass

        lim = KeyedLimiter(
            key=lambda x: x,
            rate=RateLimit(10, "second", burst=2),
            max_in_flight=1,
            backend=BlockingBackend(),
        )

        async def _run() -> None:
            admit_task = asyncio.create_task(lim._try_admit_async("k"))
            await asyncio.to_thread(entered.wait, 2.0)
            admit_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await admit_task
            unblock.set()
            # Wait for the rollback done_callback to release the reservation.
            await lim._wait_for_release_async(2.0)
            assert lim.in_flight("k") == 0

        asyncio.run(_run())

    def test_eviction_does_not_reset_active_per_key_pacing(self) -> None:
        """Issue #88: keys with refill debt must not be evicted and reset."""
        clock = FakeClock()
        seen: list[tuple[str, float]] = []
        lim = KeyedLimiter(
            key=lambda it: it[0],
            rate=RateLimit(1, "second"),
            max_keys=2,
            clock=clock,
        )
        items = [(h, i) for i in range(4) for h in "abc"]
        parallel_map(
            lambda it: seen.append((it[0], clock.now())),
            items,
            workers=1,
            rate_limit=lim,
            clock=clock,
        )
        by_host = {h: [t for k, t in seen if k == h] for h in "abc"}
        for h in "abc":
            assert len(by_host[h]) == 4, f"{h}: {by_host[h]}"
            # Each host must be spaced >= 1.0s apart across all 4 calls.
            gaps = [b - a for a, b in zip(by_host[h], by_host[h][1:], strict=False)]
            assert all(g >= 0.99 for g in gaps), f"{h}: {by_host[h]}"

    def test_paused_keys_at_head_do_not_starve_idle_eviction(self) -> None:
        """Second-chance rotation evicts idle keys behind >= 8 paused keys."""
        clock = FakeClock()
        lim = KeyedLimiter(
            key=lambda x: x,
            rate=RateLimit(100, "second"),
            max_keys=8,
            clock=clock,
        )
        for i in range(8):
            lim.pause(f"paused-{i}", 60.0)
        for j in range(128):
            adm, _ = lim._try_admit(f"idle-{j}")
            assert adm
            lim._release(f"idle-{j}")
            clock.advance(0.05)  # refill debt clears -> eligible for eviction
        # 8 paused keys + at most a small bounded number of active keys (not 136!).
        assert len(lim._keys) <= 16
        # After pauses expire, cache drains back to max_keys on next access.
        clock.advance(70.0)
        lim._try_admit("paused-0")
        lim._release("paused-0")
        assert len(lim._keys) <= 8

    def test_set_rate_override_survives_idle_key_eviction(self) -> None:
        """Issue #89: set_rate overrides are configuration, not LRU cache."""
        clock = FakeClock()
        times: list[tuple[str, float]] = []
        lim = KeyedLimiter(
            key=lambda it: it[0],
            rate=RateLimit(100, "second"),
            max_keys=2,
            clock=clock,
        )
        lim.set_rate("slow", RateLimit(1, "minute"))
        items = [
            ("slow", 0),
            ("x", 0),
            ("y", 0),
            ("slow", 1),
            ("x", 1),
            ("y", 1),
            ("slow", 2),
        ]
        parallel_map(
            lambda it: times.append((it[0], clock.now())),
            items,
            workers=1,
            rate_limit=lim,
            clock=clock,
        )
        slow_ts = [t for k, t in times if k == "slow"]
        assert slow_ts == [0.0, 60.0, 120.0]

        # Even after advancing past refill debt so "slow" CAN be evicted, the
        # override must still apply when "slow" returns.
        clock.advance(120.0)
        lim._try_admit("z1")
        lim._release("z1")
        lim._try_admit("z2")
        lim._release("z2")
        # Now "slow" was evicted from _keys, yet its override still holds.
        assert "slow" not in lim._keys
        adm1, _ = lim._try_admit("slow")
        assert adm1 is True
        lim._release("slow")
        adm2, delay = lim._try_admit("slow")
        assert adm2 is False
        assert delay >= 59.9

    def test_parallel_iter_releases_bulkhead_on_failed_submit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pyarallel import _sync_stream

        bh = Bulkhead(1)

        def fail_submit(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("submit boom")

        monkeypatch.setattr(_sync_stream, "_submit_task", fail_submit)
        with pytest.raises(RuntimeError, match="submit boom"):
            list(parallel_iter(lambda x: x, [1], workers=1, rate_limit=bh))
        assert bh.in_flight("bulkhead") == 0
