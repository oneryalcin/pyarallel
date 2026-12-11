"""Tests for arbitrary ``RateLimit`` periods (#100)."""

from __future__ import annotations

import multiprocessing
from datetime import timedelta
from pathlib import Path

import pytest

from pyarallel import (
    KeyedLimiter,
    Limiter,
    RateLimit,
    SqliteLimiterBackend,
    parallel_map,
)
from pyarallel.testing import FakeClock


def _acquire_worker(db_path: str, count: int, out_queue: multiprocessing.Queue) -> None:  # type: ignore[type-arg]
    backend = SqliteLimiterBackend(db_path)
    try:
        spec = RateLimit(6, timedelta(seconds=60), burst=6)
        granted = 0
        for _ in range(count):
            if backend.acquire("ch", spec) == 0.0:
                granted += 1
        out_queue.put(granted)
    finally:
        backend.close()


class TestArbitraryRateLimitPeriods:
    def test_numeric_and_timedelta_periods(self) -> None:
        r_num = RateLimit(600, 300, burst=600)
        r_td = RateLimit(600, timedelta(minutes=5), burst=600)
        assert r_num.period_seconds == 300.0
        assert r_td.period_seconds == 300.0
        assert r_num.per_second == pytest.approx(2.0)
        assert r_td.per_second == pytest.approx(2.0)
        assert RateLimit(10, "second").period_seconds == 1.0
        assert RateLimit(60, "minute").period_seconds == 60.0
        assert RateLimit(3600, "hour").period_seconds == 3600.0

    def test_validation_rejects_invalid_periods_and_bools(self) -> None:
        for bad_per in (
            0,
            -5,
            float("nan"),
            float("inf"),
            True,
            "day",
            timedelta(0),
            timedelta(seconds=-1),
        ):
            with pytest.raises(ValueError, match="RateLimit per"):
                RateLimit(10, bad_per)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="RateLimit count"):
            RateLimit(True, "second")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="RateLimit burst"):
            RateLimit(10, "second", burst=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="RateLimit rate"):
            RateLimit(1e308, 1e-308)
        # Subnormal / huge periods that overflow interval or burst_window:
        with pytest.raises(ValueError, match="RateLimit"):
            RateLimit(0.1, 1e308)
        with pytest.raises(ValueError, match="RateLimit"):
            RateLimit(1, 1e308, burst=3)
        with pytest.raises(ValueError, match="RateLimit"):
            RateLimit(10, 10**400)
        with pytest.raises(ValueError, match="RateLimit"):
            RateLimit(10**400, 1)

        # Pickling & hashing with timedelta / numeric periods:
        import pickle

        for spec in (RateLimit(600, 300), RateLimit(600, timedelta(minutes=5))):
            rt = pickle.loads(pickle.dumps(spec))
            assert rt == spec
            assert hash(rt) == hash(spec)

    def test_companies_house_600_per_5_min_window_under_fake_clock(self) -> None:
        """#100 acceptance: 600 per 5 min works with steady (burst=1) and burst=600."""
        # 1. Steady spacing (default burst=1): strictly <= 600 in any 300s window.
        steady_clock = FakeClock()
        steady_lim = Limiter(
            RateLimit(600, timedelta(minutes=5)),
            clock=steady_clock,
        )
        steady_ts: list[float] = []
        res_steady = parallel_map(
            lambda i: steady_ts.append(steady_clock.now()),
            range(605),
            rate_limit=steady_lim,
            clock=steady_clock,
            sequential=True,
        )
        assert res_steady.ok
        assert steady_ts[0] == 0.0
        assert steady_ts[600] == pytest.approx(300.0)
        for i, t in enumerate(steady_ts):
            in_window = sum(1 for u in steady_ts[i:] if u < t + 300.0)
            assert in_window <= 600

        # 2. Full burst (burst=600): admits 600 at t=0, then refills at 600/300s (2/s).
        clock = FakeClock()
        lim = Limiter(RateLimit(600, timedelta(minutes=5), burst=600), clock=clock)
        timestamps: list[float] = []

        res = parallel_map(
            lambda i: timestamps.append(clock.now()),
            range(605),
            rate_limit=lim,
            clock=clock,
            sequential=True,
        )
        assert res.ok
        assert timestamps[:600] == [0.0] * 600
        assert timestamps[600] == pytest.approx(0.5)
        assert timestamps[604] == pytest.approx(2.5)

    def test_keyed_limiter_accepts_arbitrary_period(self) -> None:
        clock = FakeClock()
        lim = KeyedLimiter(
            key=lambda x: "host",
            rate=RateLimit(2, timedelta(seconds=10)),
            clock=clock,
        )
        ts: list[float] = []
        res = parallel_map(
            lambda x: ts.append(clock.now()),
            range(3),
            rate_limit=lim,
            clock=clock,
            sequential=True,
        )
        assert res.ok
        assert ts == [0.0, 5.0, 10.0]

    def test_sqlite_backend_two_process_arbitrary_period(self, tmp_path: Path) -> None:
        """#100 acceptance: two processes sharing SqliteLimiterBackend cap at burst."""
        db = tmp_path / "ch.db"
        ctx = multiprocessing.get_context("spawn")
        q: multiprocessing.Queue[int] = ctx.Queue()
        p1 = ctx.Process(target=_acquire_worker, args=(str(db), 5, q))
        p2 = ctx.Process(target=_acquire_worker, args=(str(db), 5, q))
        p1.start()
        p2.start()
        p1.join(timeout=15)
        p2.join(timeout=15)
        assert p1.exitcode == 0
        assert p2.exitcode == 0
        total_immediate = q.get(timeout=5) + q.get(timeout=5)
        # Bucket capacity is 6 per 60s across both processes: at most 6 immediate.
        assert total_immediate == 6
