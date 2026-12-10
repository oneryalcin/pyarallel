"""Tests for bounded drain on stop (#55) and graceful Ctrl-C (#56).

Covers:
- Default stop without drain (prompt return even if items hang)
- Bounded ``drain=`` on sync and async collected maps (StopToken, max_errors,
  timeout): running items report their real outcome and land in checkpoints,
  queued items are cancelled before starting, hung items are bounded by drain
- ``interrupt="stop"``: first SIGINT stops cooperatively and drains, second
  SIGINT raises KeyboardInterrupt immediately, previous handler is restored,
  off-main-thread falls back safely, and user ``stop=`` token composes cleanly
- Decorator defaults (``@parallel``, ``@async_parallel``) and validation
"""

from __future__ import annotations

import asyncio
import os
import signal
import threading
import time
from collections.abc import Iterator

import pytest

from pyarallel import (
    Aborted,
    Cancelled,
    RunStatus,
    StopToken,
    async_parallel,
    async_parallel_map,
    parallel,
    parallel_map,
)

RUNNING = 4  # items 0..3 are mid-flight when the stop arrives
TOTAL = 8


class _Job:
    """Items below RUNNING block until released; the rest return at once.

    ``calls`` records every item whose side effect actually happened.
    """

    def __init__(self, *, block: bool = True) -> None:
        self.calls: set[int] = set()
        self._lock = threading.Lock()
        self.all_running = threading.Barrier(RUNNING + 1 if block else 1, timeout=5)
        self.release = threading.Event()
        if not block:
            self.release.set()

    def run(self, i: int) -> int:
        if i < RUNNING:
            self.all_running.wait()
            self.release.wait(timeout=5)
        with self._lock:
            self.calls.add(i)
        return i * 10

    def in_background(self, *steps) -> None:
        """Once items 0..3 are all running, do ``steps`` on another thread."""

        def go() -> None:
            self.all_running.wait()
            for step in steps:
                step()

        threading.Thread(target=go, daemon=True).start()


# checkpoint= refuses callable objects (their state is invisible to it), so
# every run goes through this module-level function.
_current: _Job | None = None


def _run(i: int) -> int:
    assert _current is not None
    return _current.run(i)


@pytest.fixture
def job() -> Iterator[_Job]:
    global _current
    _current = _Job()
    yield _current
    _current.release.set()  # never leave a background thread blocked


def _use(new: _Job) -> _Job:
    global _current
    _current = new
    return new


RELEASE_AFTER_STOP = 0.25


def _pause() -> None:
    time.sleep(RELEASE_AFTER_STOP)


def _succeeded(r) -> set[int]:
    return {i for i, _ in r.successes()}


class TestStopWithoutDrain:
    """Default behavior (drain=None): returns promptly even if items hang."""

    def test_a_stop_returns_promptly_even_if_items_hang(self, job):
        token = StopToken()
        job.in_background(token.stop)  # never released: the items hang

        start = time.monotonic()
        r = parallel_map(_run, range(TOTAL), workers=RUNNING, stop=token)

        assert time.monotonic() - start < 2
        assert r.status is RunStatus.CANCELLED


