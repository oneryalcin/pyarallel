"""Tests for protocol-first extensibility (#87):

1. ``CheckpointBackend`` protocol on ``checkpoint=`` (sync, sequential, async).
2. Caller-supplied ``concurrent.futures.Executor`` on ``executor=``
   (map, starmap, iter).
"""

from __future__ import annotations

import asyncio
import contextvars
import threading
from concurrent.futures import (
    CancelledError,
    Executor,
    Future,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
)
from typing import Any

import pytest

from pyarallel import (
    CheckpointBackend,
    CheckpointError,
    KeyedBreaker,
    KeyedLimiter,
    RateLimit,
    Retry,
    RunStatus,
    StopToken,
    async_parallel_map,
    current_run,
    parallel,
    parallel_iter,
    parallel_map,
    parallel_starmap,
)
from pyarallel.testing import FakeClock


class _MemoryCheckpointBackend:
    """Reference in-memory ``CheckpointBackend`` for tests."""

    def __init__(self) -> None:
        self.task_signature: str | None = None
        self.checkpoint_version: str | None = None
        self.rows: dict[str, tuple[bytes, Any]] = {}
        self.open_calls = 0
        self.close_calls = 0

    def open(self, task_signature: str, checkpoint_version: str | None) -> None:
        self.open_calls += 1
        if self.task_signature is None:
            self.task_signature = task_signature
            self.checkpoint_version = checkpoint_version
            return
        if self.task_signature != task_signature:
            raise CheckpointError("task signature mismatch")
        if self.checkpoint_version != checkpoint_version:
            raise CheckpointError("checkpoint version mismatch")

    def get(self, key: str, fingerprint: bytes) -> tuple[Any] | None:
        entry = self.rows.get(key)
        if entry is None or entry[0] != fingerprint:
            return None
        return (entry[1],)

    def put(self, key: str, fingerprint: bytes, value: Any) -> None:
        self.rows[key] = (fingerprint, value)

    def close(self) -> None:
        self.close_calls += 1


def _square(x: int) -> int:
    return x * x


def _add(a: int, b: int) -> int:
    return a + b


class TestCheckpointBackendProtocol:
    def test_runtime_checkable_protocol(self) -> None:
        backend = _MemoryCheckpointBackend()
        assert isinstance(backend, CheckpointBackend)
        assert not isinstance(object(), CheckpointBackend)

    @pytest.mark.parametrize("sequential", [True, False])
    def test_sync_resume_and_skip_completed_work(self, sequential: bool) -> None:
        backend = _MemoryCheckpointBackend()
        calls: list[int] = []
        should_fail = [True]

        def work(x: int) -> int:
            calls.append(x)
            if x == 2 and should_fail[0]:
                should_fail[0] = False
                raise RuntimeError("transient")
            return x * 10

        first = parallel_map(
            work,
            [1, 2, 3],
            workers=1,
            checkpoint=backend,
            checkpoint_key=lambda x: f"id-{x}",
            checkpoint_version="v1",
            sequential=sequential,
        )
        assert not first.ok
        assert backend.open_calls == 1
        assert backend.close_calls == 1
        assert len(backend.rows) == 2

        calls.clear()
        second = parallel_map(
            work,
            [1, 2, 3],
            workers=1,
            checkpoint=backend,
            checkpoint_key=lambda x: f"id-{x}",
            checkpoint_version="v1",
            sequential=sequential,
        )
        assert second.values() == [10, 20, 30]
        assert calls == [2]  # items 1 and 3 served from backend
        assert backend.open_calls == 2
        assert backend.close_calls == 2

    def test_async_resume_and_none_values(self) -> None:
        backend = _MemoryCheckpointBackend()
        calls: list[int] = []

        async def work(x: int) -> int | None:
            calls.append(x)
            return None if x == 0 else x * 2

        async def _run() -> None:
            r1 = await async_parallel_map(work, [0, 1], checkpoint=backend)
            assert r1.values() == [None, 2]
            assert calls == [0, 1]

            calls.clear()
            r2 = await async_parallel_map(work, [0, 1], checkpoint=backend)
            assert r2.values() == [None, 2]
            assert calls == []

        asyncio.run(_run())

    def test_fail_closed_signature_version_and_malformed_get(self) -> None:
        backend = _MemoryCheckpointBackend()

        def fn_a(x: int) -> int:
            return x + 1

        def fn_b(x: int) -> int:
            return x + 2

        parallel_map(fn_a, [1], checkpoint=backend, checkpoint_version=1)

        with pytest.raises(CheckpointError, match="signature"):
            parallel_map(fn_b, [1], checkpoint=backend, checkpoint_version=1)

        with pytest.raises(CheckpointError, match="version"):
            parallel_map(fn_a, [1], checkpoint=backend, checkpoint_version=2)

        class _BadGetBackend(_MemoryCheckpointBackend):
            def get(self, key: str, fingerprint: bytes) -> Any:
                return 42  # missing 1-tuple wrapper

        with pytest.raises(CheckpointError, match="1-tuple"):
            parallel_map(fn_a, [1], checkpoint=_BadGetBackend(), sequential=True)

        class _BrokenPutBackend(_MemoryCheckpointBackend):
            def put(self, key: str, fingerprint: bytes, value: Any) -> None:
                raise OSError("disk full")

        with pytest.raises(CheckpointError, match="disk full"):
            parallel_map(fn_a, [1], checkpoint=_BrokenPutBackend(), sequential=True)

        with pytest.raises(TypeError, match="CheckpointBackend"):
            parallel_map(fn_a, [1], checkpoint=object())  # type: ignore[arg-type]

    def test_async_backend_methods_fail_closed_and_close_does_not_mask(self) -> None:
        class _AsyncPutBackend(_MemoryCheckpointBackend):
            async def put(self, key: str, fingerprint: bytes, value: Any) -> None:  # type: ignore[override]
                raise AssertionError("never awaited")

        def fn(x: int) -> int:
            return x + 1

        with pytest.raises(CheckpointError, match="synchronous"):
            parallel_map(fn, [1], checkpoint=_AsyncPutBackend(), sequential=True)

        class _BadCloseBackend(_MemoryCheckpointBackend):
            def get(self, key: str, fingerprint: bytes) -> tuple[Any] | None:
                raise OSError("primary read failure")

            def close(self) -> None:
                raise RuntimeError("secondary close failure")

        # Primary read error must NOT be masked by secondary close error.
        with pytest.raises(CheckpointError, match="primary read failure"):
            parallel_map(fn, [1], checkpoint=_BadCloseBackend(), sequential=True)


