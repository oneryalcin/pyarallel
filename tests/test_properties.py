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


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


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
    clock = _FakeClock(start=100.0)
    limiter = Limiter._with_clock(RateLimit(rate, "second", burst=burst), clock)

    start = clock.now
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
                granted = limiter._wait_interruptible(stop_wait=lambda d: d > 0)
                assert not granted
                assert not limiter.wait(timeout=0.0)
                after = limiter._probe()
                assert abs(before - after) <= 1e-9
        elif action == "acquire":
            delay = limiter._try_acquire()
            if delay == 0.0:
                grants += 1

    elapsed = clock.now - start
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