class TestDrain:
    def test_running_items_report_their_real_outcome(self, job):
        token = StopToken()
        job.in_background(token.stop, _pause, job.release.set)

        r = parallel_map(_run, range(TOTAL), workers=RUNNING, stop=token, drain=5.0)

        assert r.status is RunStatus.CANCELLED
        assert set(range(RUNNING)) <= _succeeded(r)
        assert _succeeded(r) == job.calls
        assert all(isinstance(e, Cancelled) for _, e in r.failures())

    def test_late_completions_are_checkpointed_so_resume_skips_them(
        self, job, tmp_path
    ):
        ckpt = str(tmp_path / "run.ckpt")
        token = StopToken()
        job.in_background(token.stop, _pause, job.release.set)

        parallel_map(
            _run,
            range(TOTAL),
            workers=RUNNING,
            stop=token,
            drain=5.0,
            checkpoint=ckpt,
            checkpoint_version="v1",
        )
        first = set(job.calls)
        assert set(range(RUNNING)) <= first

        resumed = _use(_Job(block=False))
        r = parallel_map(
            _run,
            range(TOTAL),
            workers=RUNNING,
            checkpoint=ckpt,
            checkpoint_version="v1",
        )

        assert r.ok
        assert resumed.calls == set(range(TOTAL)) - first  # nothing paid for twice

    def test_drain_is_bounded_by_its_timeout(self, job):
        token = StopToken()
        job.in_background(token.stop)  # never released: the items hang

        start = time.monotonic()
        r = parallel_map(_run, range(TOTAL), workers=RUNNING, stop=token, drain=0.3)

        assert time.monotonic() - start < 2
        assert len(r.failures()) == TOTAL
        assert all(isinstance(e, Cancelled) for _, e in r.failures())

    def test_drain_on_max_errors_preserves_running_items(self):
        gate = threading.Event()
        started = threading.Event()

        def work(i: int) -> int:
            if i == 0:
                started.wait(timeout=2.0)
                raise ValueError("trigger abort")
            if i == 1:
                started.set()
                gate.wait(timeout=2.0)
                return 10
            return i * 10

        threading.Timer(0.15, gate.set).start()
        r = parallel_map(
            work, range(6), workers=2, window_size=2, max_errors=1, drain=5.0
        )

        assert r.status is RunStatus.ABORTED
        assert _succeeded(r) == {1}
        aborted = [i for i, e in r.failures() if isinstance(e, Aborted)]
        assert aborted == [2, 3, 4, 5]

    def test_drain_on_timeout_preserves_running_items(self, job):
        job.in_background(_pause, job.release.set)

        r = parallel_map(_run, range(TOTAL), workers=RUNNING, timeout=0.1, drain=5.0)

        assert r.status is RunStatus.TIMED_OUT
        assert set(range(RUNNING)) <= _succeeded(r)
        assert _succeeded(r) == job.calls
        assert all(isinstance(e, TimeoutError) for _, e in r.failures())

    async def test_async_drain_lets_started_tasks_finish_and_cancels_queued(
        self, tmp_path
    ):
        ckpt = tmp_path / "async-drain.ckpt"
        token = StopToken()
        started: list[int] = []
        finished: set[int] = set()
        both_running = asyncio.Event()
        release = asyncio.Event()

        async def work(i: int) -> int:
            started.append(i)
            if len(started) == 2:
                both_running.set()
            await release.wait()
            finished.add(i)
            return i * 10

        async def trigger_stop() -> None:
            await both_running.wait()
            token.stop()
            await asyncio.sleep(0.08)
            release.set()

        stopper = asyncio.create_task(trigger_stop())
        try:
            r = await async_parallel_map(
                work,
                range(6),
                concurrency=2,
                window_size=4,
                stop=token,
                drain=5.0,
                checkpoint=ckpt,
                checkpoint_version="v1",
            )
        finally:
            await stopper

        assert r.status is RunStatus.CANCELLED
        assert _succeeded(r) == {0, 1} == finished
        assert started == [0, 1]  # queued tasks 2, 3 never started
        assert all(isinstance(e, Cancelled) for _, e in r.failures())

    async def test_async_drain_is_bounded(self):
        token = StopToken()
        started = asyncio.Event()
        never = asyncio.Event()

        async def hang(i: int) -> int:
            started.set()
            await never.wait()
            return i

        async def trigger_stop() -> None:
            await started.wait()
            token.stop()

        stopper = asyncio.create_task(trigger_stop())
        t0 = time.monotonic()
        try:
            r = await async_parallel_map(
                hang, range(4), concurrency=2, stop=token, drain=0.15
            )
        finally:
            await stopper

        assert time.monotonic() - t0 < 2.0
        assert r.status is RunStatus.CANCELLED
        assert len(r.failures()) == 4

    async def test_async_drain_cancels_tasks_suspended_on_semaphore(self):
        """Regression: queued tasks already inside _run() waiting on semaphore
        must NOT crash async_parallel_map with asyncio.CancelledError."""
        token = StopToken()
        first_started = asyncio.Event()
        release = asyncio.Event()
        started_ids: list[int] = []

        async def work(i: int) -> int:
            started_ids.append(i)
            if i == 0:
                first_started.set()
            await release.wait()
            return i * 10

        async def trigger_stop() -> None:
            await first_started.wait()
            # Yield so queued tasks 1..3 enter _run() and suspend on semaphore.
            await asyncio.sleep(0.02)
            token.stop()
            await asyncio.sleep(0.02)
            release.set()

        stopper = asyncio.create_task(trigger_stop())
        try:
            r = await async_parallel_map(
                work,
                range(6),
                concurrency=1,
                window_size=4,
                stop=token,
                drain=2.0,
            )
        finally:
            await stopper

        assert r.status is RunStatus.CANCELLED
        assert _succeeded(r) == {0}
        assert started_ids == [0]
        assert all(isinstance(e, Cancelled) for _, e in r.failures())

    def test_process_executor_drain_cancels_queued_cleanly(self):
        """Regression: cancelled queued process futures must report
        pyarallel.Cancelled (not concurrent.futures.CancelledError) and must
        not fire on_result for unrun items."""
        token = StopToken()
        seen_results: list[int] = []
        threading.Timer(0.15, token.stop).start()

        r = parallel_map(
            _slow_double,
            range(6),
            workers=1,
            executor="process",
            window_size=4,
            stop=token,
            drain=2.0,
            on_result=lambda item: seen_results.append(item.index),
        )

        assert r.status is RunStatus.CANCELLED
        assert all(isinstance(e, Cancelled) for _, e in r.failures())
        assert set(seen_results) == _succeeded(r)

    def test_drain_zero_behaves_bounded(self, job):
        token = StopToken()
        job.in_background(token.stop)

        t0 = time.monotonic()
        r = parallel_map(_run, range(TOTAL), workers=RUNNING, stop=token, drain=0.0)
        assert time.monotonic() - t0 < 2.0
        assert r.status is RunStatus.CANCELLED


