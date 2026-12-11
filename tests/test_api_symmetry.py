"""Tests for API symmetry: ParallelResult.skipped(), starmap max_errors/stop,
streaming stop=StopToken, and Linux forkserver ProcessPoolExecutor selection."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from typing import Any
from unittest import mock

from pyarallel import (
    Defer,
    KeyedBreaker,
    RunStatus,
    Skipped,
    StopToken,
    async_parallel,
    async_parallel_iter,
    async_parallel_map,
    async_parallel_starmap,
    parallel,
    parallel_iter,
    parallel_map,
    parallel_starmap,
)


class _Refused(Exception):
    pass


def test_parallel_result_skipped_returns_indexed_skipped_entries() -> None:
    breaker = KeyedBreaker(
        key=lambda x: x[0],
        trip_on=lambda e: isinstance(e, _Refused),
        threshold=1,
        within=60.0,
        cooldown=60.0,
    )

    def work(item: tuple[str, int]) -> int:
        host, n = item
        if host == "bad":
            raise _Refused("403")
        return n * 2

    items = [("bad", 0), ("good", 1), ("bad", 2), ("bad", 3), ("good", 4)]
    res = parallel_map(work, items, sequential=True, breaker=breaker)
    assert res.status is RunStatus.COMPLETED
    skipped = res.skipped()
    assert [idx for idx, _ in skipped] == [2, 3]
    assert all(isinstance(err, Skipped) and err.key == "bad" for _, err in skipped)


def test_async_parallel_result_skipped() -> None:
    async def _run() -> list[tuple[int, Skipped]]:
        breaker = KeyedBreaker(
            key=lambda x: x[0],
            trip_on=lambda e: isinstance(e, _Refused),
            threshold=1,
            within=60.0,
            cooldown=60.0,
        )

        async def work(item: tuple[str, int]) -> int:
            if item[0] == "bad":
                raise _Refused("403")
            return item[1]

        res = await async_parallel_map(
            work,
            [("bad", 0), ("bad", 1), ("good", 2)],
            concurrency=1,
            window_size=1,
            breaker=breaker,
        )
        return res.skipped()

    skipped = asyncio.run(_run())
    assert [idx for idx, _ in skipped] == [1]
    assert skipped[0][1].key == "bad"


def test_parallel_starmap_accepts_max_errors_and_stop() -> None:
    def add_or_fail(a: int, b: int) -> int:
        if a < 0:
            raise ValueError("neg")
        return a + b

    r_abort = parallel_starmap(
        add_or_fail,
        [(-1, 1), (-2, 2), (3, 4), (5, 6)],
        sequential=True,
        max_errors=1,
    )
    assert r_abort.status is RunStatus.ABORTED

    token = StopToken()
    token.stop()
    r_cancel = parallel_starmap(
        add_or_fail,
        [(1, 2), (3, 4)],
        workers=2,
        stop=token,
    )
    assert r_cancel.status is RunStatus.CANCELLED

    @parallel(workers=2, max_errors=1)
    def dec_add(a: int, b: int) -> int:
        if a < 0:
            raise ValueError("neg")
        return a + b

    r_dec = dec_add.starmap([(-1, 1), (2, 3)], sequential=True)
    assert r_dec.status is RunStatus.ABORTED


def test_async_parallel_starmap_accepts_max_errors_and_stop() -> None:
    async def _run() -> tuple[RunStatus, RunStatus, RunStatus]:
        async def add_or_fail(a: int, b: int) -> int:
            if a < 0:
                raise ValueError("neg")
            return a + b

        r_abort = await async_parallel_starmap(
            add_or_fail,
            [(-1, 1), (2, 3), (4, 5)],
            concurrency=1,
            window_size=1,
            max_errors=1,
        )
        token = StopToken()
        token.stop()
        r_cancel = await async_parallel_starmap(
            add_or_fail,
            [(1, 2), (3, 4)],
            concurrency=2,
            stop=token,
        )

        @async_parallel(concurrency=1, max_errors=1)
        async def dec_add(a: int, b: int) -> int:
            if a < 0:
                raise ValueError("neg")
            return a + b

        r_dec = await dec_add.starmap([(-1, 1), (2, 3)], window_size=1)
        return r_abort.status, r_cancel.status, r_dec.status

    assert asyncio.run(_run()) == (
        RunStatus.ABORTED,
        RunStatus.CANCELLED,
        RunStatus.ABORTED,
    )


def test_parallel_iter_stop_token_halts_stream_promptly() -> None:
    token = StopToken()
    gate = threading.Event()
    started = threading.Event()

    def work(x: int) -> int:
        started.set()
        gate.wait(timeout=5.0)
        return x

    def trigger_stop() -> None:
        started.wait(timeout=2.0)
        token.stop()

    threading.Thread(target=trigger_stop, daemon=True).start()
    t0 = time.monotonic()
    try:
        items = list(
            parallel_iter(work, range(10), workers=2, window_size=2, stop=token)
        )
        elapsed = time.monotonic() - t0
    finally:
        gate.set()
    assert elapsed < 1.5
    assert len(items) < 10


def test_parallel_iter_sequential_already_stopped_pulls_zero_items() -> None:
    pulled: list[int] = []

    def gen() -> Any:
        for i in range(5):
            pulled.append(i)
            yield i

    token = StopToken()
    token.stop()
    assert list(parallel_iter(lambda x: x, gen(), sequential=True, stop=token)) == []
    assert pulled == []


def test_async_parallel_iter_ordered_same_tick_stop_does_not_hang() -> None:
    async def _run() -> float:
        token = StopToken()

        async def work(x: int) -> int:
            if x == 0:
                await asyncio.sleep(5.0)
                return 0
            token.stop()
            return 1

        t0 = time.monotonic()
        async with contextlib.aclosing(
            async_parallel_iter(
                work, range(5), concurrency=2, window_size=2, ordered=True, stop=token
            )
        ) as stream:
            async for _ in stream:
                pass
        return time.monotonic() - t0

    assert asyncio.run(_run()) < 1.5


def test_async_parallel_iter_defer_sleep_wakes_promptly_on_stop() -> None:
    async def _run() -> float:
        token = StopToken()

        async def work(x: int) -> int:
            raise Defer(until=time.monotonic() + 5.0, reason="later")

        async def stopper() -> None:
            await asyncio.sleep(0.05)
            token.stop()

        stopper_t = asyncio.create_task(stopper())
        t0 = time.monotonic()
        async with contextlib.aclosing(
            async_parallel_iter(work, [1], concurrency=1, stop=token)
        ) as stream:
            async for _ in stream:
                pass
        elapsed = time.monotonic() - t0
        await stopper_t
        return elapsed

    assert asyncio.run(_run()) < 1.5


def test_async_parallel_iter_invalid_items_does_not_leak_stop_callback() -> None:
    async def _run() -> int:
        token = StopToken()

        async def work(x: int) -> int:
            return x

        try:
            async for _ in async_parallel_iter(work, 123, stop=token):  # type: ignore[arg-type]
                pass
        except TypeError:
            pass
        return len(token._callbacks)

    assert asyncio.run(_run()) == 0


def test_parallel_iter_sequential_stop_token_and_max_errors_flips_token() -> None:
    token = StopToken()
    out = list(
        parallel_iter(
            lambda x: 1 / (x - 1),
            range(5),
            sequential=True,
            max_errors=1,
            stop=token,
        )
    )
    assert token.stopped
    assert len(out) == 2


def test_async_parallel_iter_stop_token_wakes_and_cancels_in_flight() -> None:
    async def _run() -> tuple[int, bool, float]:
        token = StopToken()
        cancelled = False
        started = asyncio.Event()

        async def work(x: int) -> int:
            nonlocal cancelled
            started.set()
            try:
                await asyncio.sleep(10.0)
            except asyncio.CancelledError:
                cancelled = True
                raise
            return x

        async def stopper() -> None:
            await started.wait()
            token.stop()

        stopper_task = asyncio.create_task(stopper())
        t0 = time.monotonic()
        got: list[Any] = []
        async with contextlib.aclosing(
            async_parallel_iter(
                work, range(10), concurrency=2, window_size=2, stop=token
            )
        ) as stream:
            async for item in stream:
                got.append(item)
        elapsed = time.monotonic() - t0
        await stopper_task
        return len(got), cancelled, elapsed

    count, was_cancelled, elapsed = asyncio.run(_run())
    assert count == 0
    assert was_cancelled
    assert elapsed < 1.5


def test_make_pool_uses_forkserver_on_linux_when_default_is_fork() -> None:
    from pyarallel import _sync_exec

    fake_ctx = object()
    with (
        mock.patch.object(_sync_exec.sys, "platform", "linux"),
        mock.patch.object(
            _sync_exec.multiprocessing,
            "get_all_start_methods",
            return_value=["fork", "forkserver", "spawn"],
        ),
        mock.patch.object(
            _sync_exec.multiprocessing, "get_start_method", return_value="fork"
        ),
        mock.patch.object(
            _sync_exec.multiprocessing, "get_context", return_value=fake_ctx
        ) as get_ctx,
        mock.patch.object(_sync_exec, "ProcessPoolExecutor") as ppe,
    ):
        _sync_exec._make_pool("process", 2, None, None)
        get_ctx.assert_called_once_with("forkserver")
        assert ppe.call_args.kwargs["mp_context"] is fake_ctx


def test_make_pool_respects_explicit_spawn_start_method_on_linux() -> None:
    from pyarallel import _sync_exec

    with (
        mock.patch.object(_sync_exec.sys, "platform", "linux"),
        mock.patch.object(
            _sync_exec.multiprocessing,
            "get_all_start_methods",
            return_value=["fork", "forkserver", "spawn"],
        ),
        mock.patch.object(
            _sync_exec.multiprocessing, "get_start_method", return_value="spawn"
        ),
        mock.patch.object(_sync_exec.multiprocessing, "get_context") as get_ctx,
        mock.patch.object(_sync_exec, "ProcessPoolExecutor") as ppe,
    ):
        _sync_exec._make_pool("process", 2, None, None)
        get_ctx.assert_not_called()
        assert ppe.call_args.kwargs["mp_context"] is None
