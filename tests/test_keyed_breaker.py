"""Tests for KeyedBreaker and Skipped outcomes (#61)."""

from __future__ import annotations

import asyncio
import threading
import time
from collections import Counter
from typing import Any

import pytest

from pyarallel import (
    KeyedBreaker,
    Retry,
    RunStatus,
    Skipped,
    async_parallel,
    async_parallel_map,
    async_parallel_starmap,
    parallel,
    parallel_map,
    parallel_starmap,
)
from pyarallel.testing import FakeClock


class _RefusedError(Exception):
    pass


class TestKeyedBreaker:
    @pytest.mark.parametrize("sequential", [True, False])
    def test_refusing_host_trips_and_skips_while_other_hosts_complete(
        self, sequential: bool
    ) -> None:
        calls: Counter[str] = Counter()
        items = [
            ("b", 0),
            ("b", 1),
            ("a", 0),
            ("b", 2),
            ("c", 0),
            ("b", 3),
            ("a", 1),
            ("c", 1),
            ("b", 4),
        ]

        def fetch(pair: tuple[str, int]) -> str:
            host, idx = pair
            calls[host] += 1
            if host == "b":
                raise _RefusedError(f"403 from {host}")
            return f"{host}:{idx}"

        breaker = KeyedBreaker(
            key=lambda pair: pair[0],
            trip_on=lambda exc: isinstance(exc, _RefusedError),
            threshold=2,
            within=600.0,
            cooldown=3600.0,
        )
        res = parallel_map(
            fetch,
            items,
            workers=1,
            window_size=1,
            sequential=sequential,
            breaker=breaker,
            retry=Retry(attempts=5, backoff=0, jitter=False, on=(Exception,)),
        )

        assert res.status is RunStatus.COMPLETED
        assert calls["a"] == 2
        assert calls["c"] == 2
        assert calls["b"] == 2  # threshold=2, never retried, remaining 3 skipped
        assert res.ok_values() == ["a:0", "c:0", "a:1", "c:1"]
        skipped = [e for _, e in res.failures() if isinstance(e, Skipped)]
        assert len(skipped) == 3
        assert all(e.key == "b" and e.reason == "breaker:b" for e in skipped)
        assert breaker.is_open("b")
        assert not breaker.is_open("a")

    def test_refusal_is_never_retried_even_with_catch_all_retry(self) -> None:
        attempts_seen = 0

        def fetch(host: str) -> str:
            nonlocal attempts_seen
            attempts_seen += 1
            raise _RefusedError("WAF 403")

        breaker = KeyedBreaker(
            key=lambda host: host,
            trip_on=lambda exc: isinstance(exc, _RefusedError),
            threshold=1,
        )
        res = parallel_map(
            fetch,
            ["bad.example", "bad.example"],
            sequential=True,
            breaker=breaker,
            retry=Retry(attempts=5, backoff=0, jitter=False, on=(Exception,)),
        )

        assert attempts_seen == 1
        irs = res.item_results()
        assert irs[0].attempts == 1
        assert isinstance(irs[0].error, _RefusedError)
        assert irs[1].attempts == 0
        assert isinstance(irs[1].error, Skipped)

    def test_half_open_probe_with_fake_clock_closes_or_reopens(self) -> None:
        clock = FakeClock(start=1000.0)
        breaker = KeyedBreaker(
            key=lambda host: host,
            trip_on=lambda exc: isinstance(exc, _RefusedError),
            clock=clock,
            threshold=2,
            within=60.0,
            cooldown=300.0,
        )

        # Two refusals within 60s trip the key.
        assert breaker._admit("h") == (True, False)
        assert breaker._on_exception("h", _RefusedError(), is_probe=False)
        assert not breaker.is_open("h")

        clock.advance(10.0)
        assert breaker._admit("h") == (True, False)
        assert breaker._on_exception("h", _RefusedError(), is_probe=False)
        assert breaker.is_open("h")
        assert breaker._admit("h") == (False, False)

        # Advance past cooldown -> half-open admits exactly ONE probe.
        clock.advance(300.0)
        assert breaker._admit("h") == (True, True)
        assert breaker._admit("h") == (False, False)  # concurrent item skipped

        # Probe fails with refusal -> re-opens for another 300s.
        assert breaker._on_exception("h", _RefusedError(), is_probe=True)
        assert breaker.is_open("h")
        assert breaker._admit("h") == (False, False)

        # Advance past second cooldown -> probe succeeds -> closes breaker.
        clock.advance(300.0)
        assert breaker._admit("h") == (True, True)
        breaker._on_success("h", is_probe=True)
        assert not breaker.is_open("h")
        assert breaker._admit("h") == (True, False)

    def test_skipped_items_do_not_trigger_max_errors_abort(self) -> None:
        def fetch(host: str) -> str:
            if host == "bad":
                raise _RefusedError("403")
            return host

        breaker = KeyedBreaker(
            key=lambda host: host,
            trip_on=lambda exc: isinstance(exc, _RefusedError),
            threshold=1,
        )
        res = parallel_map(
            fetch,
            ["bad", "bad", "bad", "bad", "good"],
            sequential=True,
            breaker=breaker,
            max_errors=2,
        )
        assert res.status is RunStatus.COMPLETED
        assert res.ok_values() == ["good"]
        assert sum(isinstance(e, Skipped) for _, e in res.failures()) == 3

    async def test_async_parallel_map_with_keyed_breaker(self) -> None:
        calls: Counter[str] = Counter()

        async def fetch(host: str) -> str:
            calls[host] += 1
            if host == "b":
                raise _RefusedError("403")
            return f"ok:{host}"

        breaker = KeyedBreaker(
            key=lambda host: host,
            trip_on=lambda exc: isinstance(exc, _RefusedError),
            threshold=2,
            cooldown=None,
        )
        res = await async_parallel_map(
            fetch,
            ["b", "b", "b", "b", "a", "c"],
            concurrency=1,
            window_size=1,
            breaker=breaker,
            retry=Retry(attempts=4, backoff=0, jitter=False, on=(Exception,)),
        )
        assert res.status is RunStatus.COMPLETED
        assert calls == {"b": 2, "a": 1, "c": 1}
        assert res.ok_values() == ["ok:a", "ok:c"]
        assert sum(isinstance(e, Skipped) for _, e in res.failures()) == 2

    def test_skipped_items_are_not_checkpointed_and_run_after_reset(
        self, tmp_path
    ) -> None:
        ckpt = tmp_path / "breaker.ckpt"
        state = {"refuse": True}

        def fetch(item: str) -> str:
            if state["refuse"] and item.startswith("b"):
                raise _RefusedError("403")
            return item.upper()

        breaker = KeyedBreaker(
            key=lambda s: s[0],
            trip_on=lambda exc: isinstance(exc, _RefusedError),
            threshold=1,
        )
        r1 = parallel_map(
            fetch, ["a1", "b1", "b2"], sequential=True, breaker=breaker, checkpoint=ckpt
        )
        assert r1.ok_values() == ["A1"]
        assert isinstance(r1.item_results()[2].error, Skipped)

        state["refuse"] = False
        breaker.reset()
        r2 = parallel_map(
            fetch, ["a1", "b1", "b2"], sequential=True, breaker=breaker, checkpoint=ckpt
        )
        assert r2.ok
        assert r2.values() == ["A1", "B1", "B2"]

    def test_validation_lru_bound_and_decorators(self) -> None:
        with pytest.raises(ValueError, match="threshold"):
            KeyedBreaker(key=str, trip_on=lambda _: True, threshold=0)
        with pytest.raises(ValueError, match="within"):
            KeyedBreaker(key=str, trip_on=lambda _: True, within=0)
        with pytest.raises(ValueError, match="cooldown"):
            KeyedBreaker(key=str, trip_on=lambda _: True, cooldown=-1)
        with pytest.raises(ValueError, match="max_keys"):
            KeyedBreaker(key=str, trip_on=lambda _: True, max_keys=0)

        breaker = KeyedBreaker(
            key=str, trip_on=lambda exc: isinstance(exc, _RefusedError), max_keys=3
        )
        for i in range(10):
            breaker._on_exception(f"k{i}", _RefusedError(), is_probe=False)
        assert len(breaker._states) <= 3

        with pytest.raises(ValueError, match="executor='thread'"):
            parallel_map(str, ["a"], executor="process", breaker=breaker)

        @parallel(workers=2, breaker=breaker)
        def sync_fn(x: str) -> str:
            return x

        assert sync_fn.map(["x"]).values() == ["x"]
        assert [r.value for r in sync_fn.stream(["x"])] == ["x"]

    async def test_async_decorator_with_breaker(self) -> None:
        breaker = KeyedBreaker(key=str, trip_on=lambda _: False)

        @async_parallel(concurrency=2, breaker=breaker)
        async def async_fn(x: str) -> str:
            return x

        assert (await async_fn.map(["x"])).values() == ["x"]
        assert [r.value async for r in async_fn.stream(["x"])] == ["x"]

    async def test_external_async_cancel_releases_half_open_probe_slot(self) -> None:
        """Regression: cancelling async_parallel_map mid-probe must not wedge key."""
        clock = FakeClock(start=100.0)
        breaker = KeyedBreaker(
            key=str,
            trip_on=lambda exc: isinstance(exc, _RefusedError),
            clock=clock,
            threshold=1,
            cooldown=10.0,
        )
        breaker._on_exception("h", _RefusedError(), is_probe=False)
        clock.advance(15.0)  # ready for half-open probe

        entered = asyncio.Event()
        never = asyncio.Event()

        async def slow_probe(host: str) -> str:
            entered.set()
            await never.wait()
            return host

        runner = asyncio.create_task(
            async_parallel_map(slow_probe, ["h"], concurrency=1, breaker=breaker)
        )
        await entered.wait()
        runner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await runner

        # Probe slot was released in finally:, so a new probe is admitted cleanly.
        assert breaker._admit("h") == (True, True)

    def test_trip_on_called_once_per_failure_and_bytes_key_reason(self) -> None:
        """Regression: trip_on runs once per failure; bytes key formats cleanly."""
        trip_calls = 0

        def trip(exc: Exception) -> bool:
            nonlocal trip_calls
            trip_calls += 1
            return isinstance(exc, _RefusedError)

        def fail(_x: bytes) -> bytes:
            raise _RefusedError("403")

        breaker = KeyedBreaker(key=lambda b: b, trip_on=trip, threshold=1)
        res = parallel_map(fail, [b"foo", b"foo"], sequential=True, breaker=breaker)
        assert trip_calls == 1
        err = res.item_results()[1].error
        assert isinstance(err, Skipped)
        assert err.reason == "breaker:foo"
        assert err.key == b"foo"

    def test_invalid_keys_and_bool_or_zero_cooldown_rejected(self) -> None:
        for bad in (True, False, 1.5, 0):
            with pytest.raises(ValueError, match="threshold"):
                KeyedBreaker(key=str, trip_on=lambda _: True, threshold=bad)  # type: ignore[arg-type]
        for bad_cd in (0, -1.0, True, float("nan")):
            with pytest.raises(ValueError, match="cooldown"):
                KeyedBreaker(key=str, trip_on=lambda _: True, cooldown=bad_cd)  # type: ignore[arg-type]

        breaker_none = KeyedBreaker(key=lambda _: None, trip_on=lambda _: True)  # type: ignore[arg-type, return-value]
        with pytest.raises(TypeError, match="str, int, or bytes"):
            parallel_map(lambda x: x, [1], sequential=True, breaker=breaker_none)

    def test_lru_evicts_closed_keys_before_open_circuits(self) -> None:
        clock = FakeClock(start=100.0)
        breaker = KeyedBreaker(
            key=str,
            trip_on=lambda exc: isinstance(exc, _RefusedError),
            clock=clock,
            threshold=2,
            cooldown=None,
            max_keys=2,
        )
        # Trip "bad" (2 refusals), then add 1 refusal each on "n1" and "n2".
        breaker._on_exception("bad", _RefusedError(), is_probe=False)
        breaker._on_exception("bad", _RefusedError(), is_probe=False)
        assert breaker.is_open("bad")
        breaker._on_exception("n1", _RefusedError(), is_probe=False)
        breaker._on_exception("n2", _RefusedError(), is_probe=False)
        assert breaker.is_open("bad")  # open circuit survived closed-key noise

    async def test_starmap_sync_and_async_with_breaker(self) -> None:
        breaker = KeyedBreaker(
            key=lambda pair: pair[0],
            trip_on=lambda exc: isinstance(exc, _RefusedError),
            threshold=1,
        )

        def sync_work(host: str, idx: int) -> str:
            if host == "b":
                raise _RefusedError("403")
            return f"{host}:{idx}"

        async def async_work(host: str, idx: int) -> str:
            if host == "b":
                raise _RefusedError("403")
            return f"{host}:{idx}"

        r_sync = parallel_starmap(
            sync_work, [("b", 0), ("b", 1), ("a", 0)], sequential=True, breaker=breaker
        )
        assert r_sync.ok_values() == ["a:0"]
        assert isinstance(r_sync.item_results()[1].error, Skipped)

        breaker.reset()
        r_async = await async_parallel_starmap(
            async_work,
            [("b", 0), ("b", 1), ("a", 0)],
            concurrency=1,
            window_size=1,
            breaker=breaker,
        )
        assert r_async.ok_values() == ["a:0"]
        assert isinstance(r_async.item_results()[1].error, Skipped)


