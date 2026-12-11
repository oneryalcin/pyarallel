"""Async engine public entrypoints: map, starmap, and iter.

Mirror of the sync API in ``core.py``. The underlying execution helpers
and slotted drivers live in ``_async_exec.py`` and ``_async_drivers.py``.
"""

from __future__ import annotations

from collections.abc import (
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
)
from pathlib import Path
from typing import Any, TypedDict

from ._async_drivers import _AsyncCollectedRun, _AsyncStreamRun
from ._async_exec import _validate_async_clock, _validate_async_stream_args
from ._run import (
    StopOn,
    _validate_max_deferrals,
    _validate_max_errors,
    _validate_stop_on,
    _validate_timeout,
)
from .breaker import KeyedBreaker
from .checkpoint import CheckpointBackend
from .clock import Clock
from .limiter import KeyedLimiter, Limiter
from .policies import RateLimit, Retry
from .result import ItemResult, ParallelResult
from .stop import StopToken


class AsyncMapOptions(TypedDict, total=False):
    """Per-call options of ``async_parallel_map`` — the async decorator
    ``.map()`` surface. An unpassed key inherits the decorator
    default; an explicitly passed key — even ``None`` — overrides."""

    concurrency: int
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None
    timeout: float | None
    task_timeout: float | None
    on_progress: Callable[[int, int], None] | None
    on_result: Callable[[ItemResult[Any]], None] | None
    window_size: int | None
    retry: Retry | None
    item_key: Callable[[Any], str | int | bytes] | None
    checkpoint: str | Path | CheckpointBackend | None
    checkpoint_key: Callable[[Any], str | int | bytes] | None
    checkpoint_version: str | int | bytes | tuple[str | int | bytes, ...] | None
    max_errors: int | None
    stop_on: StopOn | None
    stop: StopToken | None
    drain: float | None
    breaker: KeyedBreaker | None
    clock: Clock | None
    max_deferrals: int


class AsyncStarmapOptions(TypedDict, total=False):
    """Per-call options of ``async_parallel_starmap`` (no checkpoint)."""

    concurrency: int
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None
    timeout: float | None
    task_timeout: float | None
    on_progress: Callable[[int, int], None] | None
    on_result: Callable[[ItemResult[Any]], None] | None
    window_size: int | None
    retry: Retry | None
    item_key: Callable[[tuple[Any, ...]], str | int | bytes] | None
    max_errors: int | None
    stop_on: StopOn | None
    stop: StopToken | None
    drain: float | None
    breaker: KeyedBreaker | None
    clock: Clock | None
    max_deferrals: int


class AsyncStreamOptions(TypedDict, total=False):
    """Per-call options of ``async_parallel_iter`` — ``.stream()``."""

    concurrency: int
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None
    task_timeout: float | None
    window_size: int | None
    retry: Retry | None
    item_key: Callable[[Any], str | int | bytes] | None
    ordered: bool | None
    on_progress: Callable[[int, int], None] | None
    max_errors: int | None
    stop_on: StopOn | None
    stop: StopToken | None
    clock: Clock | None
    max_deferrals: int


async def async_parallel_map[T, R](
    fn: Callable[[T], Awaitable[R]],
    items: Iterable[T] | AsyncIterable[T],
    *,
    concurrency: int = 4,
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None = None,
    timeout: float | None = None,
    task_timeout: float | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    on_result: Callable[[ItemResult[R]], None] | None = None,
    window_size: int | None = None,
    retry: Retry | None = None,
    item_key: Callable[[T], str | int | bytes] | None = None,
    checkpoint: str | Path | CheckpointBackend | None = None,
    checkpoint_key: Callable[[T], str | int | bytes] | None = None,
    checkpoint_version: str | int | bytes | tuple[str | int | bytes, ...] | None = None,
    max_errors: int | None = None,
    stop_on: StopOn | None = None,
    stop: StopToken | None = None,
    drain: float | None = None,
    breaker: KeyedBreaker | None = None,
    clock: Clock | None = None,
    max_deferrals: int = 12,
) -> ParallelResult[R]:
    """Execute an async *fn* over *items* concurrently.

    Args:
        fn: Async function applied to each item.
        items: Any iterable — sync or async. Async sources are consumed with
            end-to-end backpressure (one item pulled as a window slot frees).
        concurrency: Maximum number of tasks running at once.
        rate_limit: ``RateLimit``, float ops/s, ``Limiter``, ``KeyedLimiter``,
            or ``Bulkhead``.
        timeout: Total wall-clock timeout in seconds; unfinished tasks are
            cancelled and sized slots get ``TimeoutError``.
        task_timeout: Per-task timeout in seconds.
        on_progress: ``callback(completed, total)`` after each task.
        on_result: Synchronous ``callback(item_result)`` on the event-loop
            thread in completion order; checkpoint hits report ``attempts=0``.
        window_size: Admission window bounding created-but-unresolved tasks
            (default ``2 × concurrency``); input is consumed lazily.
        retry: ``Retry`` policy for per-item retries with backoff.
        item_key: Application identity (str, int, or bytes) attached to each
            ``ItemResult``; defaults to ``checkpoint_key`` when omitted.
        checkpoint: Path to a SQLite checkpoint file or a ``CheckpointBackend``
            bound to ``fn``'s identity. Completed results resume across runs.
        checkpoint_key: Stable item identity (str, int, or bytes) for
            order-independent checkpoints; requires ``checkpoint=``.
        checkpoint_version: Semantic version fence stored in the checkpoint
            header; requires ``checkpoint=``.
        max_errors: Abort after this many post-retry failures; unstarted items
            are marked with ``Aborted``.
        stop_on: Fatal exception tuple or predicate; bypasses ``Retry``,
            aborts as ``RunStatus.ABORTED``, sets ``result.stop_error``.
        stop: Cooperative ``StopToken`` latch (thread-safe wakeup; flipped by
            any early stop).
        drain: Bounded seconds to let already-running tasks finish on stop
            before cancelling them.
        breaker: Per-target ``KeyedBreaker``; open keys record ``Skipped``
            without tripping ``max_errors``.
        clock: Injectable ``Clock`` (e.g. ``pyarallel.testing.FakeClock``).
        max_deferrals: Max ``Defer`` raises per item before ``Starved``.

    Returns:
        ``ParallelResult`` — same container as the sync API.
    """
    if window_size is not None and window_size < 1:
        raise ValueError(f"window_size must be >= 1, got {window_size}")
    if not isinstance(concurrency, int) or concurrency < 1:
        raise ValueError(f"concurrency must be >= 1, got {concurrency}")
    _validate_timeout(timeout, "timeout")
    _validate_timeout(task_timeout, "task_timeout")
    _validate_timeout(drain, "drain")
    _validate_max_errors(max_errors)
    _validate_max_deferrals(max_deferrals)
    _validate_stop_on(stop_on)
    _validate_async_clock(clock, retry, rate_limit, breaker)
    if checkpoint_version is not None and checkpoint is None:
        raise ValueError("checkpoint_version requires checkpoint=")
    if checkpoint_key is not None and checkpoint is None:
        raise ValueError("checkpoint_key requires checkpoint= to be set")

    return await _AsyncCollectedRun(
        fn,
        items,
        concurrency=concurrency,
        rate_limit=rate_limit,
        timeout=timeout,
        task_timeout=task_timeout,
        on_progress=on_progress,
        on_result=on_result,
        window_size=window_size,
        retry=retry,
        item_key=item_key,
        checkpoint=checkpoint,
        checkpoint_key=checkpoint_key,
        checkpoint_version=checkpoint_version,
        max_errors=max_errors,
        stop_on=stop_on,
        stop=stop,
        drain=drain,
        breaker=breaker,
        clock=clock,
        max_deferrals=max_deferrals,
    ).run()


