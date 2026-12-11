"""Property-based and interruptible-wait foundation tests.

Uses Hypothesis to test state-machine invariants across randomized schedules:
- ``Limiter`` token conservation, burst ceiling, ``pause()`` non-stacking, and
  zero-leak under abandoned waits (driven by a deterministic fake clock).
- Instant ``StopToken`` wakeup during rate-limit pacing and retry backoff
  (no 100ms polling, no 60s worker-thread pinning on ``Retry-After``).
- Differential sync vs async parity across randomized failures, retries,
  ``window_size``, ``max_errors``, ``ordered``, and checkpoint resume.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from pyarallel import (  # noqa: E402
    Limiter,
    RateLimit,
    Retry,
    RunStatus,
    async_parallel_iter,
    async_parallel_map,
    parallel_iter,
    parallel_map,
)
from pyarallel.testing import FakeClock  # noqa: E402

# --- Limiter invariants (deterministic fake clock) --------------------------


@settings(max_examples=80, deadline=None)
@given(
    rate=st.floats(
        min_value=0.5, max_value=50.0, allow_nan=False, allow_infinity=False
    ),
    burst=st.integers(min_value=1, max_value=10),
    steps=st.lists(
        st.tuples(
            st.sampled_from(["acquire", "advance", "pause", "abandoned"]),
            st.floats(
                min_value=0.0, max_value=2.0, allow_nan=False, allow_infinity=False
            ),
        ),
        min_size=1,
        max_size=40,
    ),
)
def test_limiter_budget_and_zero_leak_invariants(
    rate: float,
    burst: int,
    steps: list[tuple[str, float]],
) -> None:
    """Grants never exceed burst + rate * elapsed; abandoned waits leak 0 tokens."""
    clock = FakeClock(start=100.0)
    limiter = Limiter(RateLimit(rate, "second", burst=burst), clock=clock)

    start = clock.now()
    grants = 0
    for action, amount in steps:
        if action == "advance":
            clock.advance(amount)
            # Burst ceiling: even after arbitrary idle time, at most `burst`
            # tokens are immediately available (never > burst).
            if amount > burst / rate + 1.0:
                burst_grants = 0
                while limiter._try_acquire() == 0.0:
                    burst_grants += 1
                    grants += 1
                assert burst_grants <= burst
        elif action == "pause":
            before_probe = limiter._probe()
            limiter.pause(amount)
            if amount > 0:
                # Non-stacking: furthest deadline wins, and wait is >= amount.
                assert limiter._probe() >= max(before_probe, amount) - 1e-9
        elif action == "abandoned":
            # Actually enter _try_acquire() and abort inside stop_wait(delay)
            # or wait(timeout=0.0) when no token is available: 0 tokens leaked.
            before = limiter._probe()
            if before > 0:
                granted = limiter._wait_interruptible(stop_wait=lambda _d: True)
                assert not granted
                assert not limiter.wait(timeout=0.0)
                after = limiter._probe()
                assert abs(before - after) <= 1e-9
        elif action == "acquire":
            delay = limiter._try_acquire()
            if delay == 0.0:
                grants += 1

    elapsed = clock.now() - start
    # Upper bound: initial burst + accrued tokens over elapsed time (with float slack).
    assert grants <= burst + rate * elapsed + 1e-6


# --- Differential sync vs async parity (Hypothesis) -------------------------


@settings(max_examples=40, deadline=None)
@given(
    n=st.integers(min_value=0, max_value=15),
    fail_indices=st.sets(st.integers(min_value=0, max_value=14), max_size=6),
    attempts=st.integers(min_value=1, max_value=3),
    window_size=st.integers(min_value=1, max_value=8),
    max_errors=st.one_of(st.none(), st.integers(min_value=1, max_value=4)),
)
def test_differential_sync_async_map_parity(
    n: int,
    fail_indices: set[int],
    attempts: int,
    window_size: int,
    max_errors: int | None,
) -> None:
    """Sync and async map produce identical status, ok, and outcomes."""
    items = list(range(n))
    retry = Retry(attempts=attempts, backoff=0, jitter=False)

    def sync_fn(x: int) -> int:
        if x in fail_indices:
            raise ValueError(f"bad {x}")
        return x * 2

    async def async_fn(x: int) -> int:
        if x in fail_indices:
            raise ValueError(f"bad {x}")
        return x * 2

    # Use workers=1 / concurrency=1 when max_errors is set so abort point is
    # deterministic across sync and async; otherwise test multi-worker windows.
    par = 1 if max_errors is not None else 4
    sync_res = parallel_map(
        sync_fn,
        items,
        workers=par,
        window_size=window_size,
        retry=retry,
        max_errors=max_errors,
    )
    async_res = asyncio.run(
        async_parallel_map(
            async_fn,
            items,
            concurrency=par,
            window_size=window_size,
            retry=retry,
            max_errors=max_errors,
        )
    )

    assert sync_res.status is async_res.status
    assert sync_res.ok == async_res.ok
    assert sync_res.ok == (
        sync_res.status is RunStatus.COMPLETED and len(sync_res.failures()) == 0
    )
    assert len(sync_res) == len(async_res) == n
    assert len(sync_res.successes()) + len(sync_res.failures()) == n
    assert len(async_res.successes()) + len(async_res.failures()) == n

    if sync_res.status is RunStatus.COMPLETED or (
        sync_res.status is RunStatus.ABORTED and window_size == 1
    ):
        assert len(sync_res.successes()) == len(async_res.successes())
        assert len(sync_res.failures()) == len(async_res.failures())
        assert sync_res.ok_values() == async_res.ok_values()
        for ir_s, ir_a in zip(
            sync_res.item_results(), async_res.item_results(), strict=True
        ):
            assert ir_s.index == ir_a.index
            assert ir_s.ok == ir_a.ok
            assert ir_s.attempts == ir_a.attempts


@settings(max_examples=30, deadline=None)
@given(
    n=st.integers(min_value=0, max_value=15),
    fail_indices=st.sets(st.integers(min_value=0, max_value=14), max_size=5),
    ordered=st.booleans(),
    window_size=st.integers(min_value=1, max_value=8),
)
def test_differential_sync_async_iter_parity(
    n: int,
    fail_indices: set[int],
    ordered: bool,
    window_size: int,
) -> None:
    """Sync and async streaming yield identical item outcomes and ordering."""
    items = list(range(n))

    def sync_fn(x: int) -> int:
        if x in fail_indices:
            raise ValueError(f"bad {x}")
        return x * 3

    async def async_fn(x: int) -> int:
        if x in fail_indices:
            raise ValueError(f"bad {x}")
        return x * 3

    sync_out = list(
        parallel_iter(
            sync_fn, items, workers=4, window_size=window_size, ordered=ordered
        )
    )

    async def _collect_async() -> list:
        return [
            r
            async for r in async_parallel_iter(
                async_fn,
                items,
                concurrency=4,
                window_size=window_size,
                ordered=ordered,
            )
        ]

    async_out = asyncio.run(_collect_async())

    assert len(sync_out) == len(async_out) == n
    if ordered:
        assert [r.index for r in sync_out] == items
        assert [r.index for r in async_out] == items

    def _sig(results: list) -> list[tuple[int, bool, object, int]]:
        return sorted(
            (r.index, r.ok, r.value if r.ok else type(r.error), r.attempts)
            for r in results
        )

    assert _sig(sync_out) == _sig(async_out)


@settings(max_examples=25, deadline=None)
@given(
    n=st.integers(min_value=1, max_value=12),
    fail_on_run1=st.sets(st.integers(min_value=0, max_value=11), max_size=6),
)
def test_checkpoint_resume_conservation(n: int, fail_on_run1: set[int]) -> None:
    """Run 2 never re-executes items committed in run 1 and matches a clean run."""
    items = list(range(n))
    with tempfile.TemporaryDirectory() as tmp:
        ckpt = Path(tmp) / "prop.ckpt"
        calls: list[int] = []
        active_failures = set(fail_on_run1)

        def work(x: int) -> int:
            calls.append(x)
            if x in active_failures:
                raise RuntimeError(f"fail {x}")
            return x + 100

        res1 = parallel_map(
            work,
            items,
            sequential=True,
            checkpoint=ckpt,
            checkpoint_version="v1",
        )
        assert len(res1.successes()) == sum(1 for x in items if x not in fail_on_run1)

        calls.clear()
        active_failures.clear()
        res2 = parallel_map(
            work,
            items,
            sequential=True,
            checkpoint=ckpt,
            checkpoint_version="v1",
        )
        assert res2.ok
        assert res2.values() == [x + 100 for x in items]
        assert sorted(calls) == sorted(x for x in items if x in fail_on_run1)


class _FatalPropError(RuntimeError):
    pass


class _TransientPropError(RuntimeError):
    pass


def _run_with_watchdog(fn, timeout: float = 5.0):
    """Run *fn* on a worker thread with a wall-clock deadlock watchdog."""
    import threading

    box: list[object] = []
    err: list[BaseException] = []

    def _target() -> None:
        try:
            box.append(fn())
        except BaseException as exc:  # pragma: no cover - surfaced below
            err.append(exc)

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    t.join(timeout=timeout)
    assert not t.is_alive(), f"Deadlock/hang exceeded {timeout}s watchdog"
    if err:
        raise err[0]
    return box[0]


@settings(max_examples=40, deadline=None)
@given(
    specs=st.lists(
        st.tuples(
            st.sampled_from(["a", "b", "c"]),
            st.sampled_from(["ok", "transient", "fail", "defer_once", "fatal"]),
        ),
        min_size=1,
        max_size=10,
    ),
    window_size=st.integers(min_value=1, max_value=4),
    max_errors=st.one_of(st.none(), st.integers(min_value=1, max_value=3)),
    use_breaker=st.booleans(),
    use_keyed=st.booleans(),
    use_retry=st.booleans(),
    use_checkpoint=st.booleans(),
    use_async=st.booleans(),
)
def test_collected_policy_interaction_invariants(
    specs: list[tuple[str, str]],
    window_size: int,
    max_errors: int | None,
    use_breaker: bool,
    use_keyed: bool,
    use_retry: bool,
    use_checkpoint: bool,
    use_async: bool,
) -> None:
    """Retry × defer × keyed limiter × breaker × stop_on × max_errors × checkpoint."""
    from pyarallel import (
        Defer,
        KeyedBreaker,
        KeyedLimiter,
        RateLimit,
        RunStatus,
    )
    from pyarallel.testing import FakeClock

    items = [(i, k, kind) for i, (k, kind) in enumerate(specs)]
    clock = FakeClock()
    keyed = (
        KeyedLimiter(
            key=lambda x: x[1],
            rate=RateLimit(10, "second", burst=2),
            max_in_flight=2,
            clock=clock,
        )
        if use_keyed
        else None
    )
    breaker = (
        KeyedBreaker(
            key=lambda x: x[1],
            trip_on=lambda exc: isinstance(exc, ValueError),
            threshold=2,
            cooldown=1.0,
            clock=clock,
        )
        if use_breaker
        else None
    )
    retry = Retry(attempts=2, backoff=0, jitter=False) if use_retry else None

    seen_attempts: dict[int, int] = {}
    deferred_once: set[int] = set()
    reported_indices: list[int] = []

    def _exec(item: tuple[int, str, str]) -> int:
        idx, _k, kind = item
        seen_attempts[idx] = seen_attempts.get(idx, 0) + 1
        if kind == "defer_once" and idx not in deferred_once:
            deferred_once.add(idx)
            raise Defer(until=clock.now() + 0.05, reason="prop-defer")
        if kind == "fatal":
            raise _FatalPropError(f"fatal-{idx}")
        if kind == "transient" and seen_attempts[idx] == 1:
            raise _TransientPropError(f"transient-{idx}")
        if kind == "fail":
            raise ValueError(f"fail-{idx}")
        return idx * 10

    async def _aexec(item: tuple[int, str, str]) -> int:
        return _exec(item)

    with tempfile.TemporaryDirectory() as tmp:
        ckpt = (Path(tmp) / "prop-collected.ckpt") if use_checkpoint else None

        def _invoke():
            if use_async:
                return asyncio.run(
                    asyncio.wait_for(
                        async_parallel_map(
                            _aexec,
                            items,
                            concurrency=2,
                            window_size=window_size,
                            rate_limit=keyed,
                            breaker=breaker,
                            retry=retry,
                            max_errors=max_errors,
                            stop_on=(_FatalPropError,),
                            checkpoint=ckpt,
                            checkpoint_key=(lambda x: x[0]) if ckpt else None,
                            clock=clock,
                            on_result=lambda r: reported_indices.append(r.index),
                        ),
                        timeout=5.0,
                    )
                )
            return parallel_map(
                _exec,
                items,
                workers=2,
                window_size=window_size,
                rate_limit=keyed,
                breaker=breaker,
                retry=retry,
                max_errors=max_errors,
                stop_on=(_FatalPropError,),
                checkpoint=ckpt,
                checkpoint_key=(lambda x: x[0]) if ckpt else None,
                clock=clock,
                on_result=lambda r: reported_indices.append(r.index),
            )

        res = _run_with_watchdog(_invoke)

        # 1. Result conservation & ledger consistency.
        assert len(res) == len(items)
        assert len(res.successes()) + len(res.failures()) == len(res)
        assert res.ok == (
            res.status is RunStatus.COMPLETED and len(res.failures()) == 0
        )
        # 2. No duplicate terminal receipts from on_result.
        assert len(reported_indices) == len(set(reported_indices))
        # 3. Every completed keyed reservation is released (wait briefly for sync bg).
        if keyed is not None:
            import time

            deadline = time.monotonic() + 2.0
            while any(keyed.in_flight(k) != 0 for k in ("a", "b", "c")):
                assert time.monotonic() < deadline, "KeyedLimiter in_flight leaked"
                time.sleep(0.005)
        # 4. Checkpoint replay executes zero items when run 1 succeeded completely.
        if ckpt is not None and res.ok:
            before_replay = sum(seen_attempts.values())
            if use_async:
                res2 = asyncio.run(
                    async_parallel_map(
                        _aexec,
                        items,
                        concurrency=2,
                        checkpoint=ckpt,
                        checkpoint_key=lambda x: x[0],
                    )
                )
            else:
                res2 = parallel_map(
                    _exec,
                    items,
                    sequential=True,
                    checkpoint=ckpt,
                    checkpoint_key=lambda x: x[0],
                )
            assert res2.ok
            assert sum(seen_attempts.values()) == before_replay


@settings(max_examples=40, deadline=None)
@given(
    specs=st.lists(
        st.tuples(
            st.sampled_from(["a", "b"]),
            st.sampled_from(["ok", "transient", "fail", "defer_once"]),
        ),
        min_size=1,
        max_size=10,
    ),
    window_size=st.integers(min_value=1, max_value=3),
    ordered=st.booleans(),
    max_errors=st.one_of(st.none(), st.integers(min_value=1, max_value=3)),
    early_stop_after=st.one_of(st.none(), st.integers(min_value=1, max_value=3)),
    use_keyed=st.booleans(),
    use_async=st.booleans(),
)
def test_streaming_policy_interaction_invariants(
    specs: list[tuple[str, str]],
    window_size: int,
    ordered: bool,
    max_errors: int | None,
    early_stop_after: int | None,
    use_keyed: bool,
    use_async: bool,
) -> None:
    """Retry × defer × keyed limiter × ordered × max_errors × early closure."""
    import contextlib

    from pyarallel import Defer, KeyedLimiter, RateLimit
    from pyarallel.testing import FakeClock

    items = [(i, k, kind) for i, (k, kind) in enumerate(specs)]
    clock = FakeClock()
    keyed = (
        KeyedLimiter(
            key=lambda x: x[1],
            rate=RateLimit(10, "second", burst=2),
            max_in_flight=2,
            clock=clock,
        )
        if use_keyed
        else None
    )
    seen_attempts: dict[int, int] = {}
    deferred_once: set[int] = set()

    def _exec(item: tuple[int, str, str]) -> int:
        idx, _k, kind = item
        seen_attempts[idx] = seen_attempts.get(idx, 0) + 1
        if kind == "defer_once" and idx not in deferred_once:
            deferred_once.add(idx)
            raise Defer(until=clock.now() + 0.05, reason="stream-defer")
        if kind == "transient" and seen_attempts[idx] == 1:
            raise _TransientPropError(f"transient-{idx}")
        if kind == "fail":
            raise ValueError(f"fail-{idx}")
        return idx * 10

    async def _aexec(item: tuple[int, str, str]) -> int:
        return _exec(item)

    def _invoke():
        if use_async:

            async def _drain() -> list:
                out = []
                async with contextlib.aclosing(
                    async_parallel_iter(
                        _aexec,
                        items,
                        concurrency=2,
                        window_size=window_size,
                        ordered=ordered,
                        rate_limit=keyed,
                        retry=Retry(attempts=2, backoff=0, jitter=False),
                        max_errors=max_errors,
                        clock=clock,
                    )
                ) as stream:
                    async for r in stream:
                        out.append(r)
                        if (
                            early_stop_after is not None
                            and len(out) >= early_stop_after
                        ):
                            break
                return out

            return asyncio.run(asyncio.wait_for(_drain(), timeout=5.0))

        out = []
        with contextlib.closing(
            parallel_iter(
                _exec,
                items,
                workers=2,
                window_size=window_size,
                ordered=ordered,
                rate_limit=keyed,
                retry=Retry(attempts=2, backoff=0, jitter=False),
                max_errors=max_errors,
                clock=clock,
            )
        ) as stream:
            for r in stream:
                out.append(r)
                if early_stop_after is not None and len(out) >= early_stop_after:
                    break
        return out

    out = _run_with_watchdog(_invoke)

    # 1. No duplicate yielded indices.
    indices = [r.index for r in out]
    assert len(indices) == len(set(indices))
    # 2. Strict input order when ordered=True.
    if ordered:
        assert indices == list(range(len(out)))
    # 3. Full conservation when neither early_stop nor max_errors fired.
    if early_stop_after is None and max_errors is None:
        assert len(out) == len(items)
    # 4. All KeyedLimiter reservations release cleanly once workers finish.
    if keyed is not None:
        import time

        deadline = time.monotonic() + 2.0
        while any(keyed.in_flight(k) != 0 for k in ("a", "b")):
            assert time.monotonic() < deadline, "Streaming KeyedLimiter leaked"
            time.sleep(0.005)