class TestKeyedBreakerDeferModeAndState:
    def test_on_open_validation_and_state_transitions(self) -> None:
        from pyarallel.testing import FakeClock

        with pytest.raises(ValueError, match="on_open"):
            KeyedBreaker(
                key=lambda x: "k",
                trip_on=lambda e: isinstance(e, _RefusedError),
                on_open="retry",  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError, match="cooldown"):
            KeyedBreaker(
                key=lambda x: "k",
                trip_on=lambda e: isinstance(e, _RefusedError),
                cooldown=None,
                on_open="defer",
            )

        clock = FakeClock()
        b = KeyedBreaker(
            key=lambda x: "k",
            trip_on=lambda e: isinstance(e, _RefusedError),
            threshold=1,
            cooldown=10.0,
            on_open="defer",
            clock=clock,
        )
        assert b.state("k") == "closed"
        assert b.is_open("k") is False
        b._on_exception("k", _RefusedError("403"), is_probe=False)
        assert b.state("k") == "open"
        assert b.is_open("k") is True
        clock.advance(10.0)
        assert b.state("k") == "half_open"
        assert b.is_open("k") is False

    @pytest.mark.parametrize("sequential", [True, False])
    def test_on_open_defer_recovers_remaining_items_within_one_run(
        self, sequential: bool
    ) -> None:
        """#103: after cooldown + successful half-open probe, deferred items succeed."""
        from pyarallel.testing import FakeClock

        clock = FakeClock()
        breaker = KeyedBreaker(
            key=lambda x: x[0],
            trip_on=lambda e: isinstance(e, _RefusedError),
            threshold=2,
            within=60.0,
            cooldown=10.0,
            on_open="defer",
            clock=clock,
        )
        # Target "bad" refuses for t < 10.0, then recovers at t >= 10.0!
        items = [("bad", i) for i in range(10)] + [("good", i) for i in range(3)]

        def work(item: tuple[str, int]) -> str:
            host, i = item
            if host == "bad" and clock.now() < 10.0:
                raise _RefusedError("403")
            return f"{host}:{i}"

        res = parallel_map(
            work,
            items,
            workers=1,
            window_size=1,
            breaker=breaker,
            clock=clock,
            sequential=sequential,
        )
        # Zero items Skipped; only the initial 2 refusals failed, all remaining
        # 8 "bad" items + 3 "good" items succeeded after recovery!
        assert res.skipped() == []
        assert len(res.failures()) == 2
        assert len(res.ok_values()) == 11
        assert breaker.state("bad") == "closed"

    async def test_async_on_open_defer_recovers_and_timeout_reports_deferred(
        self,
    ) -> None:
        from pyarallel import RunStatus, Starved
        from pyarallel.testing import FakeClock

        clock = FakeClock()
        breaker = KeyedBreaker(
            key=lambda x: x[0],
            trip_on=lambda e: isinstance(e, _RefusedError),
            threshold=1,
            cooldown=5.0,
            on_open="defer",
            clock=clock,
        )

        async def work(item: tuple[str, int]) -> str:
            host, i = item
            if host == "bad" and clock.now() < 5.0:
                raise _RefusedError("403")
            return f"{host}:{i}"

        res = await async_parallel_map(
            work,
            [("bad", i) for i in range(5)],
            concurrency=1,
            window_size=1,
            breaker=breaker,
            clock=clock,
        )
        assert res.skipped() == []
        assert len(res.failures()) == 1
        assert len(res.ok_values()) == 4
        assert breaker.state("bad") == "closed"

        # If target never recovers before timeout, parked items report Deferred.
        tclock = FakeClock()
        tbreaker = KeyedBreaker(
            key=lambda x: "bad",
            trip_on=lambda e: isinstance(e, _RefusedError),
            threshold=1,
            cooldown=100.0,
            on_open="defer",
            clock=tclock,
        )

        async def always_refuse(x: int) -> int:
            raise _RefusedError("403")

        tres = await async_parallel_map(
            always_refuse,
            [0, 1, 2],
            concurrency=1,
            breaker=tbreaker,
            timeout=1.0,
            clock=tclock,
        )
        assert tres.status is RunStatus.TIMED_OUT
        assert len(tres.deferred()) >= 1

        # If target never recovers across max_deferrals, items become Starved.
        sclock = FakeClock()
        sbreaker = KeyedBreaker(
            key=lambda x: "bad",
            trip_on=lambda e: isinstance(e, _RefusedError),
            threshold=1,
            cooldown=1.0,
            on_open="defer",
            clock=sclock,
        )
        sres = await async_parallel_map(
            always_refuse,
            [0, 1, 2],
            concurrency=1,
            window_size=1,
            breaker=sbreaker,
            max_deferrals=1,
            clock=sclock,
        )
        assert any(isinstance(err, Starved) for _, err in sres.failures())

    def test_on_open_defer_probe_waiters_do_not_starve_or_false_timeout(self) -> None:
        """Regression: probe waiters do not burn max_deferrals or false-timeout."""
        clock = FakeClock()
        breaker = KeyedBreaker(
            key=lambda x: "bad",
            trip_on=lambda e: isinstance(e, _RefusedError),
            threshold=1,
            cooldown=10.0,
            on_open="defer",
            clock=clock,
        )
        # Trip circuit at t=0, advance to t=10.0 so next item is a half-open probe.
        breaker._on_exception("bad", _RefusedError("403"), is_probe=False)
        clock.advance(10.0)

        probe_started = threading.Event()
        release_probe = threading.Event()

        def work(i: int) -> int:
            if i == 0:
                probe_started.set()
                release_probe.wait(timeout=2.0)
            return i * 10

        # Release the probe shortly after it starts; siblings wait in breaker_waiters
        # and must NOT burn max_deferrals=1 or hit the 0.1s virtual timeout.
        def releaser() -> None:
            probe_started.wait(timeout=2.0)
            time.sleep(0.03)
            release_probe.set()

        t = threading.Thread(target=releaser, daemon=True)
        t.start()
        try:
            res = parallel_map(
                work,
                [0, 1, 2, 3],
                workers=4,
                window_size=4,
                breaker=breaker,
                max_deferrals=1,
                timeout=0.1,
                clock=clock,
            )
        finally:
            t.join(timeout=2.0)

        assert res.status is RunStatus.COMPLETED
        assert res.values() == [0, 10, 20, 30]
        assert breaker.state("bad") == "closed"

    async def test_async_on_open_defer_probe_waiters_do_not_starve_or_false_timeout(
        self,
    ) -> None:
        clock = FakeClock()
        breaker = KeyedBreaker(
            key=lambda x: "bad",
            trip_on=lambda e: isinstance(e, _RefusedError),
            threshold=1,
            cooldown=10.0,
            on_open="defer",
            clock=clock,
        )
        breaker._on_exception("bad", _RefusedError("403"), is_probe=False)
        clock.advance(10.0)

        async def work(i: int) -> int:
            if i == 0:
                await asyncio.sleep(0.02)
            return i * 10

        res = await async_parallel_map(
            work,
            [0, 1, 2, 3],
            concurrency=4,
            window_size=4,
            breaker=breaker,
            max_deferrals=1,
            timeout=0.1,
            clock=clock,
        )
        assert res.status is RunStatus.COMPLETED
        assert res.values() == [0, 10, 20, 30]
        assert breaker.state("bad") == "closed"

    def test_on_open_defer_bounds_lazy_source_by_max_deferred_sync(self) -> None:
        """Regression: open breaker in _submit_next must respect max_deferred cap."""
        clock = FakeClock()
        breaker = KeyedBreaker(
            key=lambda x: "bad",
            trip_on=lambda e: isinstance(e, _RefusedError),
            threshold=1,
            cooldown=100.0,
            on_open="defer",
            clock=clock,
        )
        breaker._on_exception("bad", _RefusedError("403"), is_probe=False)
        pulled = 0

        def gen() -> Any:
            nonlocal pulled
            for i in range(500):
                pulled += 1
                yield i

        res = parallel_map(
            lambda x: x,
            gen(),
            workers=2,
            window_size=2,
            breaker=breaker,
            timeout=1.0,
            clock=clock,
        )
        assert res.status is RunStatus.TIMED_OUT
        assert pulled <= 66  # max_deferred = max(2 * 16, 64) = 64

    async def test_on_open_defer_bounds_lazy_source_by_max_deferred_async(
        self,
    ) -> None:
        clock = FakeClock()
        breaker = KeyedBreaker(
            key=lambda x: "bad",
            trip_on=lambda e: isinstance(e, _RefusedError),
            threshold=1,
            cooldown=100.0,
            on_open="defer",
            clock=clock,
        )
        breaker._on_exception("bad", _RefusedError("403"), is_probe=False)
        pulled = 0

        def gen() -> Any:
            nonlocal pulled
            for i in range(500):
                pulled += 1
                yield i

        async def noop(x: int) -> int:
            return x

        res = await async_parallel_map(
            noop,
            gen(),
            concurrency=2,
            window_size=2,
            breaker=breaker,
            timeout=1.0,
            clock=clock,
        )
        assert res.status is RunStatus.TIMED_OUT
        assert pulled <= 66

    async def test_on_open_defer_rejects_implicit_clock_mismatch(self) -> None:
        """Regression: custom breaker clock with clock=None fails fast."""
        breaker = KeyedBreaker(
            key=lambda x: "bad",
            trip_on=lambda e: isinstance(e, _RefusedError),
            threshold=1,
            cooldown=5.0,
            on_open="defer",
            clock=FakeClock(),
        )
        with pytest.raises(ValueError, match="custom clock"):
            parallel_map(lambda x: x, [1], workers=1, breaker=breaker)

        async def noop(x: int) -> int:
            return x

        with pytest.raises(ValueError, match="custom clock"):
            await async_parallel_map(noop, [1], concurrency=1, breaker=breaker)

    def test_sequential_on_result_releases_keyed_slot_before_callback(self) -> None:
        """Regression: sequential breaker reject releases slot before on_result."""
        from pyarallel import KeyedLimiter

        limiter = KeyedLimiter(key=lambda x: "k", max_in_flight=1)
        breaker = KeyedBreaker(
            key=lambda x: "k",
            trip_on=lambda e: isinstance(e, _RefusedError),
            threshold=1,
            cooldown=60.0,
            on_open="skip",
        )
        breaker._on_exception("k", _RefusedError("403"), is_probe=False)
        admitted_in_cb: list[bool] = []

        def on_res(_ir: Any) -> None:
            adm, _delay = limiter._try_admit("k")
            admitted_in_cb.append(adm)
            if adm:
                limiter._release("k")

        res = parallel_map(
            lambda x: x,
            [1],
            sequential=True,
            rate_limit=limiter,
            breaker=breaker,
            on_result=on_res,
        )
        assert len(res.skipped()) == 1
        assert admitted_in_cb == [True]

    def test_state_and_is_open_reject_invalid_keys(self) -> None:
        breaker = KeyedBreaker(key=str, trip_on=lambda _: True)
        with pytest.raises(TypeError, match="str, int, or bytes"):
            breaker.state(True)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="str, int, or bytes"):
            breaker.is_open(True)  # type: ignore[arg-type]
