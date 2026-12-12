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
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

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


def _run_with_watchdog(fn: Any, timeout: float = 5.0) -> Any:
    """Run *fn* on a worker thread with a wall-clock deadlock watchdog."""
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


def _eval_prop_item(
    idx: int,
    kind: str,
    attempt: int,
    do_defer: bool,
    clock: FakeClock,
    *,
    reason: str = "prop-defer",
) -> int:
    """Shared scripted outcome logic for Hypothesis policy-interaction tests."""
    from pyarallel import Defer

    if do_defer:
        raise Defer(until=clock.now() + 0.05, reason=reason)
    if kind == "fatal":
        raise _FatalPropError(f"fatal-{idx}")
    if kind == "transient" and attempt == 1:
        raise _TransientPropError(f"transient-{idx}")
    if kind == "fail":
        raise ValueError(f"fail-{idx}")
    return idx * 10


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
    breaker_mode=st.sampled_from([None, "skip", "defer"]),
    use_keyed=st.booleans(),
    use_retry=st.booleans(),
    use_checkpoint=st.booleans(),
    use_async=st.booleans(),
)
def test_collected_policy_interaction_invariants(
    specs: list[tuple[str, str]],
    window_size: int,
    max_errors: int | None,
    breaker_mode: Literal["skip", "defer"] | None,
    use_keyed: bool,
    use_retry: bool,
    use_checkpoint: bool,
    use_async: bool,
) -> None:
    """Retry × defer × keyed limiter × breaker × stop_on × max_errors × checkpoint."""
    from pyarallel import (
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
            max_in_flight=1,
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
            on_open=breaker_mode,
            clock=clock,
        )
        if breaker_mode is not None
        else None
    )
    retry = Retry(attempts=2, backoff=0, jitter=False) if use_retry else None

    lock = threading.Lock()
    stats = {
        "active": 0,
        "peak_active": 0,
        "pulled": 0,
        "max_pulled_outstanding": 0,
        "replay": 0,
    }
    active_by_key: dict[str, int] = {}
    peak_by_key: dict[str, int] = {}
    seen_attempts: dict[int, int] = {}
    deferred_once: set[int] = set()
    reported_indices: list[int] = []
    run2_calls: list[int] = []

    def _source() -> Iterator[tuple[int, str, str]]:
        for it in items:
            with lock:
                stats["pulled"] += 1
                stats["max_pulled_outstanding"] = max(
                    stats["max_pulled_outstanding"],
                    stats["pulled"] - len(reported_indices),
                )
            yield it

    def _on_result(r: Any) -> None:
        with lock:
            reported_indices.append(r.index)

    def _exec(item: tuple[int, str, str]) -> int:
        idx, key, kind = item
        if stats["replay"]:
            with lock:
                run2_calls.append(idx)
            return idx * 10
        with lock:
            stats["active"] += 1
            stats["peak_active"] = max(stats["peak_active"], stats["active"])
            k_act = active_by_key.get(key, 0) + 1
            active_by_key[key] = k_act
            peak_by_key[key] = max(peak_by_key.get(key, 0), k_act)
            seen_attempts[idx] = seen_attempts.get(idx, 0) + 1
            att = seen_attempts[idx]
            do_defer = kind == "defer_once" and idx not in deferred_once
            if do_defer:
                deferred_once.add(idx)
        try:
            return _eval_prop_item(idx, kind, att, do_defer, clock)
        finally:
            with lock:
                stats["active"] -= 1
                active_by_key[key] -= 1

    async def _aexec(item: tuple[int, str, str]) -> int:
        idx, key, kind = item
        if stats["replay"]:
            run2_calls.append(idx)
            return idx * 10
        stats["active"] += 1
        stats["peak_active"] = max(stats["peak_active"], stats["active"])
        k_act = active_by_key.get(key, 0) + 1
        active_by_key[key] = k_act
        peak_by_key[key] = max(peak_by_key.get(key, 0), k_act)
        seen_attempts[idx] = seen_attempts.get(idx, 0) + 1
        att = seen_attempts[idx]
        do_defer = kind == "defer_once" and idx not in deferred_once
        if do_defer:
            deferred_once.add(idx)
        try:
            await asyncio.sleep(0)
            return _eval_prop_item(idx, kind, att, do_defer, clock)
        finally:
            stats["active"] -= 1
            active_by_key[key] -= 1

    with tempfile.TemporaryDirectory() as tmp:
        ckpt = (Path(tmp) / "prop-collected.ckpt") if use_checkpoint else None

        def _invoke() -> Any:
            src = _source()
            if use_async:
                return asyncio.run(
                    asyncio.wait_for(
                        async_parallel_map(
                            _aexec,
                            src,
                            concurrency=2,
                            window_size=window_size,
                            rate_limit=keyed,
                            breaker=breaker,
                            retry=retry,
                            max_errors=max_errors,
                            stop_on=(_FatalPropError,),
                            checkpoint=ckpt,
                            checkpoint_key=(lambda x: x[0]) if ckpt else None,
                            checkpoint_version="v1" if ckpt else None,
                            clock=clock,
                            on_result=_on_result,
                        ),
                        timeout=5.0,
                    )
                )
            return parallel_map(
                _exec,
                src,
                workers=2,
                window_size=window_size,
                rate_limit=keyed,
                breaker=breaker,
                retry=retry,
                max_errors=max_errors,
                stop_on=(_FatalPropError,),
                checkpoint=ckpt,
                checkpoint_key=(lambda x: x[0]) if ckpt else None,
                checkpoint_version="v1" if ckpt else None,
                drain=2.0 if ckpt is not None else None,
                clock=clock,
                on_result=_on_result,
            )

        res = _run_with_watchdog(_invoke)

        # 1. Wait for any sync background workers to settle before inspecting stats.
        deadline = time.monotonic() + 2.0
        while True:
            with lock:
                still_active = stats["active"]
            keyed_busy = keyed is not None and any(
                keyed.in_flight(k) != 0 for k in ("a", "b", "c")
            )
            if still_active == 0 and not keyed_busy:
                break
            assert time.monotonic() < deadline, "Worker or KeyedLimiter leaked"
            time.sleep(0.005)

        with lock:
            pulled_count = stats["pulled"]
            peak_active = stats["peak_active"]
            max_pulled_outstanding = stats["max_pulled_outstanding"]
            peak_keys_snapshot = dict(peak_by_key)
            reported_snapshot = list(reported_indices)

        # 2. Exact result conservation & no duplicate terminal receipts.
        assert len(res) == pulled_count
        if res.status is RunStatus.COMPLETED:
            assert len(res) == len(items)
        assert len(reported_snapshot) == len(set(reported_snapshot))
        # 3. Peak concurrency, per-key in-flight, and exact admission window bound.
        assert peak_active <= 2
        if keyed is not None:
            assert all(v <= 1 for v in peak_keys_snapshot.values())
        has_defer = any(k == "defer_once" for _, k in specs) or breaker_mode == "defer"
        if not use_keyed and not has_defer:
            assert max_pulled_outstanding <= window_size
        # 4. Zero dangling half-open probes in KeyedBreaker.
        if breaker is not None:
            assert all(not st.probing for st in breaker._states.values()), (
                "KeyedBreaker left a dangling half-open probe"
            )
        # 5. Partial-failure / aborted checkpoint replay: every committed success
        #    is skipped on run 2 while failed/deferred/skipped/aborted items rerun
        #    exactly once.
        if ckpt is not None:
            committed_ok = {ir.index for ir in res.item_results() if ir.ok}
            stats["replay"] = 1
            if use_async:
                res2 = asyncio.run(
                    async_parallel_map(
                        _aexec,
                        items,
                        concurrency=2,
                        checkpoint=ckpt,
                        checkpoint_key=lambda x: x[0],
                        checkpoint_version="v1",
                    )
                )
            else:
                res2 = parallel_map(
                    _exec,
                    items,
                    sequential=True,
                    checkpoint=ckpt,
                    checkpoint_key=lambda x: x[0],
                    checkpoint_version="v1",
                )
            assert res2.ok
            assert res2.values() == [i * 10 for i in range(len(items))]
            assert sorted(run2_calls) == sorted(set(range(len(items))) - committed_ok)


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

    from pyarallel import KeyedLimiter, RateLimit
    from pyarallel.testing import FakeClock

    items = [(i, k, kind) for i, (k, kind) in enumerate(specs)]
    clock = FakeClock()
    keyed = (
        KeyedLimiter(
            key=lambda x: x[1],
            rate=RateLimit(10, "second", burst=2),
            max_in_flight=1,
            clock=clock,
        )
        if use_keyed
        else None
    )
    lock = threading.Lock()
    stats = {
        "active": 0,
        "peak_active": 0,
        "pulled": 0,
        "yielded": 0,
        "max_pulled_unyielded": 0,
    }
    active_by_key: dict[str, int] = {}
    peak_by_key: dict[str, int] = {}
    seen_attempts: dict[int, int] = {}
    deferred_once: set[int] = set()

    def _source() -> Iterator[tuple[int, str, str]]:
        for it in items:
            with lock:
                stats["pulled"] += 1
                stats["max_pulled_unyielded"] = max(
                    stats["max_pulled_unyielded"],
                    stats["pulled"] - stats["yielded"],
                )
            yield it

    def _exec(item: tuple[int, str, str]) -> int:
        idx, key, kind = item
        with lock:
            stats["active"] += 1
            stats["peak_active"] = max(stats["peak_active"], stats["active"])
            k_act = active_by_key.get(key, 0) + 1
            active_by_key[key] = k_act
            peak_by_key[key] = max(peak_by_key.get(key, 0), k_act)
            seen_attempts[idx] = seen_attempts.get(idx, 0) + 1
            att = seen_attempts[idx]
            do_defer = kind == "defer_once" and idx not in deferred_once
            if do_defer:
                deferred_once.add(idx)
        try:
            return _eval_prop_item(
                idx, kind, att, do_defer, clock, reason="stream-defer"
            )
        finally:
            with lock:
                stats["active"] -= 1
                active_by_key[key] -= 1

    async def _aexec(item: tuple[int, str, str]) -> int:
        idx, key, kind = item
        stats["active"] += 1
        stats["peak_active"] = max(stats["peak_active"], stats["active"])
        k_act = active_by_key.get(key, 0) + 1
        active_by_key[key] = k_act
        peak_by_key[key] = max(peak_by_key.get(key, 0), k_act)
        seen_attempts[idx] = seen_attempts.get(idx, 0) + 1
        att = seen_attempts[idx]
        do_defer = kind == "defer_once" and idx not in deferred_once
        if do_defer:
            deferred_once.add(idx)
        try:
            await asyncio.sleep(0)
            return _eval_prop_item(
                idx, kind, att, do_defer, clock, reason="stream-defer"
            )
        finally:
            stats["active"] -= 1
            active_by_key[key] -= 1

    def _invoke() -> list[Any]:
        src = _source()
        if use_async:

            async def _drain() -> list[Any]:
                out: list[Any] = []
                async with contextlib.aclosing(
                    async_parallel_iter(
                        _aexec,
                        src,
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
                        stats["yielded"] += 1
                        if (
                            early_stop_after is not None
                            and len(out) >= early_stop_after
                        ):
                            break
                return out

            return asyncio.run(asyncio.wait_for(_drain(), timeout=5.0))

        out: list[Any] = []
        with contextlib.closing(
            parallel_iter(
                _exec,
                src,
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
                with lock:
                    stats["yielded"] += 1
                if early_stop_after is not None and len(out) >= early_stop_after:
                    break
        return out

    out = _run_with_watchdog(_invoke)

    # 1. Wait for any abandoned sync workers / keyed reservations to settle first.
    deadline = time.monotonic() + 2.0
    while True:
        with lock:
            still_active = stats["active"]
        keyed_busy = keyed is not None and any(
            keyed.in_flight(k) != 0 for k in ("a", "b")
        )
        if still_active == 0 and not keyed_busy:
            break
        assert time.monotonic() < deadline, "Streaming worker or KeyedLimiter leaked"
        time.sleep(0.005)

    with lock:
        peak_active = stats["peak_active"]
        max_pulled_unyielded = stats["max_pulled_unyielded"]
        peak_keys_snapshot = dict(peak_by_key)

    # 2. No duplicate yielded indices.
    indices = [r.index for r in out]
    assert len(indices) == len(set(indices))
    # 3. Strict input order when ordered=True.
    if ordered:
        assert indices == list(range(len(out)))
    # 4. Full conservation when neither early_stop nor max_errors fired.
    if early_stop_after is None and max_errors is None:
        assert len(out) == len(items)
    # 5. Peak concurrency, per-key in-flight, and exact admission window bound.
    assert peak_active <= 2
    if keyed is not None:
        assert all(v <= 1 for v in peak_keys_snapshot.values())
    has_defer = any(k == "defer_once" for _, k in specs)
    if not use_keyed and not ordered and not has_defer:
        assert max_pulled_unyielded <= window_size


@settings(max_examples=40, deadline=None)
@given(
    specs=st.lists(
        st.tuples(
            st.sampled_from(["a", "b"]),
            st.sampled_from(["ok", "transient", "fail", "defer_once", "fatal"]),
        ),
        min_size=1,
        max_size=8,
    ),
    max_errors=st.one_of(st.none(), st.integers(min_value=1, max_value=3)),
    breaker_mode=st.sampled_from([None, "skip", "defer"]),
    use_keyed=st.booleans(),
    use_retry=st.booleans(),
)
def test_cross_engine_policy_parity(
    specs: list[tuple[str, str]],
    max_errors: int | None,
    breaker_mode: Literal["skip", "defer"] | None,
    use_keyed: bool,
    use_retry: bool,
) -> None:
    """Sync, sequential, and async agree on deterministic policy-matrix schedules."""
    from pyarallel import KeyedBreaker, KeyedLimiter, RateLimit
    from pyarallel.testing import FakeClock

    items = [(i, k, kind) for i, (k, kind) in enumerate(specs)]

    def _run_engine(mode: Literal["seq", "sync", "async"]) -> Any:
        clock = FakeClock()
        keyed = (
            KeyedLimiter(
                key=lambda x: x[1],
                rate=RateLimit(10, "second", burst=1),
                max_in_flight=1,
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
                on_open=breaker_mode,
                clock=clock,
            )
            if breaker_mode is not None
            else None
        )
        retry = Retry(attempts=2, backoff=0, jitter=False) if use_retry else None
        seen: dict[int, int] = {}
        deferred: set[int] = set()

        def _exec(item: tuple[int, str, str]) -> int:
            idx, _k, kind = item
            seen[idx] = seen.get(idx, 0) + 1
            do_defer = kind == "defer_once" and idx not in deferred
            if do_defer:
                deferred.add(idx)
            return _eval_prop_item(
                idx, kind, seen[idx], do_defer, clock, reason="parity-defer"
            )

        async def _aexec(item: tuple[int, str, str]) -> int:
            return _exec(item)

        if mode == "seq":
            res = _run_with_watchdog(
                lambda: parallel_map(
                    _exec,
                    items,
                    sequential=True,
                    rate_limit=keyed,
                    breaker=breaker,
                    retry=retry,
                    max_errors=max_errors,
                    stop_on=(_FatalPropError,),
                    clock=clock,
                )
            )
        elif mode == "sync":
            res = _run_with_watchdog(
                lambda: parallel_map(
                    _exec,
                    items,
                    workers=1,
                    window_size=1,
                    rate_limit=keyed,
                    breaker=breaker,
                    retry=retry,
                    max_errors=max_errors,
                    stop_on=(_FatalPropError,),
                    clock=clock,
                )
            )
        else:
            res = asyncio.run(
                asyncio.wait_for(
                    async_parallel_map(
                        _aexec,
                        items,
                        concurrency=1,
                        window_size=1,
                        rate_limit=keyed,
                        breaker=breaker,
                        retry=retry,
                        max_errors=max_errors,
                        stop_on=(_FatalPropError,),
                        clock=clock,
                    ),
                    timeout=5.0,
                )
            )
        if keyed is not None:
            assert all(keyed.in_flight(k) == 0 for k in ("a", "b"))
        if breaker is not None:
            assert all(not st.probing for st in breaker._states.values())
        return res

    seq_res = _run_engine("seq")
    sync_res = _run_engine("sync")
    async_res = _run_engine("async")

    def _signature(res: Any) -> tuple[Any, ...]:
        return (
            res.status,
            res.ok,
            type(res.stop_error),
            [
                (
                    ir.index,
                    ir.ok,
                    ir.value if ir.ok else type(ir.error),
                    ir.attempts,
                )
                for ir in res.item_results()
            ],
        )

    assert _signature(seq_res) == _signature(sync_res) == _signature(async_res)


def test_keyed_lookahead_and_event_gated_overlap_bounds() -> None:
    """Deterministic proof: per-key lookahead is capped and same-key never overlaps."""
    from pyarallel import KeyedLimiter, StopToken

    # 1. Bounded per-key lookahead queue (max_buffered = max(window * 64, 4096)).
    stop = StopToken()
    started = threading.Event()
    release = threading.Event()
    pulled = 0

    def blocked_source() -> Iterator[tuple[str, int]]:
        nonlocal pulled
        for i in range(5000):
            pulled += 1
            yield ("blocked", i)

    limiter = KeyedLimiter(key=lambda x: x[0], max_in_flight=1)

    def hold_first(item: tuple[str, int]) -> int:
        started.set()
        release.wait(timeout=2.0)
        return item[1]

    def _cancel_after_fill() -> None:
        started.wait(timeout=2.0)
        # Wait until the engine hits max_buffered (4096) and parks without pulling more.
        deadline = time.monotonic() + 2.0
        while pulled < 4097 and time.monotonic() < deadline:
            time.sleep(0.005)
        time.sleep(0.02)
        stop.stop()
        release.set()

    t = threading.Thread(target=_cancel_after_fill, daemon=True)
    t.start()
    try:
        res = parallel_map(
            hold_first,
            blocked_source(),
            workers=2,
            window_size=2,
            rate_limit=limiter,
            stop=stop,
            drain=1.0,
        )
    finally:
        release.set()
        t.join(timeout=2.0)

    assert res.status is RunStatus.CANCELLED
    assert pulled == 4097  # 1 in-flight + max_buffered (4096); never drains 5000

    # 2. Event-gated sync overlap: two distinct keys overlap, same key never does.
    both_keys_active = threading.Event()
    lock = threading.Lock()
    active_by_key: dict[str, int] = {}
    peak_by_key: dict[str, int] = {}
    overlap_limiter = KeyedLimiter(key=lambda x: x[0], max_in_flight=1)

    def gated_work(item: tuple[str, int]) -> int:
        key, val = item
        with lock:
            active_by_key[key] = active_by_key.get(key, 0) + 1
            peak_by_key[key] = max(peak_by_key.get(key, 0), active_by_key[key])
            if active_by_key.get("a", 0) == 1 and active_by_key.get("b", 0) == 1:
                both_keys_active.set()
        try:
            if val in (0, 1):
                both_keys_active.wait(timeout=1.0)
            return val
        finally:
            with lock:
                active_by_key[key] -= 1

    overlap_res = parallel_map(
        gated_work,
        [("a", 0), ("b", 1), ("a", 2), ("b", 3)],
        workers=4,
        window_size=4,
        rate_limit=overlap_limiter,
    )
    assert overlap_res.ok
    assert both_keys_active.is_set()
    assert peak_by_key == {"a": 1, "b": 1}


@pytest.mark.parametrize("on_open", ["skip", "defer"])
def test_breaker_half_open_probe_aborted_leaves_zero_dangling_probes(
    on_open: Literal["skip", "defer"],
) -> None:
    """Explicitly aborting mid-probe (sync + async) releases the half-open slot."""
    from pyarallel import KeyedBreaker, StopToken

    # Sync: stop_on abort mid-probe
    clock = FakeClock()
    breaker = KeyedBreaker(
        key=lambda x: x[0],
        trip_on=lambda exc: isinstance(exc, ValueError),
        threshold=1,
        cooldown=5.0,
        on_open=on_open,
        clock=clock,
    )
    breaker._on_exception("a", ValueError("trip"), is_probe=False)
    clock.advance(5.0)
    assert breaker.state("a") == "half_open"

    probe_entered = threading.Event()
    probe_release = threading.Event()
    stop = StopToken()

    def sync_work(item: tuple[str, int]) -> int:
        if item[0] == "a":
            probe_entered.set()
            probe_release.wait(timeout=1.0)
            raise _FatalPropError("abort-probe")
        return item[1]

    def _cancel_probe() -> None:
        probe_entered.wait(timeout=2.0)
        stop.stop()
        probe_release.set()

    t = threading.Thread(target=_cancel_probe, daemon=True)
    t.start()
    try:
        res = parallel_map(
            sync_work,
            [("a", 0), ("a", 1)],
            workers=2,
            window_size=2,
            breaker=breaker,
            stop=stop,
            stop_on=(_FatalPropError,),
            clock=clock,
        )
    finally:
        probe_release.set()
        t.join(timeout=2.0)

    assert res.status in (RunStatus.CANCELLED, RunStatus.ABORTED)
    assert all(not st.probing for st in breaker._states.values())

    # Async: StopToken cancel mid-probe
    aclock = FakeClock()
    abreaker = KeyedBreaker(
        key=lambda x: x[0],
        trip_on=lambda exc: isinstance(exc, ValueError),
        threshold=1,
        cooldown=5.0,
        on_open=on_open,
        clock=aclock,
    )
    abreaker._on_exception("a", ValueError("trip"), is_probe=False)
    aclock.advance(5.0)
    assert abreaker.state("a") == "half_open"

    async def _run_async_abort() -> Any:
        astop = StopToken()
        entered = asyncio.Event()

        async def async_work(item: tuple[str, int]) -> int:
            entered.set()
            await asyncio.sleep(5.0)
            return item[1]

        async def _trigger_cancel() -> None:
            await entered.wait()
            astop.stop()

        canceller = asyncio.create_task(_trigger_cancel())
        try:
            return await async_parallel_map(
                async_work,
                [("a", 0), ("a", 1)],
                concurrency=2,
                window_size=2,
                breaker=abreaker,
                stop=astop,
                clock=aclock,
            )
        finally:
            await canceller

    ares = asyncio.run(_run_async_abort())
    assert ares.status is RunStatus.CANCELLED
    assert all(not st.probing for st in abreaker._states.values())