def _ctrl_c() -> None:
    os.kill(os.getpid(), signal.SIGINT)


@pytest.mark.skipif(os.name == "nt", reason="SIGINT via os.kill is POSIX-only")
class TestInterruptStop:
    def test_first_ctrl_c_returns_a_cancelled_result(self, job):
        job.in_background(_ctrl_c, _pause, job.release.set)

        try:
            r = parallel_map(
                _run, range(TOTAL), workers=RUNNING, interrupt="stop", drain=5.0
            )
        except KeyboardInterrupt:
            pytest.fail("the first Ctrl-C escaped instead of stopping the run")

        assert r.status is RunStatus.CANCELLED
        assert set(range(RUNNING)) <= _succeeded(r)
        assert _succeeded(r) == job.calls

    def test_second_ctrl_c_raises_at_once(self, job):
        # Gap must exceed the driver's 0.1 s completion-wait slice so the main
        # thread processes the first SIGINT before the second arrives; POSIX
        # coalesces two pending SIGINTs that land before the handler runs.
        job.in_background(_ctrl_c, lambda: time.sleep(0.25), _ctrl_c)

        start = time.monotonic()
        with pytest.raises(KeyboardInterrupt):
            parallel_map(
                _run, range(TOTAL), workers=RUNNING, interrupt="stop", drain=30.0
            )

        assert time.monotonic() - start < 2  # did not sit out the 30 s drain

    def test_the_previous_sigint_handler_is_restored(self):
        before = signal.getsignal(signal.SIGINT)

        r = parallel_map(_double, range(3), interrupt="stop")

        assert r.ok
        assert signal.getsignal(signal.SIGINT) is before

    def test_ctrl_c_sets_caller_stop_token(self, job):
        user_token = StopToken()
        job.in_background(_ctrl_c, _pause, job.release.set)

        r = parallel_map(
            _run,
            range(TOTAL),
            workers=RUNNING,
            stop=user_token,
            interrupt="stop",
            drain=5.0,
        )

        assert r.status is RunStatus.CANCELLED
        assert user_token.stopped

    def test_off_main_thread_falls_back_cleanly(self):
        out: list[list[int]] = []
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                res = parallel_map(_double, [1, 2, 3], interrupt="stop", drain=1.0)
                out.append(res.values())
            except BaseException as exc:
                errors.append(exc)

        t = threading.Thread(target=worker)
        t.start()
        t.join(timeout=5.0)

        assert not errors
        assert out == [[2, 4, 6]]


class TestValidationAndDecorators:
    @pytest.mark.parametrize("bad", [-1.0, float("nan"), float("inf")])
    def test_invalid_drain_rejected_sync(self, bad: float) -> None:
        with pytest.raises(ValueError, match="drain"):
            parallel_map(_double, [1], drain=bad)

    @pytest.mark.parametrize("bad", [-1.0, float("nan"), float("inf")])
    async def test_invalid_drain_rejected_async(self, bad: float) -> None:
        async def afn(x: int) -> int:
            return x

        with pytest.raises(ValueError, match="drain"):
            await async_parallel_map(afn, [1], drain=bad)

    def test_invalid_interrupt_rejected(self) -> None:
        with pytest.raises(ValueError, match="interrupt"):
            parallel_map(_double, [1], interrupt="ignore")  # type: ignore[arg-type]

    def test_decorator_defaults_and_stream_drop(self) -> None:
        @parallel(workers=2, drain=1.0, interrupt="stop")
        def fn(x: int) -> int:
            return x * 2

        assert fn.map([1, 2, 3]).values() == [2, 4, 6]
        assert sorted(r.value for r in fn.stream([1, 2, 3])) == [2, 4, 6]

    async def test_async_decorator_defaults_and_stream_drop(self) -> None:
        @async_parallel(concurrency=2, drain=1.0)
        async def fn(x: int) -> int:
            return x * 2

        assert (await fn.map([1, 2, 3])).values() == [2, 4, 6]
        streamed = [r.value async for r in fn.stream([1, 2, 3])]
        assert sorted(streamed) == [2, 4, 6]


def _double(x: int) -> int:
    return x * 2


def _slow_double(x: int) -> int:
    time.sleep(0.35)
    return x * 2
