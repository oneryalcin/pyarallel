"""Tests for pluggable LimiterBackend and SqliteLimiterBackend (#60)."""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import sqlite3
import stat
import time
from pathlib import Path

import pytest

from pyarallel import (
    Limiter,
    LimiterBackend,
    RateLimit,
    SqliteLimiterBackend,
    async_parallel_map,
    parallel_map,
)


def _worker_acquire(db_path: str, key: str, duration: float, out_queue) -> None:
    """Child process worker: acquire as many slots as allowed for *duration*s."""
    count = 0
    with SqliteLimiterBackend(db_path) as backend:
        limiter = Limiter(RateLimit(10, "second", burst=2), backend=backend, key=key)
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            remaining = max(0.0, deadline - time.monotonic())
            if limiter.wait(timeout=remaining):
                count += 1
            else:
                break
    out_queue.put(count)


def _worker_pause_check(db_path: str, key: str, ready_q, go_ev, done_q) -> None:
    """Child process worker: measure elapsed time to acquire after parent pause."""
    with SqliteLimiterBackend(db_path) as backend:
        limiter = Limiter(RateLimit(100, "second", burst=1), backend=backend, key=key)
        ready_q.put("ready")
        assert go_ev.wait(timeout=10.0)
        t0 = time.monotonic()
        assert limiter.wait(timeout=5.0)
        done_q.put(time.monotonic() - t0)