async def async_parallel_starmap[R](
    fn: Callable[..., Awaitable[R]],
    items: Iterable[tuple[Any, ...]] | AsyncIterable[tuple[Any, ...]],
    *,
    concurrency: int = 4,
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None = None,
    timeout: float | None = None,
    task_timeout: float | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    on_result: Callable[[ItemResult[R]], None] | None = None,
    window_size: int | None = None,
    retry: Retry | None = None,
    item_key: Callable[[tuple[Any, ...]], str | int | bytes] | None = None,
    max_errors: int | None = None,
    stop_on: StopOn | None = None,
    stop: StopToken | None = None,
    drain: float | None = None,
    breaker: KeyedBreaker | None = None,
    clock: Clock | None = None,
    max_deferrals: int = 12,
) -> ParallelResult[R]:
    """Like ``async_parallel_map`` but unpacks each item as ``fn(*args)``.

    ``item_key`` receives the original source tuple before unpacking.
    """

    async def _unpack(args: tuple[Any, ...]) -> R:
        return await fn(*args)

    return await async_parallel_map(
        _unpack,
        items,
        concurrency=concurrency,
        rate_limit=rate_limit,
        timeout=timeout,
        task_timeout=task_timeout,
        on_progress=on_progress,
        on_result=on_result,
        window_size=window_size,
        retry=retry,
        item_key=item_key,
        max_errors=max_errors,
        stop_on=stop_on,
        stop=stop,
        drain=drain,
        breaker=breaker,
        clock=clock,
        max_deferrals=max_deferrals,
    )


async def async_parallel_iter[T, R](
    fn: Callable[[T], Awaitable[R]],
    items: Iterable[T] | AsyncIterable[T],
    *,
    concurrency: int = 4,
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None = None,
    task_timeout: float | None = None,
    window_size: int | None = None,
    retry: Retry | None = None,
    item_key: Callable[[T], str | int | bytes] | None = None,
    ordered: bool = False,
    on_progress: Callable[[int, int], None] | None = None,
    max_errors: int | None = None,
    stop_on: StopOn | None = None,
    stop: StopToken | None = None,
    clock: Clock | None = None,
    max_deferrals: int = 12,
) -> AsyncIterator[ItemResult[R]]:
    """Execute async *fn* over *items*, yielding ``ItemResult`` in
    completion order (or input order with ``ordered=True``).

    Wrap the stream in ``contextlib.aclosing`` (or call ``await stream.aclose()``)
    when breaking early so in-flight tasks are cancelled promptly::

        async with contextlib.aclosing(async_parallel_iter(fn, items)) as s:
            async for item in s:
                if found(item):
                    break
    """
    _validate_async_stream_args(
        concurrency,
        window_size,
        task_timeout,
        max_errors,
        max_deferrals,
        stop_on,
        clock,
        retry,
        rate_limit,
    )

    driver = _AsyncStreamRun(
        fn,
        items,
        concurrency=concurrency,
        rate_limit=rate_limit,
        task_timeout=task_timeout,
        window_size=window_size,
        retry=retry,
        item_key=item_key,
        ordered=ordered,
        on_progress=on_progress,
        max_errors=max_errors,
        stop_on=stop_on,
        stop=stop,
        clock=clock,
        max_deferrals=max_deferrals,
    )
    try:
        if not driver.start():
            return
        while True:
            batch, finished = await driver.next_batch()
            for item_result in batch:
                yield item_result
                if driver._yield_ends_stream(item_result):
                    return
                if (
                    not driver.ordered
                    and driver.run_stop.stopped
                    and not driver.halt.aborted
                ):
                    return
            if finished:
                return
            if not await driver.after_batch():
                return
    finally:
        await driver.cleanup()
