"""Sync engine public entrypoints: parallel_map, parallel_starmap, parallel_iter.

Simple, explicit parallel execution over ``concurrent.futures``. No magic
type detection, no global config singletons, no enterprise astronautics.

TWIN FILE: ``aio.py`` mirrors the engines here in async form, and the
duplication is deliberate — a shared-ledger extraction was designed,
adversarially reviewed, and *held* (see
``docs/development/plans/v0.6-ledger-refactor.md``). The implementation
lives in ``_sync_exec.py``, ``_sync_collected.py``, and ``_sync_stream.py``;
an engine fix there almost always needs its mirror in ``_async_exec.py`` /
``_async_drivers.py``.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any, TypedDict

from ._procexec import _call_resolved_args, _resolve_process_target
from ._run import (
    StopOn,
    _validate_max_deferrals,
    _validate_max_errors,
    _validate_stop_on,
    _validate_timeout,
)
from ._sync_collected import _SequentialCollectedRun, _SyncCollectedRun
from ._sync_exec import (
    ExecutorType as ExecutorType,
)
from ._sync_exec import (
    InterruptMode as InterruptMode,
)
from ._sync_exec import (
    _interrupt_context,
    _is_interpreter_executor,
    _is_thread_like_executor,
    _reject_interpreter_main_target,
    _validate_clock,
    _validate_common,
    _validate_interrupt,
    _validate_worker_options,
)
from ._sync_stream import _sequential_iter, _SyncStreamRun
from .breaker import KeyedBreaker
from .checkpoint import CheckpointBackend
from .clock import Clock
from .limiter import KeyedLimiter, Limiter
from .policies import RateLimit, Retry
from .result import ItemResult, ParallelResult
from .stop import StopToken


class SyncMapOptions(TypedDict, total=False):
    """Per-call options of ``parallel_map`` — the decorator ``.map()``
    surface. Declared to match the engine signature (the source of
    truth); ``typing_assertions.py`` keeps them honest. An *unpassed*
    key inherits the decorator default; a key passed explicitly — even
    as ``None`` — overrides it (v0.8)."""

    workers: int | None
    executor: ExecutorType
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None
    timeout: float | None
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
    interrupt: InterruptMode
    breaker: KeyedBreaker | None
    clock: Clock | None
    max_deferrals: int
    sequential: bool | None
    worker_init: Callable[[], None] | None
    max_tasks_per_worker: int | None


class SyncStarmapOptions(TypedDict, total=False):
    """Per-call options of ``parallel_starmap`` (no checkpoint)."""

    workers: int | None
    executor: ExecutorType
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None
    timeout: float | None
    on_progress: Callable[[int, int], None] | None
    on_result: Callable[[ItemResult[Any]], None] | None
    window_size: int | None
    retry: Retry | None
    item_key: Callable[[tuple[Any, ...]], str | int | bytes] | None
    max_errors: int | None
    stop_on: StopOn | None
    stop: StopToken | None
    drain: float | None
    interrupt: InterruptMode
    breaker: KeyedBreaker | None
    clock: Clock | None
    max_deferrals: int
    sequential: bool | None
    worker_init: Callable[[], None] | None
    max_tasks_per_worker: int | None


class SyncStreamOptions(TypedDict, total=False):
    """Per-call options of ``parallel_iter`` — the ``.stream()`` surface."""

    workers: int | None
    executor: ExecutorType
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None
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
    sequential: bool | None
    worker_init: Callable[[], None] | None
    max_tasks_per_worker: int | None


def _validate_collected_map_args(
    *,
    workers: int | None,
    executor: ExecutorType,
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None,
    timeout: float | None,
    window_size: int | None,
    retry: Retry | None,
    checkpoint: str | Path | CheckpointBackend | None,
    checkpoint_key: Callable[..., str | int | bytes] | None,
    checkpoint_version: Any,
    max_errors: int | None,
    stop_on: StopOn | None,
    drain: float | None,
    interrupt: InterruptMode,
    breaker: KeyedBreaker | None,
    clock: Clock | None,
    max_deferrals: int,
    sequential: bool,
    worker_init: Callable[[], None] | None,
    max_tasks_per_worker: int | None,
) -> None:
    _validate_common(workers, executor, window_size, timeout)
    _validate_max_errors(max_errors)
    _validate_max_deferrals(max_deferrals)
    _validate_stop_on(stop_on)
    _validate_timeout(drain, "drain")
    _validate_interrupt(interrupt)
    _validate_clock(clock, executor, sequential, retry, rate_limit, breaker)
    if not sequential:
        _validate_worker_options(executor, worker_init, max_tasks_per_worker, workers)
        if breaker is not None and not _is_thread_like_executor(executor):
            raise ValueError(
                f"breaker= is only supported with executor='thread' or "
                f"sequential=True, got executor={executor!r}"
            )
    if checkpoint_version is not None and checkpoint is None:
        raise ValueError("checkpoint_version requires checkpoint=")
    if checkpoint_key is not None and checkpoint is None:
        raise ValueError("checkpoint_key requires checkpoint= to be set")


def parallel_map[T, R](
    fn: Callable[[T], R],
    items: Iterable[T],
    *,
    workers: int | None = None,
    executor: ExecutorType = "thread",
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None = None,
    timeout: float | None = None,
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
    interrupt: InterruptMode = "raise",
    breaker: KeyedBreaker | None = None,
    clock: Clock | None = None,
    max_deferrals: int = 12,
    sequential: bool = False,
    worker_init: Callable[[], None] | None = None,
    max_tasks_per_worker: int | None = None,
) -> ParallelResult[R]:
    """Execute *fn* over *items* in parallel, returning ordered results.

    Note: there is deliberately no ``task_timeout`` here — Python threads
    cannot be cancelled mid-execution. Use ``timeout=`` for a total
    wall-clock limit, put timeouts inside your function, or use
    ``async_parallel_map`` for per-task timeouts.

    Args:
        fn: Function applied to each item.
        items: Any iterable (list, generator, range, …).
        workers: Parallel workers (default ``min(32, cpu_count+4)`` for
            threads, ``cpu_count()`` for processes).
        executor: ``"thread"``, ``"process"``, ``"interpreter"`` (3.14+), or a
            caller-owned ``concurrent.futures.Executor`` instance (borrowed;
            not shut down by Pyarallel).
        rate_limit: ``RateLimit``, float ops/s, ``Limiter``, ``KeyedLimiter``,
            or ``Bulkhead``.
        timeout: Total wall-clock timeout in seconds; unfinished sized slots
            get ``TimeoutError``, unsized inputs return a shorter result.
        on_progress: ``callback(completed, total)`` fired after each task.
        on_result: ``callback(item_result)`` fired on the driver thread in
            completion order; checkpoint hits report ``attempts=0``.
        window_size: Admission window bounding in-flight items (default
            ``2 × workers``); input is consumed lazily.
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
        stop: Cooperative ``StopToken`` latch; any early stop flips it.
        drain: Bounded seconds to let already-running items finish on stop.
        interrupt: ``"raise"`` or ``"stop"`` (first Ctrl-C stops/drains
            cooperatively on the main thread; second raises).
        breaker: Per-target ``KeyedBreaker`` (thread / sequential only).
        clock: Injectable ``Clock`` (e.g. ``pyarallel.testing.FakeClock``).
        max_deferrals: Max ``Defer`` raises per item before ``Starved``.
        sequential: Run inline in the calling thread (debug mode).
        worker_init: Run once per worker before taking tasks.
        max_tasks_per_worker: Recycle process workers after N tasks.

    Returns:
        ``ParallelResult`` — acts like a list when all tasks succeed.
    """
    _validate_collected_map_args(
        workers=workers,
        executor=executor,
        rate_limit=rate_limit,
        timeout=timeout,
        window_size=window_size,
        retry=retry,
        checkpoint=checkpoint,
        checkpoint_key=checkpoint_key,
        checkpoint_version=checkpoint_version,
        max_errors=max_errors,
        stop_on=stop_on,
        drain=drain,
        interrupt=interrupt,
        breaker=breaker,
        clock=clock,
        max_deferrals=max_deferrals,
        sequential=sequential,
        worker_init=worker_init,
        max_tasks_per_worker=max_tasks_per_worker,
    )

    with _interrupt_context(stop, interrupt) as effective_stop:
        if sequential:
            return _SequentialCollectedRun(
                fn,
                items,
                rate_limit=rate_limit,
                timeout=timeout,
                on_progress=on_progress,
                on_result=on_result,
                retry=retry,
                item_key=item_key,
                checkpoint=checkpoint,
                checkpoint_key=checkpoint_key,
                checkpoint_version=checkpoint_version,
                max_errors=max_errors,
                stop_on=stop_on,
                stop=effective_stop,
                caller_stop=stop,
                breaker=breaker,
                clock=clock,
                max_deferrals=max_deferrals,
                worker_init=worker_init,
            ).run()

        return _SyncCollectedRun(
            fn,
            items,
            workers=workers,
            executor=executor,
            rate_limit=rate_limit,
            timeout=timeout,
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
            stop=effective_stop,
            caller_stop=stop,
            drain=drain,
            sigint_stop=interrupt == "stop",
            breaker=breaker,
            clock=clock,
            max_deferrals=max_deferrals,
            worker_init=worker_init,
            max_tasks_per_worker=max_tasks_per_worker,
        ).run()


def _apply_star(fn: Callable[..., Any], args: tuple[Any, ...]) -> Any:
    """Call ``fn(*args)`` — module-level so the partial pickles iff *fn* does."""
    return fn(*args)


def parallel_starmap[R](
    fn: Callable[..., R],
    items: Iterable[tuple[Any, ...]],
    *,
    workers: int | None = None,
    executor: ExecutorType = "thread",
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None = None,
    timeout: float | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    on_result: Callable[[ItemResult[R]], None] | None = None,
    window_size: int | None = None,
    retry: Retry | None = None,
    item_key: Callable[[tuple[Any, ...]], str | int | bytes] | None = None,
    max_errors: int | None = None,
    stop_on: StopOn | None = None,
    stop: StopToken | None = None,
    drain: float | None = None,
    interrupt: InterruptMode = "raise",
    breaker: KeyedBreaker | None = None,
    clock: Clock | None = None,
    max_deferrals: int = 12,
    sequential: bool = False,
    worker_init: Callable[[], None] | None = None,
    max_tasks_per_worker: int | None = None,
) -> ParallelResult[R]:
    """Like ``parallel_map`` but unpacks each item as ``fn(*args)``.

    ``item_key`` receives the original source tuple before unpacking.

    Example::

        def add(a, b): return a + b
        parallel_starmap(add, [(1, 2), (3, 4)])  # [3, 7]
    """
    target: Callable[[tuple[Any, ...]], R]
    if not _is_thread_like_executor(executor):
        resolved = _resolve_process_target(fn)
        if _is_interpreter_executor(executor) and not sequential:
            _reject_interpreter_main_target(fn, resolved)
        if resolved is not None:
            module_name, qualname = resolved
            target = functools.partial(
                _call_resolved_args,
                module_name=module_name,
                qualname=qualname,
            )
        else:
            target = functools.partial(_apply_star, fn)
    else:
        target = functools.partial(_apply_star, fn)

    return parallel_map(
        target,
        items,
        workers=workers,
        executor=executor,
        rate_limit=rate_limit,
        timeout=timeout,
        on_progress=on_progress,
        on_result=on_result,
        window_size=window_size,
        retry=retry,
        item_key=item_key,
        max_errors=max_errors,
        stop_on=stop_on,
        stop=stop,
        drain=drain,
        interrupt=interrupt,
        breaker=breaker,
        clock=clock,
        max_deferrals=max_deferrals,
        sequential=sequential,
        worker_init=worker_init,
        max_tasks_per_worker=max_tasks_per_worker,
    )


def parallel_iter[T, R](
    fn: Callable[[T], R],
    items: Iterable[T],
    *,
    workers: int | None = None,
    executor: ExecutorType = "thread",
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None = None,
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
    sequential: bool = False,
    worker_init: Callable[[], None] | None = None,
    max_tasks_per_worker: int | None = None,
) -> Iterator[ItemResult[R]]:
    """Execute *fn* over *items* in parallel, yielding ``ItemResult`` in
    completion order (or input order with ``ordered=True``).

    Results stream as tasks finish — a bounded window of items is in
    flight at any moment, so memory stays constant and input is consumed
    lazily. Breaking out of the loop closes the generator, stops
    submission, and cancels not-yet-started futures.

    Example::

        for item in parallel_iter(process, huge_list):
            if item.ok:
                db.save(item.value)
            else:
                log_error(item.index, item.error)
    """
    _validate_common(workers, executor, window_size)
    _validate_max_errors(max_errors)
    _validate_max_deferrals(max_deferrals)
    _validate_stop_on(stop_on)
    _validate_clock(clock, executor, sequential, retry, rate_limit)
    if not sequential:
        _validate_worker_options(executor, worker_init, max_tasks_per_worker, workers)

    if sequential:
        yield from _sequential_iter(
            fn,
            items,
            rate_limit=rate_limit,
            retry=retry,
            item_key=item_key,
            on_progress=on_progress,
            max_errors=max_errors,
            stop_on=stop_on,
            stop=stop,
            clock=clock,
            max_deferrals=max_deferrals,
            worker_init=worker_init,
        )
        return

    yield from _SyncStreamRun(
        fn,
        items,
        workers=workers,
        executor=executor,
        rate_limit=rate_limit,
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
        worker_init=worker_init,
        max_tasks_per_worker=max_tasks_per_worker,
    ).run()