class TestSqliteLimiterBackend:
    def test_single_process_pacing_and_burst(self, tmp_path: Path) -> None:
        db = tmp_path / "quota.db"
        with SqliteLimiterBackend(db) as backend:
            limiter = Limiter(
                RateLimit(20, "second", burst=2), backend=backend, key="api"
            )
            t0 = time.monotonic()
            # 2 burst tokens immediate + 3 paced intervals (3 * 0.05s = 0.15s)
            for _ in range(5):
                assert limiter.wait(timeout=2.0)
            elapsed = time.monotonic() - t0
            assert elapsed >= 0.12

    def test_distinct_keys_are_independent(self, tmp_path: Path) -> None:
        db = tmp_path / "quota.db"
        with SqliteLimiterBackend(db) as backend:
            lim_a = Limiter(RateLimit(1, "second", burst=1), backend=backend, key="a")
            lim_b = Limiter(RateLimit(1, "second", burst=1), backend=backend, key="b")
            assert lim_a.wait(timeout=0.5)
            lim_a.pause(5.0)
            # Key B is unaffected by key A's pause.
            assert lim_b.wait(timeout=0.5)

    def test_multi_process_shared_quota_enforced(self, tmp_path: Path) -> None:
        """4 processes sharing one SQLite backend at 10/s (burst=2) for 1.5s
        must stay within the shared budget, not 4x."""
        db = str(tmp_path / "shared.db")
        ctx = multiprocessing.get_context("spawn")
        q = ctx.Queue()
        procs = [
            ctx.Process(target=_worker_acquire, args=(db, "shared", 1.5, q))
            for _ in range(4)
        ]
        for p in procs:
            p.start()
        for p in procs:
            p.join(timeout=15.0)
            assert p.exitcode == 0

        total = sum(q.get(timeout=5.0) for _ in range(4))
        # Ideal over 1.5s at 10/s + burst 2 is ~17; 4 uncoordinated processes
        # would do ~60+. Allow small scheduling slack.
        assert 8 <= total <= 22, f"expected shared ~17 grants, got {total}"

    def test_pause_in_one_process_delays_another_process(self, tmp_path: Path) -> None:
        db = str(tmp_path / "pause.db")
        with SqliteLimiterBackend(db) as backend:
            parent_limiter = Limiter(
                RateLimit(100, "second", burst=1), backend=backend, key="k"
            )
            ctx = multiprocessing.get_context("spawn")
            ready_q = ctx.Queue()
            go_ev = ctx.Event()
            done_q = ctx.Queue()
            p = ctx.Process(
                target=_worker_pause_check, args=(db, "k", ready_q, go_ev, done_q)
            )
            p.start()
            assert ready_q.get(timeout=10.0) == "ready"
            # Pause after the child has spawned so process boot time cannot
            # consume the pause window on slow CI runners.
            parent_limiter.pause(0.4)
            go_ev.set()
            p.join(timeout=10.0)
            assert p.exitcode == 0
            waited = done_q.get(timeout=5.0)
            assert waited >= 0.25

    def test_works_with_parallel_map_and_async_parallel_map(
        self, tmp_path: Path
    ) -> None:
        db = tmp_path / "map.db"
        with SqliteLimiterBackend(db) as backend:
            limiter = Limiter(
                RateLimit(50, "second", burst=2), backend=backend, key="jobs"
            )
            res = parallel_map(lambda x: x * 2, [1, 2, 3], rate_limit=limiter)
            assert res.values() == [2, 4, 6]

    async def test_works_with_async_parallel_map(self, tmp_path: Path) -> None:
        db = tmp_path / "amap.db"
        with SqliteLimiterBackend(db) as backend:
            limiter = Limiter(
                RateLimit(50, "second", burst=2), backend=backend, key="ajobs"
            )

            async def double(x: int) -> int:
                return x * 2

            res = await async_parallel_map(double, [1, 2, 3], rate_limit=limiter)
            assert res.values() == [2, 4, 6]

    def test_fail_closed_when_backend_unavailable(self, tmp_path: Path) -> None:
        """Closed/broken backend must raise, never fall back to unlimited."""
        db = tmp_path / "closed.db"
        backend = SqliteLimiterBackend(db)
        limiter = Limiter(RateLimit(10, "second"), backend=backend, key="k")
        backend.close()
        with pytest.raises(sqlite3.ProgrammingError):
            limiter.wait(timeout=0.5)

    def test_pause_with_burst_grants_only_one_slot_at_deadline(
        self, tmp_path: Path
    ) -> None:
        """Regression: pause() with burst > 1 must leave 1 token at deadline."""
        with SqliteLimiterBackend(tmp_path / "burst-pause.db") as backend:
            limiter = Limiter(RateLimit(5, "second", burst=5), backend=backend, key="k")
            limiter.pause(0.15)
            time.sleep(0.18)
            # Exactly 1 immediate token at deadline, 2nd must wait ~0.2s.
            assert limiter.wait(timeout=0.0)
            assert not limiter.wait(timeout=0.0)

    def test_full_burst_granted_without_ulp_denial(self, tmp_path: Path) -> None:
        """Regression: float64 ULP at unixepoch() must not deny final burst slot."""
        with SqliteLimiterBackend(tmp_path / "ulp.db") as backend:
            limiter = Limiter(RateLimit(5, "second", burst=5), backend=backend, key="k")
            for _ in range(5):
                assert limiter.wait(timeout=0.0)
            assert not limiter.wait(timeout=0.0)

    async def test_wait_async_does_not_block_event_loop_under_contention(
        self, tmp_path: Path
    ) -> None:
        """Regression: backend acquire offloads to thread so event loop ticks."""
        db = tmp_path / "async-lock.db"
        with SqliteLimiterBackend(db, busy_timeout=5.0) as backend:
            limiter = Limiter(RateLimit(10, "second"), backend=backend, key="k")
            blocker = sqlite3.connect(db, isolation_level=None)
            blocker.execute("BEGIN IMMEDIATE")
            ticks = 0
            done = False

            async def ticker() -> None:
                nonlocal ticks
                while not done:
                    ticks += 1
                    await asyncio.sleep(0.02)

            async def release() -> None:
                await asyncio.sleep(0.15)
                blocker.execute("ROLLBACK")
                blocker.close()

            tick_task = asyncio.create_task(ticker())
            rel_task = asyncio.create_task(release())
            try:
                await limiter.wait_async()
            finally:
                done = True
                await tick_task
                await rel_task
            assert ticks >= 3

    @pytest.mark.skipif(os.name == "nt", reason="POSIX file mode bits")
    def test_db_created_with_0600_permissions(self, tmp_path: Path) -> None:
        db = tmp_path / "perm.db"
        with SqliteLimiterBackend(db):
            pass
        assert stat.S_IMODE(db.stat().st_mode) == 0o600

    def test_validation_busy_timeout_memory_and_nonfinite_pause(
        self, tmp_path: Path
    ) -> None:
        for bad in (-1.0, float("nan"), float("inf"), True):
            with pytest.raises(ValueError, match="busy_timeout"):
                SqliteLimiterBackend(tmp_path / "bad.db", busy_timeout=bad)
        with pytest.raises(ValueError, match="filesystem path"):
            SqliteLimiterBackend(":memory:")
        with SqliteLimiterBackend(tmp_path / "p.db") as backend:
            limiter = Limiter(RateLimit(10, "second"), backend=backend, key="k")
            for bad_s in (float("inf"), float("nan")):
                with pytest.raises(ValueError, match="finite"):
                    limiter.pause(bad_s)
            with pytest.raises(NotImplementedError):
                limiter._probe()


class TestCustomBackendProtocol:
    def test_custom_backend_satisfies_protocol_and_fails_closed(self) -> None:
        class BrokenBackend:
            def acquire(self, key: str, rate: RateLimit) -> float:
                raise RuntimeError("redis unreachable")

            def pause(self, key: str, seconds: float) -> None:
                raise RuntimeError("redis unreachable")

        backend = BrokenBackend()
        assert isinstance(backend, LimiterBackend)
        limiter = Limiter(RateLimit(10, "second"), backend=backend, key="k")
        with pytest.raises(RuntimeError, match="redis unreachable"):
            limiter.wait(timeout=0.5)

    def test_validation_rejects_empty_key_and_adaptive_with_backend(
        self, tmp_path: Path
    ) -> None:
        with SqliteLimiterBackend(tmp_path / "v.db") as backend:
            with pytest.raises(ValueError, match="key"):
                Limiter(RateLimit(10, "second"), backend=backend, key="")
            with pytest.raises(ValueError, match="adaptive"):
                Limiter(
                    RateLimit(10, "second"),
                    adaptive=True,
                    backend=backend,
                    key="k",
                )