class _RecordingExecutor(Executor):
    """Minimal custom Executor subclass (not ThreadPoolExecutor) for tests."""

    def __init__(self) -> None:
        self.shutdown_called = False
        self.submits = 0

    def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Future[Any]:
        self.submits += 1
        fut: Future[Any] = Future()
        try:
            fut.set_result(fn(*args, **kwargs))
        except BaseException as exc:
            fut.set_exception(exc)
        return fut

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        self.shutdown_called = True


class TestCallerSuppliedExecutor:
    def test_thread_pool_reused_and_not_shut_down(self) -> None:
        var: contextvars.ContextVar[str] = contextvars.ContextVar("req", default="")
        tok = var.set("trace-42")
        try:
            with ThreadPoolExecutor(max_workers=2, thread_name_prefix="custom") as pool:
                r1 = parallel_map(
                    lambda x: (x * 2, var.get(), threading.current_thread().name),
                    [1, 2, 3],
                    executor=pool,
                )
                assert [v[0] for v in r1.values()] == [2, 4, 6]
                assert all(v[1] == "trace-42" for v in r1.values())
                assert all(v[2].startswith("custom") for v in r1.values())

                # Pool must still be alive and reusable for subsequent runs!
                r2 = parallel_starmap(_add, [(1, 2), (3, 4)], executor=pool)
                assert r2.values() == [3, 7]

                s = list(parallel_iter(lambda x: x + 1, [10, 20], executor=pool))
                assert sorted(r.value for r in s if r.ok) == [11, 21]
        finally:
            var.reset(tok)

    def test_thread_pool_supports_clock_breaker_and_keyed_limiter(self) -> None:
        clock = FakeClock()
        lim = KeyedLimiter(key=lambda x: "k", max_in_flight=1, clock=clock)
        brk = KeyedBreaker(key=lambda x: "k", trip_on=RuntimeError, clock=clock)
        with ThreadPoolExecutor(max_workers=2) as pool:
            res = parallel_map(
                lambda x: x * 3,
                [1, 2, 3],
                executor=pool,
                rate_limit=lim,
                breaker=brk,
                clock=clock,
            )
            assert res.values() == [3, 6, 9]

    def test_borrowed_pool_cancels_pending_on_stop_without_shutdown(self) -> None:
        started = threading.Event()
        release = threading.Event()
        stop = StopToken()

        def slow(x: int) -> int:
            started.set()
            release.wait(timeout=2.0)
            return x

        with ThreadPoolExecutor(max_workers=1) as pool:
            t = threading.Timer(0.05, stop.stop)
            t.start()
            res = parallel_map(slow, range(5), executor=pool, window_size=3, stop=stop)
            t.join()
            assert res.status is RunStatus.CANCELLED
            release.set()
            # Pool must still accept work after cancelled run!
            assert pool.submit(lambda: 99).result(timeout=2.0) == 99

    def test_process_pool_instance_and_custom_executor_subclass(self) -> None:
        with ProcessPoolExecutor(max_workers=2) as ppool:
            res = parallel_map(_square, [2, 3, 4], executor=ppool)
            assert res.values() == [4, 9, 16]
            # Still alive after run:
            assert ppool.submit(_square, 5).result(timeout=5.0) == 25

        custom = _RecordingExecutor()
        res2 = parallel_map(_square, [2, 3], executor=custom)
        assert res2.values() == [4, 9]
        assert custom.submits == 2
        assert custom.shutdown_called is False

        # Non-thread custom executor rejects in-process-only policies:
        with pytest.raises(ValueError, match="clock="):
            parallel_map(_square, [1], executor=custom, clock=FakeClock())
        with pytest.raises(ValueError, match="breaker="):
            parallel_map(
                _square,
                [1],
                executor=custom,
                breaker=KeyedBreaker(key=str, trip_on=RuntimeError),
            )

    def test_pool_lifecycle_kwargs_rejected_with_executor_instance(self) -> None:
        with ThreadPoolExecutor(max_workers=2) as pool:
            with pytest.raises(ValueError, match="workers="):
                parallel_map(lambda x: x, [1], executor=pool, workers=2)
            with pytest.raises(ValueError, match="worker_init="):
                parallel_map(lambda x: x, [1], executor=pool, worker_init=lambda: None)
            with pytest.raises(ValueError, match="max_tasks_per_worker="):
                parallel_map(lambda x: x, [1], executor=pool, max_tasks_per_worker=5)
            with pytest.raises(ValueError, match="workers="):
                list(parallel_iter(lambda x: x, [1], executor=pool, workers=2))
            # sequential=True ignores pool options (debug escape hatch):
            res = parallel_map(
                lambda x: x + 1, [1, 2], executor=pool, workers=2, sequential=True
            )
            assert res.values() == [2, 3]

    def test_borrowed_thread_pool_supports_run_context_keyed_retry_and_decorator(
        self,
    ) -> None:
        """Regression: borrowed ThreadPoolExecutor uses the thread execution path."""
        clock = FakeClock()
        lim = KeyedLimiter(
            key=lambda x: "api", rate=RateLimit(1, "second"), clock=clock
        )
        attempts = 0
        seen_ctx: list[bool] = []
        timestamps: list[float] = []

        def flaky(x: int) -> int:
            nonlocal attempts
            seen_ctx.append(current_run() is not None)
            timestamps.append(clock.now())
            attempts += 1
            if attempts == 1:
                raise ConnectionError("retry me")
            return x * 10

        with ThreadPoolExecutor(max_workers=1) as pool:
            res = parallel_map(
                flaky,
                [5],
                executor=pool,
                rate_limit=lim,
                retry=Retry(
                    attempts=2,
                    backoff=0,
                    jitter=False,
                    wait_from=lambda _e: 1.0,
                    clock=clock,
                ),
                clock=clock,
            )
            assert res.values() == [50]
            assert seen_ctx == [True, True]
            assert timestamps[1] - timestamps[0] >= 1.0

            @parallel(executor=pool)
            def double(x: int) -> int:
                return x * 2

            assert double.map([1, 2, 3]).values() == [2, 4, 6]

    def test_externally_cancelled_future_resolves_without_hanging(self) -> None:
        """Regression: externally cancelled future must not hang collected runs."""

        class _CancelledExecutor(Executor):
            def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Future[Any]:
                fut: Future[Any] = Future()
                fut.cancel()
                return fut

        res = parallel_map(_square, [1, 2], executor=_CancelledExecutor(), timeout=2.0)
        assert res.status is RunStatus.COMPLETED
        assert len(res.failures()) == 2
        assert all(isinstance(err, CancelledError) for _, err in res.failures())
