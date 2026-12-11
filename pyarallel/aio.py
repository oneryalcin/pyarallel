"""Async engine: mirror of the sync API.

One windowed collected-map engine plus a streaming twin, both driven by
``asyncio.wait(FIRST_COMPLETED)``; ``asyncio.Semaphore`` caps
concurrency inside the admission window.

TWIN FILE: ``core.py`` mirrors the engines here in sync form — see its
module docstring for why the duplication is deliberate (the ledger
extraction was reviewed and held). An engine fix here almost always
needs its mirror in ``core.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import time
from collections.abc import (
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
)
from pathlib import Path
from typing import Any, TypedDict

from ._run import (
    StopOn,
    _AdmissionQueue,
    _Completion,
    _fill_collected_aftermath,
    _matches_stop_on,
    _progress_total,
    _RunStop,
    _stop_outcome_error,
    _timeout_failure,
    _total_if_known,
    _validate_max_deferrals,
    _validate_max_errors,
    _validate_stop_on,
    _validate_timeout,
)
from .breaker import KeyedBreaker, _format_breaker_reason
from .checkpoint import _open_checkpoint
from .clock import _SYSTEM_CLOCK, Clock
from .context import _CURRENT_RUN, RunContext
from .limiter import KeyedLimiter, KeyType, Limiter, _as_limiter
from .policies import RateLimit, Retry
from .result import (
    _MISSING,
    _PENDING,
    Aborted,
    Cancelled,
    Defer,
    ItemResult,
    ParallelResult,
    RunStatus,
    Skipped,
    _Failure,
    _item_result,
    _Outcome,
    _stored_item_result,
    _validate_item_key,
)
from .stop import StopToken

_SOURCE_EXHAUSTED: Any = object()


async def _pull_once(source: AsyncIterator[Any]) -> Any:
    """One anext as a task-safe coroutine — StopAsyncIteration must not
    cross a Task boundary, so exhaustion travels as a sentinel."""
    try:
        return await anext(source)
    except StopAsyncIteration:
        return _SOURCE_EXHAUSTED


def _aiter_source(items: Iterable[Any] | AsyncIterable[Any]) -> AsyncIterator[Any]:
    """Normalize any source to an async iterator (v0.9).

    Async sources — cursors, paginated API generators — are consumed
    directly, so backpressure reaches all the way to the producer: the
    engine pulls one item as one window slot frees, and a million-row
    cursor never materializes. An object that is both ``Iterable`` and
    ``AsyncIterable`` is consumed async — the async protocol is why
    you'd build such a thing.

    Sync iterables are wrapped; the wrapper's ``anext`` runs the pull
    synchronously (no suspension point added), so admission behavior
    and event-loop blocking are exactly as before.

    Closure contract: an *idle* source is never touched or drained —
    but a pull in progress at a stop/close is cancelled, and that
    cancellation runs the source's ``finally`` (standard asyncio
    pipeline semantics). Final closing is the caller's job
    (``aclosing()``).
    """
    if isinstance(items, AsyncIterable):
        return aiter(items)
    iterator = iter(items)

    async def _wrap() -> AsyncIterator[Any]:
        for item in iterator:
            yield item

    return _wrap()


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
    checkpoint: str | Path | None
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


def _validate_async_stream_args(
    concurrency: int,
    window_size: int | None,
    task_timeout: float | None,
    max_errors: int | None,
    max_deferrals: int,
    stop_on: StopOn | None,
    clock: Clock | None,
    retry: Retry | None,
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None,
) -> None:
    if window_size is not None and window_size < 1:
        raise ValueError(f"window_size must be >= 1, got {window_size}")
    if not isinstance(concurrency, int) or concurrency < 1:
        raise ValueError(f"concurrency must be >= 1, got {concurrency}")
    _validate_timeout(task_timeout, "task_timeout")
    _validate_max_errors(max_errors)
    _validate_max_deferrals(max_deferrals)
    _validate_stop_on(stop_on)
    _validate_async_clock(clock, retry, rate_limit)


def _attach_async_stop(
    run_stop: StopToken,
) -> tuple[asyncio.Event, Callable[[], None], asyncio.Task[Any]]:
    """Bridge a thread-safe ``StopToken`` into an event-loop wakeup task."""
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _wake() -> None:
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(stop_event.set)

    return stop_event, run_stop._register(_wake), asyncio.create_task(stop_event.wait())


async def _detach_async_stop(
    unregister: Callable[[], None] | None,
    stop_task: asyncio.Task[Any] | None,
) -> None:
    """Clean up the ``StopToken`` bridge and cancel its wakeup task."""
    if unregister is not None:
        unregister()
    if stop_task is not None:
        stop_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stop_task


async def _cancel_tasks(tasks: Iterable[asyncio.Task[Any]]) -> None:
    """Cancel and await *tasks*, suppressing cancellation and task errors."""
    task_list = list(tasks)
    for task in task_list:
        task.cancel()
    for task in task_list:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task


async def _sleep_until_or_stop(
    sleep_for: float,
    stop_task: asyncio.Task[Any] | None,
    eff_clock: Clock,
) -> bool:
    """Sleep *sleep_for* seconds, waking on *stop_task*; returns True if stopped."""
    if sleep_for <= 0:
        return False
    if eff_clock is _SYSTEM_CLOCK and stop_task is not None:
        sleep_t = asyncio.create_task(asyncio.sleep(sleep_for))
        try:
            done, _ = await asyncio.wait(
                {sleep_t, stop_task}, return_when=asyncio.FIRST_COMPLETED
            )
            return stop_task in done
        finally:
            if not sleep_t.done():
                sleep_t.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await sleep_t
    await eff_clock.asleep(sleep_for)
    return False


class _VirtualTimeout(Exception):
    """Internal signal that a custom-clock deadline expired inside an async task."""


def _validate_async_clock(
    clock: Clock | None,
    retry: Retry | None,
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None = None,
    breaker: KeyedBreaker | None = None,
) -> None:
    if clock is not None and not isinstance(clock, Clock):
        raise TypeError(
            f"clock= must satisfy the Clock protocol, got {type(clock).__name__}"
        )
    if clock is not None:
        is_clockless_keyed = (
            isinstance(rate_limit, KeyedLimiter)
            and rate_limit._default_rate is None
            and not rate_limit._rate_overrides
        )
        if (
            isinstance(rate_limit, (Limiter, KeyedLimiter))
            and not is_clockless_keyed
            and rate_limit._clock is not clock
        ):
            raise ValueError(
                "clock= does not match the limiter's clock; pass the same "
                "Clock instance to both"
            )
        if retry is not None and retry.clock is not None and retry.clock is not clock:
            raise ValueError(
                "clock= does not match Retry.clock; pass the same Clock "
                "instance to both"
            )
        if breaker is not None and breaker._clock is not clock:
            raise ValueError(
                "clock= does not match KeyedBreaker's clock; pass the same "
                "Clock instance to both"
            )


async def _async_execute_outcome(
    fn: Callable[..., Any],
    item: Any,
    retry: Retry | None = None,
    task_timeout: float | None = None,
    limiter: Limiter | None = None,
    breaker: KeyedBreaker | None = None,
    clock: Clock | None = None,
    deadline: float | None = None,
    stop_on: StopOn | None = None,
    halt: _RunStop | None = None,
    stop: StopToken | None = None,
    stop_event: asyncio.Event | None = None,
    keyed_limiter: KeyedLimiter | None = None,
    keyed_key: KeyType | None = None,
) -> _Outcome:
    """Run one async item to its final outcome, counting attempts and timing.

    Async twin of ``core._execute_outcome``: the clock starts here (queue
    and semaphore wait excluded) and stops at the final success or failure,
    retry backoff sleeps included. Task exceptions travel inside the
    outcome; ``CancelledError`` still propagates.

    Every retry attempt is a fresh API call, so it draws a fresh token from
    the shared *limiter* (the first attempt's token was paid before entry).
    A server-mandated wait (``Retry.wait_from``) also pauses the limiter —
    even on the final attempt, so a 429 from a task that is about to give
    up still slows the rest of the pool.
    """
    attempts = retry.attempts if retry is not None else 1
    last_exc: Exception | None = None
    last_refused = False
    last_fatal = False
    made = 0
    eff_clock: Clock = (
        clock
        if clock is not None
        else (
            retry.clock
            if retry is not None and retry.clock is not None
            else _SYSTEM_CLOCK
        )
    )
    now_fn = time.perf_counter if eff_clock is _SYSTEM_CLOCK else eff_clock.now
    start = now_fn()
    retry_limiter = (
        keyed_limiter._limiter_for_key(keyed_key)
        if keyed_limiter is not None and keyed_key is not None
        else limiter
    )
    if stop is not None and stop.stopped:
        return _Outcome(
            None,
            _stop_outcome_error(halt, "stopped before start"),
            0,
            0.0,
            stopped=True,
        )
    for attempt in range(attempts):
        if attempt > 0:
            if stop is not None and stop.stopped:
                return _Outcome(
                    None,
                    _stop_outcome_error(halt, "stopped before retry"),
                    made,
                    now_fn() - start,
                    stopped=True,
                )
            if retry_limiter is not None:
                if deadline is not None and eff_clock is not _SYSTEM_CLOCK:
                    if not await retry_limiter._wait_async_deadline(deadline):
                        raise _VirtualTimeout
                elif stop_event is not None and eff_clock is _SYSTEM_CLOCK:
                    wait_task = asyncio.create_task(retry_limiter.wait_async())
                    stop_wait = asyncio.create_task(stop_event.wait())
                    try:
                        done, _ = await asyncio.wait(
                            {wait_task, stop_wait},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if wait_task not in done:
                            return _Outcome(
                                None,
                                _stop_outcome_error(
                                    halt, "stopped while waiting to retry"
                                ),
                                made,
                                now_fn() - start,
                                stopped=True,
                            )
                        wait_task.result()
                    finally:
                        for t in (wait_task, stop_wait):
                            if not t.done():
                                t.cancel()
                                with contextlib.suppress(asyncio.CancelledError):
                                    await t
                else:
                    await retry_limiter.wait_async()
                if stop is not None and stop.stopped:
                    return _Outcome(
                        None,
                        _stop_outcome_error(halt, "stopped while waiting to retry"),
                        made,
                        now_fn() - start,
                        stopped=True,
                    )
        made = attempt + 1
        sent_at: float | None = None
        try:
            if retry_limiter is not None:
                sent_at = retry_limiter._clock.now()
            if task_timeout is not None:
                value = await asyncio.wait_for(fn(item), timeout=task_timeout)
            else:
                value = await fn(item)
        except Defer as defer_sig:
            return _Outcome(
                None,
                None,
                made - 1,
                now_fn() - start,
                deferred_until=defer_sig.until,
                deferred_reason=defer_sig.reason,
            )
        except Exception as exc:
            last_exc = exc
            try:
                is_fatal = _matches_stop_on(stop_on, exc)
            except Exception as pred_exc:
                return _Outcome(None, pred_exc, made, now_fn() - start)
            if is_fatal:
                last_fatal = True
                break
            if breaker is not None and breaker._matches_refusal(exc):
                last_refused = True
                break
            if retry is None or not retry._should_retry(exc):
                if (
                    retry_limiter is not None
                    and retry is not None
                    and retry._is_throttle(exc)
                ):
                    retry_limiter._on_throttle(sent_at)
                break
            server_wait = retry._raw_server_wait(exc)
            if retry_limiter is not None and (
                (server_wait is not None and server_wait > 0) or retry._is_throttle(exc)
            ):
                retry_limiter._on_throttle(sent_at)
            if server_wait is not None and server_wait > 0:
                if keyed_limiter is not None and keyed_key is not None:
                    await keyed_limiter._pause_async(keyed_key, server_wait)
                elif limiter is not None:
                    await limiter._pause_async(server_wait)
            if retry._exceeds_max_server_wait(server_wait):
                break  # max_server_wait bounds blocking, never early send
            if attempt < attempts - 1:
                delay = (
                    server_wait if server_wait is not None else retry._delay(attempt)
                )
                if delay > 0:
                    if stop is not None and stop.stopped:
                        return _Outcome(
                            None,
                            _stop_outcome_error(halt, "stopped during retry backoff"),
                            made,
                            now_fn() - start,
                            stopped=True,
                        )
                    if (
                        deadline is not None
                        and eff_clock is not _SYSTEM_CLOCK
                        and eff_clock.now() + delay > deadline
                    ):
                        raise _VirtualTimeout from None
                    if stop_event is not None and eff_clock is _SYSTEM_CLOCK:
                        sleep_task = asyncio.create_task(eff_clock.asleep(delay))
                        stop_wait = asyncio.create_task(stop_event.wait())
                        try:
                            done, _ = await asyncio.wait(
                                {sleep_task, stop_wait},
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if sleep_task not in done:
                                return _Outcome(
                                    None,
                                    _stop_outcome_error(
                                        halt, "stopped during retry backoff"
                                    ),
                                    made,
                                    now_fn() - start,
                                    stopped=True,
                                )
                        finally:
                            for t in (sleep_task, stop_wait):
                                if not t.done():
                                    t.cancel()
                                    with contextlib.suppress(asyncio.CancelledError):
                                        await t
                    else:
                        await eff_clock.asleep(delay)
        else:
            if retry_limiter is not None:
                retry_limiter._on_success()
            return _Outcome(value, None, made, now_fn() - start)
    return _Outcome(
        None,
        last_exc,
        made,
        now_fn() - start,
        refused=last_refused,
        fatal=last_fatal,
    )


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
    checkpoint: str | Path | None = None,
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
        items: Any iterable — sync or async (v0.9). An async source
            (DB cursor, paginated API generator) is consumed directly
            with end-to-end backpressure: one item pulled as one window
            slot frees, nothing materialized. An idle source is never
            touched and a truncated run leaves it un-drained; a pull in
            progress at a stop is cancelled (its ``finally`` runs).
        concurrency: Maximum number of tasks running at once.
        rate_limit: ``RateLimit`` spec, ops-per-second as a number, shared
            ``Limiter``, per-key ``KeyedLimiter``, or ``Bulkhead``.
        timeout: Total wall-clock timeout in seconds for the whole
            operation — the mirror of the sync ``timeout``. On expiry,
            unfinished tasks are cancelled and the result's ``timed_out``
            flag is set; unfinished sized slots are marked with
            ``TimeoutError``, while unsized inputs return a shorter
            result — the source is never drained after a stop.
            Everything that completed keeps its result.
        task_timeout: Per-task timeout in seconds (each individual task).
        on_progress: ``callback(completed, total)`` after each task.
            When ``items`` has no known length, ``total`` is the number
            of items *admitted* so far (one window ahead of
            completions) — it grows as the run progresses, so a
            percentage over it is meaningless; pass a sized input for a
            real total.
        on_result: Synchronous ``callback(item_result)`` after each completed
            item, on the event-loop thread and in completion order. Receives
            success/failure metadata; checkpoint hits report ``attempts=0``.
            Exceptions propagate like ``on_progress``. Use
            ``async_parallel_iter`` when the callback itself must be awaited.
        window_size: The admission window — the maximum number of tasks
            created but not yet resolved (default ``2 × concurrency``).
            It is a memory/lookahead bound, not a chunk size: there are
            no barriers, and input is consumed lazily, one window ahead,
            so generators are never materialized.
        retry: ``Retry`` object for per-item retry with backoff.
        item_key: Application identity for each item (returns str, int, or
            bytes). The key is attached to ``ItemResult`` receipts without
            changing input-order indexing. Duplicate values are allowed. When
            omitted, ``checkpoint_key`` supplies the result key automatically.
        checkpoint: Path to a checkpoint file (created if missing, SQLite).
            Completed item results are stored there; rerunning the same
            call resumes — cached items load from disk, failed and unseen
            items execute. The file is bound to the mapped function's
            identity: resuming with a different function raises
            ``CheckpointError``. Items and results must be picklable; a
            result that cannot be checkpointed aborts the run with
            ``CheckpointError``. Rows are positional by default —
            reordering or inserting inputs forces shifted items to
            recompute; pass ``checkpoint_key`` when inputs evolve.
        checkpoint_key: Stable identity for each item (returns str, int,
            or bytes) — checkpoint rows are then keyed by identity, not
            position. Requires ``checkpoint=``. Duplicate keys raise
            ``CheckpointError``; the item fingerprint check still applies.
        checkpoint_version: Semantic version fence stored in the checkpoint
            header; mismatches raise ``CheckpointError``. Requires
            ``checkpoint=``.
        max_errors: Abort after this many failures (counted after retries
            are exhausted). Because admission is windowed, a dead API
            costs the abort-trigger point plus one window of calls, not
            thousands. Items that never ran are marked with ``Aborted``
            — distinguishable from real failures — and the result's
            ``aborted`` flag is set. The source is never consumed after
            the stop: sized inputs get one ``Aborted`` entry per unseen
            item, unsized inputs return a result covering only the items
            actually pulled.
        stop_on: Tuple of fatal ``Exception`` subclasses or predicate
            ``fn(exc) -> bool``. Matches bypass ``Retry``, abort as
            ``RunStatus.ABORTED``, and set ``result.stop_error``.
        stop: Cooperative ``StopToken`` latch (wakes the event loop
            immediately from any thread; also flipped by any early stop).
        drain: Bounded seconds to let already-running tasks finish on stop
            before cancelling them.
        breaker: Per-target ``KeyedBreaker`` circuit breaker; open keys
            record ``Skipped`` without tripping ``max_errors``.
        clock: Injectable ``Clock`` (e.g. ``pyarallel.testing.FakeClock``)
            for virtual-time tests.
        max_deferrals: Maximum times an item may ``raise Defer(...)`` before
            failing with ``Starved`` (default ``12``).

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


class _AsyncCollectedRun:
    """Mutable state and lifecycle for one ``async_parallel_map`` run.

    Async twin of ``core._SyncCollectedRun``. Holds the admission window,
    ``_AdmissionQueue``, completion FIFO, and cancellation/drain state as
    explicit slots so each phase of the driver is a short, focused method
    rather than nested closures mutating shared locals.
    """

    __slots__ = (
        "fn",
        "keyed",
        "eff_clock",
        "clock",
        "window",
        "semaphore",
        "limiter",
        "timeout",
        "task_timeout",
        "on_progress",
        "on_result",
        "retry",
        "item_key",
        "checkpoint_key",
        "max_errors",
        "stop_on",
        "drain",
        "breaker",
        "max_deferrals",
        "total",
        "source",
        "results",
        "meta",
        "keys",
        "in_flight",
        "started",
        "breaker_probe",
        "keyed_in_flight",
        "aq",
        "max_buffered",
        "max_deferred",
        "item_payloads",
        "completions",
        "completed",
        "failures",
        "source_exhausted",
        "run_stop",
        "run_ctx",
        "halt",
        "deadline",
        "store",
        "stop_event",
        "unregister",
        "stop_task",
    )

    def __init__(
        self,
        fn: Callable[..., Awaitable[Any]],
        items: Iterable[Any] | AsyncIterable[Any],
        *,
        concurrency: int,
        rate_limit: Limiter | KeyedLimiter | RateLimit | float | None,
        timeout: float | None,
        task_timeout: float | None,
        on_progress: Callable[[int, int], None] | None,
        on_result: Callable[[ItemResult[Any]], None] | None,
        window_size: int | None,
        retry: Retry | None,
        item_key: Callable[[Any], str | int | bytes] | None,
        checkpoint: str | Path | None,
        checkpoint_key: Callable[[Any], str | int | bytes] | None,
        checkpoint_version: Any = None,
        max_errors: int | None,
        stop_on: StopOn | None = None,
        stop: StopToken | None = None,
        drain: float | None = None,
        breaker: KeyedBreaker | None = None,
        clock: Clock | None = None,
        max_deferrals: int = 12,
    ) -> None:
        self.fn = fn
        self.keyed = rate_limit if isinstance(rate_limit, KeyedLimiter) else None
        self.clock = clock
        self.eff_clock = (
            clock
            if clock is not None
            else (self.keyed._clock if self.keyed is not None else _SYSTEM_CLOCK)
        )
        self.window = window_size if window_size is not None else 2 * concurrency
        self.semaphore = asyncio.Semaphore(concurrency)
        self.limiter = _as_limiter(rate_limit, clock=clock)
        self.timeout = timeout
        self.task_timeout = task_timeout
        self.on_progress = on_progress
        self.on_result = on_result
        self.retry = retry
        self.item_key = item_key
        self.checkpoint_key = checkpoint_key
        self.max_errors = max_errors
        self.stop_on = stop_on
        self.drain = drain
        self.breaker = breaker
        self.max_deferrals = max_deferrals

        self.total = _total_if_known(items)
        self.source = _aiter_source(items)
        self.results: list[Any] = []
        # Per-index (attempts, duration), grown in lockstep with results.
        # Default (0, 0.0) = "nothing ran this run" (cache hit / truncation
        # placeholder); completion consumption overwrites with the task's receipt.
        self.meta: list[tuple[int, float]] = []
        self.keys: list[str | int | bytes | None] = []
        self.in_flight: dict[asyncio.Task[_Outcome | None], int] = {}
        self.started: set[asyncio.Task[_Outcome | None]] = set()
        self.breaker_probe: dict[int, tuple[str | int | bytes, bool]] = {}
        self.keyed_in_flight: dict[int, KeyType] = {}
        self.aq = _AdmissionQueue()
        self.max_buffered = max(self.window * 64, 4096)
        self.max_deferred = max(self.window * 16, 64)
        self.item_payloads: dict[int, Any] = {}
        self.completions: asyncio.Queue[_Completion] = asyncio.Queue()
        self.completed = 0
        self.failures = 0
        self.source_exhausted = False

        self.run_stop = stop if stop is not None else StopToken()
        self.run_ctx = RunContext(
            limiter=self.limiter, token=self.run_stop, caller_stop=stop
        )
        self.halt = _RunStop(on_stop=self.run_ctx.stop)
        # asyncio.timeout() enforces the deadline at await points only; this
        # mirror of it lets the synchronous cached-admission loop bind too.
        self.deadline = (
            (self.eff_clock.now() + timeout) if timeout is not None else None
        )
        self.store = (
            _open_checkpoint(checkpoint, fn, checkpoint_key, checkpoint_version)
            if checkpoint is not None
            else None
        )
        # StopToken bridge: stop() may arrive from any thread (a signal
        # handler, a watchdog) or from a task calling current_run().stop() /
        # stop_on= — call_soon_threadsafe wakes the driver's wait immediately.
        self.stop_event, self.unregister, self.stop_task = _attach_async_stop(
            self.run_stop
        )

    async def run(self) -> ParallelResult[Any]:
        """Execute the run, handle drain/aftermath, and clean up resources."""
        try:
            if self.run_stop.stopped:
                # Stop beats the clock — same ordering as every sync gate.
                self.halt.stop(RunStatus.CANCELLED)
            elif self.timeout is not None and self.timeout <= 0:
                # Already expired: admit no work (asyncio.timeout alone
                # cancels only at the first suspension point).
                self.halt.stop(RunStatus.TIMED_OUT)
            elif self.timeout is not None and self.eff_clock is _SYSTEM_CLOCK:
                scope = asyncio.timeout(self.timeout)
                try:
                    async with scope:
                        await self._drive()
                except TimeoutError:
                    # Only our own deadline is a timeout-stop. A TimeoutError
                    # raised by the source iterator itself is an input error
                    # and must propagate, not be repackaged as expiry.
                    if not scope.expired():
                        raise
                    self.halt.stop(RunStatus.TIMED_OUT)
            else:
                await self._drive()

            unstarted_indices: list[int] = []
            if self.halt.stopped:
                self._drain_completions()
                if self.drain is not None and self.in_flight:
                    unstarted_indices = await self._drain_in_flight()

            _fill_collected_aftermath(
                self.results,
                self.meta,
                self.keys,
                halt=self.halt,
                timeout=self.timeout,
                total=self.total,
                failures=self.failures,
                max_errors=self.max_errors,
                unresolved=list(self.in_flight.values()) + unstarted_indices,
                deferred_heap=self.aq.deferred_heap,
                key_queues=self.aq.key_queues.values(),
                defer_attempts=self.aq.defer_attempts,
            )
        finally:
            await self._cleanup()

        return ParallelResult(
            self.results,
            status=self.halt.status,
            meta=self.meta,
            keys=self.keys,
            stop_error=self.halt.error,
        )

    def _report(self) -> None:
        if self.on_progress:
            self.on_progress(self.completed, _progress_total(self.total, self.results))

    def _report_result(self, idx: int) -> None:
        if self.on_result:
            attempts, duration = self.meta[idx]
            self.on_result(
                _stored_item_result(
                    idx, self.results[idx], attempts, duration, key=self.keys[idx]
                )
            )

    def _abort_probe(self, idx: int) -> None:
        if self.breaker is not None and idx in self.breaker_probe:
            bkey_p, is_p = self.breaker_probe.pop(idx)
            if is_p:
                self.breaker._on_probe_aborted(bkey_p)

    def _mark_bailout(self, idx: int) -> None:
        if self.halt.timed_out:
            assert self.timeout is not None
            self.results[idx] = _timeout_failure(self.timeout, idx)
        elif self.halt.aborted:
            reason = (
                f"aborted by stop_on ({type(self.halt.error).__name__})"
                if self.halt.error is not None
                else (
                    f"aborted after {self.failures} failures "
                    f"(max_errors={self.max_errors})"
                )
            )
            self.results[idx] = _Failure(Aborted(reason))
        else:
            self.results[idx] = _Failure(Cancelled("cancelled by StopToken"))

    async def _run(
        self, item: Any, idx: int, kkey: KeyType | None = None
    ) -> _Outcome | None:
        """Run one item and enqueue its completion before returning.

        ``asyncio.wait`` returns an unordered set. Enqueuing here, on the
        event-loop thread at the exact end of each task, gives callbacks one
        FIFO shared by live work and checkpoint hits while keeping callback
        execution itself on the driver.
        """
        task = asyncio.current_task()
        assert task is not None
        ctx_token = _CURRENT_RUN.set(self.run_ctx)
        try:
            async with self.semaphore:
                if self.run_stop.stopped:
                    self.completions.put_nowait(
                        _Completion("payload", idx=idx, handle=task)
                    )
                    return None
                virtual_deadline = (
                    self.deadline if self.eff_clock is not _SYSTEM_CLOCK else None
                )
                if (
                    virtual_deadline is not None
                    and self.eff_clock.now() >= virtual_deadline
                ):
                    self.halt.stop(RunStatus.TIMED_OUT)
                    self.completions.put_nowait(
                        _Completion("payload", idx=idx, handle=task)
                    )
                    return None
                if self.limiter:
                    if virtual_deadline is not None:
                        if not await self.limiter._wait_async_deadline(
                            virtual_deadline
                        ):
                            self.halt.stop(RunStatus.TIMED_OUT)
                            self.completions.put_nowait(
                                _Completion("payload", idx=idx, handle=task)
                            )
                            return None
                    else:
                        await self.limiter.wait_async()
                if self.run_stop.stopped:
                    self.completions.put_nowait(
                        _Completion("payload", idx=idx, handle=task)
                    )
                    return None
                if self.drain is not None:
                    self.started.add(task)
                try:
                    outcome = await _async_execute_outcome(
                        self.fn,
                        item,
                        self.retry,
                        task_timeout=self.task_timeout,
                        limiter=self.limiter,
                        breaker=self.breaker,
                        clock=self.clock,
                        deadline=virtual_deadline,
                        stop_on=self.stop_on,
                        halt=self.halt,
                        stop=self.run_stop,
                        stop_event=self.stop_event,
                        keyed_limiter=self.keyed,
                        keyed_key=kkey,
                    )
                except _VirtualTimeout:
                    self.halt.stop(RunStatus.TIMED_OUT)
                    self.completions.put_nowait(
                        _Completion("payload", idx=idx, handle=task)
                    )
                    return None
        except BaseException as exc:
            self.completions.put_nowait(
                _Completion("payload", idx=idx, handle=task, error=exc)
            )
            raise
        finally:
            _CURRENT_RUN.reset(ctx_token)
        self.completions.put_nowait(
            _Completion("payload", idx=idx, handle=task, outcome=outcome)
        )
        if outcome.fatal and outcome.error is not None:
            self.halt.stop(
                RunStatus.ABORTED,
                error=outcome.error,
                message=f"aborted by stop_on ({type(outcome.error).__name__})",
            )
        return outcome

    def _consume_completion(self, event: _Completion) -> None:
        if event.kind == "inline":  # checkpoint hit or breaker skip
            self.completed += 1
            self._report_result(event.idx)
            self._report()
            return

        task = event.handle
        idx = event.idx
        outcome: _Outcome | None = event.outcome
        infrastructure_error = event.error

        if task not in self.in_flight:
            self.started.discard(task)
            return
        self.in_flight.pop(task, None)
        self.started.discard(task)
        if self.keyed is not None and idx in self.keyed_in_flight:
            self.keyed._release(self.keyed_in_flight.pop(idx))
        orig_item = self.item_payloads.pop(idx, _MISSING)

        error: Exception | None
        if infrastructure_error is not None:
            # Mark an infrastructure exception retrieved; task failures from
            # the user function already travel inside _Outcome and never raise.
            task.exception()
            if not isinstance(infrastructure_error, Exception):
                raise infrastructure_error
            error = infrastructure_error
            self.meta[idx] = (1, 0.0)
        elif outcome is None:
            # Bailout before/during execution (virtual-clock timeout or
            # run_stop fired while queued): mark uniformly and release probe.
            self._mark_bailout(idx)
            self._abort_probe(idx)
            return
        elif outcome.deferred_until is not None:
            self._abort_probe(idx)
            starved = self.aq.record_defer(
                idx,
                orig_item,
                outcome.deferred_until,
                outcome.deferred_reason,
                self.max_deferrals,
                attempts=outcome.attempts,
            )
            if starved is not None:
                self.meta[idx] = (self.aq.take_attempts(idx), outcome.duration)
                self.results[idx] = _Failure(starved)
                self.failures += 1
                if self.max_errors is not None and self.failures >= self.max_errors:
                    self.halt.stop(
                        RunStatus.ABORTED,
                        message=(
                            f"aborted after {self.failures} failures "
                            f"(max_errors={self.max_errors})"
                        ),
                    )
                self.completed += 1
                self._report_result(idx)
                self._report()
            return
        else:
            error = outcome.error
            self.meta[idx] = (
                self.aq.take_attempts(idx) + outcome.attempts,
                outcome.duration,
            )

        if error is not None:
            if outcome is not None and outcome.fatal:
                self._abort_probe(idx)
                self.results[idx] = _Failure(error)
                self.failures += 1
                self.halt.stop(
                    RunStatus.ABORTED,
                    error=error,
                    message=f"aborted by stop_on ({type(error).__name__})",
                )
            elif outcome is not None and outcome.stopped:
                self._abort_probe(idx)
                self.results[idx] = _Failure(error)
                self.halt.stop(RunStatus.CANCELLED)
                return
            else:
                if self.breaker is not None and idx in self.breaker_probe:
                    bkey_p, is_p = self.breaker_probe.pop(idx)
                    self.breaker._on_exception(
                        bkey_p,
                        error,
                        is_probe=is_p,
                        refused=outcome.refused if outcome is not None else False,
                    )
                self.results[idx] = _Failure(error)
                self.failures += 1
                if self.max_errors is not None and self.failures >= self.max_errors:
                    self.halt.stop(
                        RunStatus.ABORTED,
                        message=(
                            f"aborted after {self.failures} failures "
                            f"(max_errors={self.max_errors})"
                        ),
                    )
        else:
            assert outcome is not None
            if self.breaker is not None and idx in self.breaker_probe:
                bkey_p, is_p = self.breaker_probe.pop(idx)
                self.breaker._on_success(bkey_p, is_probe=is_p)
            self.results[idx] = outcome.value
            if self.store is not None:
                self.store.put(idx, self.results[idx])
        self.completed += 1
        self._report_result(idx)
        self._report()

    def _drain_completions(self) -> int:
        drained = 0
        while True:
            try:
                event = self.completions.get_nowait()
            except asyncio.QueueEmpty:
                return drained
            self._consume_completion(event)
            drained += 1

    def _launch_item(self, idx: int, item: Any, kkey: KeyType | None) -> bool:
        keyed_held = self.keyed is not None and kkey is not None
        try:
            if self.breaker is not None:
                bkey = self.breaker._extract_key(item)
                allowed, is_probe = self.breaker._admit(bkey)
                if not allowed:
                    if keyed_held:
                        assert self.keyed is not None and kkey is not None
                        keyed_held = False
                        self.keyed._release(kkey)
                    self.results[idx] = _Failure(
                        Skipped(_format_breaker_reason(bkey), key=bkey)
                    )
                    self.completions.put_nowait(_Completion("inline", idx=idx))
                    self._drain_completions()
                    return False
                self.breaker_probe[idx] = (bkey, is_probe)
            self.item_payloads[idx] = item
            if keyed_held:
                assert kkey is not None
                self.keyed_in_flight[idx] = kkey
                keyed_held = False
            task = asyncio.create_task(self._run(item, idx, kkey))
            self.in_flight[task] = idx
            return True
        except BaseException:
            if (
                self.keyed is not None
                and kkey is not None
                and (keyed_held or self.keyed_in_flight.pop(idx, None) is not None)
            ):
                self.keyed._release(kkey)
            raise

    async def _pull_source(self) -> Any:
        """Pull the next item from the source, racing against ``stop_task``.

        Always cancels and awaits the inner ``pull`` task if cancelled (e.g.
        by ``asyncio.timeout``) so the async source never advances after a
        timed-out run returns.
        """
        if self.stop_task is None:
            try:
                return await anext(self.source)
            except StopAsyncIteration:
                return _SOURCE_EXHAUSTED
        pull = asyncio.ensure_future(_pull_once(self.source))
        try:
            race: set[asyncio.Task[Any]] = {pull, self.stop_task}
            await asyncio.wait(race, return_when=asyncio.FIRST_COMPLETED)
            if not pull.done():
                self.halt.stop(RunStatus.CANCELLED)
                return _MISSING
            return pull.result()
        finally:
            if not pull.done():
                pull.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await pull

    async def _submit_next(self, *, allow_pull: bool = True) -> bool:
        self.aq.next_wake = None
        self.aq.has_in_flight_blocked = False
        if self.source_exhausted and not self.aq.has_waiting:
            return False
        if self.run_stop.stopped:
            self.halt.stop(RunStatus.CANCELLED)
            return False
        if self.deadline is not None and self.eff_clock.now() >= self.deadline:
            self.halt.stop(RunStatus.TIMED_OUT)
            return False

        # 1. Re-admit ready deferred items.
        now = self.eff_clock.now()
        while (ready := self.aq.pop_ready(now)) is not None:
            d_idx, d_item = ready
            if self.keyed is not None:
                dk = self.keyed._extract_key(d_item)
                if dk not in self.aq.key_queues:
                    adm, _del = await self.keyed._try_admit_async(dk)
                    if adm:
                        if self._launch_item(d_idx, d_item, dk):
                            return True
                        if self.halt.stopped:
                            return False
                        continue
                self.aq.enqueue_key(dk, d_idx, d_item)
            else:
                if self._launch_item(d_idx, d_item, None):
                    return True
                if self.halt.stopped:
                    return False

        # 2. Check queued keys ONCE per _submit_next call in per-key FIFO order.
        earliest_delay = math.inf
        if self.keyed is not None and self.aq.key_queues:
            for kkey in list(self.aq.key_queues.keys()):
                while kkey in self.aq.key_queues:
                    adm, delay = await self.keyed._try_admit_async(kkey)
                    if adm:
                        q_idx, q_item = self.aq.dequeue_key(kkey)
                        if self._launch_item(q_idx, q_item, kkey):
                            return True
                        if self.halt.stopped:
                            return False
                        continue
                    if math.isinf(delay):
                        self.aq.has_in_flight_blocked = True
                    elif delay < earliest_delay:
                        earliest_delay = delay
                    break

        # 3. Pull from source while we have lookahead room (no O(K*N) rescan).
        while (
            allow_pull
            and not self.source_exhausted
            and (self.keyed is None or self.aq.buffered_count < self.max_buffered)
        ):
            if self.run_stop.stopped:
                self.halt.stop(RunStatus.CANCELLED)
                return False
            if self.deadline is not None and self.eff_clock.now() >= self.deadline:
                self.halt.stop(RunStatus.TIMED_OUT)
                return False

            item = await self._pull_source()
            if item is _MISSING:
                return False
            if item is _SOURCE_EXHAUSTED:
                self.source_exhausted = True
                break

            idx = len(self.results)
            self.results.append(_PENDING)
            self.meta.append((0, 0.0))
            cached: tuple[Any] | None = None
            checkpoint_item_key: str | int | bytes | None = None
            if self.store is not None:
                cached, checkpoint_item_key = self.store.lookup(idx, item)
            if self.item_key is None or self.item_key is self.checkpoint_key:
                key = checkpoint_item_key
            else:
                key = _validate_item_key(self.item_key(item))
            self.keys.append(key)
            if cached is not None:
                self.results[idx] = cached[0]
                self.completions.put_nowait(_Completion("inline", idx=idx))
                self._drain_completions()
                if self.halt.stopped:
                    return False
                continue
            if self.run_stop.stopped:
                self._mark_bailout(idx)
                self.halt.stop(RunStatus.CANCELLED)
                return False
            if self.deadline is not None and self.eff_clock.now() >= self.deadline:
                assert self.timeout is not None
                self.results[idx] = _timeout_failure(self.timeout, idx)
                self.halt.stop(RunStatus.TIMED_OUT)
                return False

            if self.keyed is not None:
                kkey = self.keyed._extract_key(item)
                if kkey not in self.aq.key_queues:
                    adm, delay = await self.keyed._try_admit_async(kkey)
                    if adm:
                        if self._launch_item(idx, item, kkey):
                            return True
                        if self.halt.stopped:
                            return False
                        continue
                    if math.isinf(delay):
                        self.aq.has_in_flight_blocked = True
                    elif delay < earliest_delay:
                        earliest_delay = delay
                self.aq.enqueue_key(kkey, idx, item)
                continue

            if self._launch_item(idx, item, None):
                return True
            if self.halt.stopped:
                return False

        self.aq.update_next_wake(self.eff_clock.now(), earliest_delay)
        return False

    async def _wait_when_idle(self) -> bool:
        """Sleep until deferred/keyed work wakes up. Returns False when done."""
        if not self.aq.has_waiting:
            return False
        if self.aq.has_in_flight_blocked and self.keyed is not None:
            rem_budget = (
                max(0.0, self.deadline - self.eff_clock.now())
                if self.deadline is not None
                else None
            )
            if rem_budget is not None and rem_budget <= 0:
                self.halt.stop(RunStatus.TIMED_OUT)
                return False
            await self.keyed._wait_for_release_async(
                rem_budget, stop_event=self.stop_event
            )
            return True
        if self.aq.next_wake is not None:
            if self.deadline is not None and self.aq.next_wake > self.deadline:
                self.halt.stop(RunStatus.TIMED_OUT)
                return False
            sleep_for = max(0.0, self.aq.next_wake - self.eff_clock.now())
            if await _sleep_until_or_stop(sleep_for, self.stop_task, self.eff_clock):
                self.halt.stop(RunStatus.CANCELLED)
                return False
        return True

    async def _drive(self) -> None:
        while True:
            while not self.halt.stopped and len(self.in_flight) < self.window:
                can_pull = len(self.aq.deferred_heap) < self.max_deferred
                if not can_pull and not self.aq.has_waiting:
                    break
                if not await self._submit_next(allow_pull=can_pull):
                    break
            if self.halt.stopped:
                break
            if not self.in_flight:
                if not await self._wait_when_idle():
                    break
                continue
            assert self.stop_task is not None
            next_completion = asyncio.create_task(self.completions.get())
            wait_to = (
                max(0.0, self.aq.next_wake - self.eff_clock.now())
                if self.aq.next_wake is not None and self.eff_clock is _SYSTEM_CLOCK
                else None
            )
            try:
                done, _pending = await asyncio.wait(
                    {next_completion, self.stop_task},
                    timeout=wait_to,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            except asyncio.CancelledError:
                if next_completion.done() and not next_completion.cancelled():
                    self.completions.put_nowait(next_completion.result())
                raise
            finally:
                if not next_completion.done():
                    next_completion.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await next_completion
            stopped_now = self.stop_task in done
            if next_completion in done:
                self._consume_completion(next_completion.result())
                self._drain_completions()
            if stopped_now:
                self.halt.stop(RunStatus.CANCELLED)
            if (
                self.deadline is not None
                and self.eff_clock.now() >= self.deadline
                and (self.in_flight or self.aq.has_waiting or not self.source_exhausted)
            ):
                self.halt.stop(RunStatus.TIMED_OUT)
            if self.halt.stopped:
                break

    async def _drain_in_flight(self) -> list[int]:
        """Cancel queued tasks and give already-started tasks up to ``drain`` s."""
        assert self.drain is not None
        unstarted_indices: list[int] = []
        to_cancel = [t for t in list(self.in_flight) if t not in self.started]
        for t in to_cancel:
            c_idx = self.in_flight.pop(t)
            unstarted_indices.append(c_idx)
            if self.keyed is not None:
                kkey = self.keyed_in_flight.pop(c_idx, None)
                if kkey is not None:
                    self.keyed._release(kkey)
            t.cancel()
        if to_cancel:
            await asyncio.gather(*to_cancel, return_exceptions=True)
        if self.in_flight and self.drain > 0:
            await asyncio.wait(set(self.in_flight), timeout=self.drain)
        self._drain_completions()
        return unstarted_indices

    async def _cleanup(self) -> None:
        if self.breaker is not None and self.breaker_probe:
            for bkey_p, is_p in list(self.breaker_probe.values()):
                if is_p:
                    self.breaker._on_probe_aborted(bkey_p)
            self.breaker_probe.clear()
        try:
            await _detach_async_stop(self.unregister, self.stop_task)
            await _cancel_tasks(self.in_flight)
        finally:
            if self.keyed is not None:
                self.keyed._release_all(self.keyed_in_flight)
            if self.store is not None:
                self.store.close()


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

    Results stream as tasks finish — a bounded window of items is in
    flight at any moment, so memory stays constant and a straggler delays
    only itself, never the items behind it. Input is consumed lazily,
    exactly one window ahead of the yields; generators are never
    materialized.

    ``window_size`` sets the window: the maximum number of
    started-but-unyielded tasks (default ``2 × concurrency``). It is a
    memory/lookahead bound, not a chunk size — there are no barriers.

    With ``ordered=True`` completed items that arrive early wait in a
    reorder buffer. The window bounds in-flight *plus* buffered
    (``in_flight + buffered <= window``), so memory stays constant even
    when one slow item holds back the stream — admission simply stalls
    until it completes. That stall is backpressure, not a bug.

    ``on_progress`` fires per *completed* item, in completion order —
    with ``ordered=True`` that is decoupled from yield order (item 5 can
    be counted done while item 0 is still unyielded). For unsized inputs
    ``total`` is the number of items consumed from the source so far,
    not the final count.

    ``max_errors`` stops the stream early: once that many failures have
    been yielded (counted after retries are exhausted), admission stops
    and the stream ends — no placeholder items for unseen input. A
    consumer detects the abort by counting error items. With
    ``ordered=True`` the stream still ends only after the Nth failure is
    yielded *in input order* — failures that completed out of order wait
    for the items ahead of them to finish first. Admission has already
    stopped by then, so the extra wait is bounded to the in-flight window
    in *items* — but not in time: a task that never completes blocks the
    ordered stream, exactly as it blocks every other call in this
    library. Put timeouts inside your function (sync) or use
    ``task_timeout`` (async); for the promptest abort on a dead API, use
    the default unordered mode. Completed-but-unyielded successes behind
    the ending failure are discarded — order cannot be preserved and
    delivered past a stop.

    Cleanup requires closing the generator: unlike sync generators,
    ``break`` alone does **not** finalize an async generator promptly —
    Python defers it to the event loop's shutdown. Wrap the stream in
    ``contextlib.aclosing`` (or call ``await stream.aclose()``) to stop
    submission and cancel in-flight tasks the moment you stop consuming::

        async with contextlib.aclosing(async_parallel_iter(fn, items)) as s:
            async for item in s:
                if found(item):
                    break  # aclosing cancels in-flight tasks here

    ``item_key`` is a fast synchronous function evaluated on the event-loop
    thread before task creation. Its ``str``/``int``/``bytes`` value is
    attached to every yielded ``ItemResult``; ``index`` remains the ordering
    field.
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

    keyed = rate_limit if isinstance(rate_limit, KeyedLimiter) else None
    eff_clock = clock or (keyed._clock if keyed is not None else _SYSTEM_CLOCK)
    window = window_size if window_size is not None else 2 * concurrency
    semaphore = asyncio.Semaphore(concurrency)
    limiter = _as_limiter(rate_limit, clock=clock)
    run_stop = stop if stop is not None else StopToken()
    run_ctx = RunContext(limiter=limiter, token=run_stop, caller_stop=stop)
    halt = _RunStop(on_stop=run_ctx.stop)
    stop_event: asyncio.Event | None = None
    unregister: Callable[[], None] | None = None
    stop_task: asyncio.Task[Any] | None = None

    async def _run(item: Any, kkey: KeyType | None = None) -> _Outcome:
        ctx_token = _CURRENT_RUN.set(run_ctx)
        try:
            async with semaphore:
                if limiter:
                    await limiter.wait_async()
                return await _async_execute_outcome(
                    fn,
                    item,
                    retry,
                    task_timeout=task_timeout,
                    limiter=limiter,
                    clock=clock,
                    stop_on=stop_on,
                    halt=halt,
                    stop=run_stop,
                    stop_event=stop_event,
                    keyed_limiter=keyed,
                    keyed_key=kkey,
                )
        finally:
            _CURRENT_RUN.reset(ctx_token)

    total = _total_if_known(items)
    source = _aiter_source(items)
    seen = 0
    completed = 0
    failures = 0
    yielded_failures = 0
    exhausted = False
    in_flight: dict[asyncio.Task[_Outcome], int] = {}
    buffered: dict[int, ItemResult[R]] = {}
    keys: dict[int, str | int | bytes | None] = {}
    keyed_in_flight: dict[int, KeyType] = {}
    aq = _AdmissionQueue()
    max_buffered = max(window * 64, 4096)
    max_deferred = max(window * 16, 64)
    item_payloads: dict[int, Any] = {}
    next_yield = 0

    _EXHAUSTED: Any = object()
    pull: asyncio.Task[Any] | None = None

    async def _pull_once() -> Any:
        try:
            return await anext(source)
        except StopAsyncIteration:
            return _EXHAUSTED

    def _launch_iter_task(idx: int, item: Any, kkey: KeyType | None) -> None:
        item_payloads[idx] = item
        if keyed is not None and kkey is not None:
            keyed_in_flight[idx] = kkey
        in_flight[asyncio.create_task(_run(item, kkey))] = idx

    async def _admit_ready() -> None:
        aq.next_wake = None
        aq.has_in_flight_blocked = False
        if halt.stopped or run_stop.stopped:
            return
        if max_errors is not None and failures >= max_errors:
            return
        now = eff_clock.now()
        while len(in_flight) < window:
            can_slot = len(in_flight) + len(buffered) < window or (
                ordered and next_yield not in buffered
            )
            if not can_slot:
                break
            ready = aq.pop_ready(now)
            if ready is None:
                break
            d_idx, d_item = ready
            if keyed is not None:
                dk = keyed._extract_key(d_item)
                if dk not in aq.key_queues:
                    adm, _del = await keyed._try_admit_async(dk)
                    if adm:
                        _launch_iter_task(d_idx, d_item, dk)
                        continue
                aq.enqueue_key(dk, d_idx, d_item)
            else:
                _launch_iter_task(d_idx, d_item, None)

        earliest_delay = math.inf
        if keyed is not None and aq.key_queues:
            while len(in_flight) < window and aq.key_queues:
                can_slot = len(in_flight) + len(buffered) < window or (
                    ordered and next_yield not in buffered
                )
                if not can_slot:
                    break
                launched_any = False
                earliest_delay = math.inf
                for kkey in list(aq.key_queues.keys()):
                    adm, delay = await keyed._try_admit_async(kkey)
                    if adm:
                        q_idx, q_item = aq.dequeue_key(kkey)
                        _launch_iter_task(q_idx, q_item, kkey)
                        launched_any = True
                        break
                    if math.isinf(delay):
                        aq.has_in_flight_blocked = True
                    elif delay < earliest_delay:
                        earliest_delay = delay
                if not launched_any:
                    break
        aq.update_next_wake(eff_clock.now(), earliest_delay)

    def _maybe_start_pull() -> None:
        nonlocal pull
        if (
            pull is None
            and not exhausted
            and not halt.stopped
            and not run_stop.stopped
            and (max_errors is None or failures < max_errors)
            and len(in_flight) + len(buffered) < window
            and len(aq.deferred_heap) < max_deferred
            and (keyed is None or aq.buffered_count < max_buffered)
        ):
            pull = asyncio.create_task(_pull_once())

    async def _absorb_pull(task: asyncio.Task[Any]) -> None:
        nonlocal pull, seen, exhausted
        pull = None
        item = task.result()
        if item is _EXHAUSTED:
            exhausted = True
            return
        if halt.stopped or run_stop.stopped:
            return
        idx = seen
        seen += 1
        keys[idx] = _validate_item_key(item_key(item)) if item_key is not None else None
        if keyed is not None:
            kkey = keyed._extract_key(item)
            if kkey not in aq.key_queues:
                adm, _delay = await keyed._try_admit_async(kkey)
                if adm:
                    _launch_iter_task(idx, item, kkey)
                    await _admit_ready()
                    _maybe_start_pull()
                    return
            aq.enqueue_key(kkey, idx, item)
            await _admit_ready()
            _maybe_start_pull()
            return
        _launch_iter_task(idx, item, None)
        _maybe_start_pull()

    fatal_indices: set[int] = set()
    fatal_yielded = False

    def _yield_ends_stream(item_result: ItemResult[R]) -> bool:
        nonlocal yielded_failures, fatal_yielded
        if item_result.index in fatal_indices:
            fatal_yielded = True
            return True
        if item_result.ok or max_errors is None:
            return False
        yielded_failures += 1
        if yielded_failures >= max_errors:
            run_ctx.stop()
            return True
        return False

    try:
        stop_event, unregister, stop_task = _attach_async_stop(run_stop)
        if run_stop.stopped:
            return
        _maybe_start_pull()
        while in_flight or pull is not None or aq.has_waiting:
            if not in_flight and pull is None:
                if (
                    halt.stopped
                    or run_stop.stopped
                    or (max_errors is not None and failures >= max_errors)
                ):
                    if ordered:
                        while next_yield in buffered:
                            ordered_result = buffered.pop(next_yield)
                            next_yield += 1
                            yield ordered_result
                            if _yield_ends_stream(ordered_result):
                                return
                    break
                await _admit_ready()
                _maybe_start_pull()
                if not in_flight and pull is None:
                    if not aq.has_waiting:
                        break
                    if aq.has_in_flight_blocked and keyed is not None:
                        await keyed._wait_for_release_async(0.05, stop_event=stop_event)
                    elif aq.next_wake is not None:
                        sleep_for = max(0.0, aq.next_wake - eff_clock.now())
                        if await _sleep_until_or_stop(sleep_for, stop_task, eff_clock):
                            return
                continue
            if run_stop.stopped and not halt.aborted:
                return
            waiting: set[asyncio.Task[Any]] = set(in_flight)
            if pull is not None:
                waiting.add(pull)
            if stop_task is not None and not stop_task.done():
                waiting.add(stop_task)
            wait_to = (
                max(0.0, aq.next_wake - eff_clock.now())
                if aq.next_wake is not None and eff_clock is _SYSTEM_CLOCK
                else None
            )
            done, _pending = await asyncio.wait(
                waiting, timeout=wait_to, return_when=asyncio.FIRST_COMPLETED
            )
            if stop_task is not None and stop_task in done:
                done.discard(stop_task)
                if run_stop.stopped and not halt.aborted and not done:
                    return
            if not done:
                await _admit_ready()
                _maybe_start_pull()
                continue
            if pull is not None and pull in done:
                done.discard(pull)
                await _absorb_pull(pull)
            for task in done:
                idx = in_flight.pop(task)
                if keyed is not None and idx in keyed_in_flight:
                    keyed._release(keyed_in_flight.pop(idx))
                orig_item = item_payloads.pop(idx, _MISSING)
                key = keys.get(idx)
                result: ItemResult[R]
                try:
                    outcome = task.result()
                    if outcome.deferred_until is not None:
                        starved = aq.record_defer(
                            idx,
                            orig_item,
                            outcome.deferred_until,
                            outcome.deferred_reason,
                            max_deferrals,
                            attempts=outcome.attempts,
                        )
                        if starved is None:
                            continue
                        result = ItemResult(
                            idx,
                            error=starved,
                            attempts=aq.take_attempts(idx),
                            duration=outcome.duration,
                            key=key,
                        )
                    elif outcome.stopped and not outcome.fatal:
                        keys.pop(idx, None)
                        aq.clear_defer(idx)
                        continue
                    else:
                        if outcome.fatal and outcome.error is not None:
                            fatal_indices.add(idx)
                            halt.stop(RunStatus.ABORTED, error=outcome.error)
                        result = _item_result(
                            idx, outcome, key=key, extra_attempts=aq.take_attempts(idx)
                        )
                except Exception as exc:
                    result = ItemResult(idx, error=exc, key=key)
                keys.pop(idx, None)
                aq.clear_defer(idx)
                if not result.ok:
                    failures += 1
                completed += 1
                if on_progress:
                    on_progress(completed, total if total is not None else seen)
                if ordered:
                    buffered[idx] = result
                else:
                    yield result
                    if _yield_ends_stream(result):
                        return
                    if run_stop.stopped and not halt.aborted:
                        return
            if ordered:
                while next_yield in buffered:
                    ordered_result = buffered.pop(next_yield)
                    next_yield += 1
                    yield ordered_result
                    if _yield_ends_stream(ordered_result):
                        return
                if run_stop.stopped and not halt.aborted:
                    return
                if fatal_yielded:
                    return
            await _admit_ready()
            _maybe_start_pull()
    finally:
        await _detach_async_stop(unregister, stop_task)
        if pull is not None:
            await _cancel_tasks((pull,))
        await _cancel_tasks(in_flight)
        if keyed is not None:
            keyed._release_all(keyed_in_flight)
