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
import heapq
import math
import time
from collections import OrderedDict, deque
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
    Starved,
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


def _handle_stream_defer(
    idx: int,
    orig_item: Any,
    key: str | int | bytes | None,
    outcome: _Outcome,
    defer_counts: dict[int, int],
    max_deferrals: int,
    deferred_heap: list[tuple[float, int, Any, int, str]],
) -> ItemResult[Any] | None:
    """Record a deferred stream item; return a ``Starved`` ItemResult if capped."""
    assert outcome.deferred_until is not None
    dcount = defer_counts.get(idx, 0) + 1
    defer_counts[idx] = dcount
    if dcount > max_deferrals:
        return ItemResult(
            idx,
            error=Starved(dcount, outcome.deferred_reason),
            attempts=0,
            duration=outcome.duration,
            key=key,
        )
    heapq.heappush(
        deferred_heap,
        (outcome.deferred_until, idx, orig_item, dcount, outcome.deferred_reason),
    )
    return None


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
                0,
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
            server_wait = retry._server_wait(exc)
            if retry_limiter is not None and (
                (server_wait is not None and server_wait > 0) or retry._is_throttle(exc)
            ):
                retry_limiter._on_throttle(sent_at)
            if server_wait is not None:
                if keyed_limiter is not None and keyed_key is not None:
                    await keyed_limiter._pause_async(keyed_key, server_wait)
                elif limiter is not None:
                    await limiter._pause_async(server_wait)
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
        rate_limit: ``RateLimit`` spec, ops-per-second as a number, or a
            shared ``Limiter`` instance to draw from one budget across
            multiple calls.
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
        max_errors: Abort after this many failures (counted after retries
            are exhausted). Because admission is windowed, a dead API
            costs the abort-trigger point plus one window of calls, not
            thousands. Items that never ran are marked with ``Aborted``
            — distinguishable from real failures — and the result's
            ``aborted`` flag is set. The source is never consumed after
            the stop: sized inputs get one ``Aborted`` entry per unseen
            item, unsized inputs return a result covering only the items
            actually pulled.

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

    return await _async_collected_map(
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
    )


async def _async_collected_map(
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
) -> ParallelResult[Any]:
    """The async collected-map engine: bounded admission through a window.

    Async twin of ``core._collected_map`` — one engine for every
    collected map. Lazy input, at most ``window`` unresolved tasks, the
    source never touched after a stop; the window is also what makes
    ``max_errors`` cheap (abort-trigger plus one window, not thousands
    of upfront task creations).
    """
    keyed = rate_limit if isinstance(rate_limit, KeyedLimiter) else None
    eff_clock = (
        clock
        if clock is not None
        else (keyed._clock if keyed is not None else _SYSTEM_CLOCK)
    )
    window = window_size if window_size is not None else 2 * concurrency
    semaphore = asyncio.Semaphore(concurrency)
    limiter = _as_limiter(rate_limit, clock=clock)
    total = _total_if_known(items)
    source = _aiter_source(items)
    results: list[Any] = []
    # Per-index (attempts, duration), grown in lockstep with results.
    # Default (0, 0.0) = "nothing ran this run" (cache hit / truncation
    # placeholder); completion consumption overwrites with the task's receipt.
    meta: list[tuple[int, float]] = []
    keys: list[str | int | bytes | None] = []
    in_flight: dict[asyncio.Task[_Outcome | None], int] = {}
    started: set[asyncio.Task[_Outcome | None]] = set()
    breaker_probe: dict[int, tuple[str | int | bytes, bool]] = {}
    keyed_in_flight: dict[int, KeyType] = {}
    key_queues: OrderedDict[KeyType, deque[tuple[int, Any]]] = OrderedDict()
    buffered_count = 0
    max_buffered = max(window * 64, 4096)
    deferred_heap: list[tuple[float, int, Any, int, str]] = []
    item_payloads: dict[int, Any] = {}
    defer_counts: dict[int, int] = {}
    next_wake: float | None = None
    has_in_flight_blocked = False
    completions: asyncio.Queue[
        tuple[asyncio.Task[Any] | None, int, _Outcome | None, BaseException | None]
    ] = asyncio.Queue()
    completed = 0
    failures = 0
    source_exhausted = False
    run_stop = stop if stop is not None else StopToken()
    run_ctx = RunContext(limiter=limiter, token=run_stop, caller_stop=stop)
    halt = _RunStop(on_stop=run_ctx.stop)
    # asyncio.timeout() enforces the deadline at await points only; this
    # mirror of it lets the synchronous cached-admission loop bind too.
    deadline = (eff_clock.now() + timeout) if timeout is not None else None

    store = (
        _open_checkpoint(checkpoint, fn, checkpoint_key, checkpoint_version)
        if checkpoint is not None
        else None
    )

    # StopToken bridge: stop() may arrive from any thread (a signal
    # handler, a watchdog) or from a task calling current_run().stop() /
    # stop_on= — call_soon_threadsafe wakes the driver's wait immediately.
    stop_event, unregister, stop_task = _attach_async_stop(run_stop)

    async def _run(item: Any, idx: int, kkey: KeyType | None = None) -> _Outcome | None:
        """Run one item and enqueue its completion before returning.

        ``asyncio.wait`` returns an unordered set. Enqueuing here, on the
        event-loop thread at the exact end of each task, gives callbacks one
        FIFO shared by live work and checkpoint hits while keeping callback
        execution itself on the driver.
        """
        task = asyncio.current_task()
        assert task is not None
        ctx_token = _CURRENT_RUN.set(run_ctx)
        try:
            async with semaphore:
                if run_stop.stopped:
                    completions.put_nowait((task, idx, None, None))
                    return None
                virtual_deadline = deadline if eff_clock is not _SYSTEM_CLOCK else None
                if virtual_deadline is not None and eff_clock.now() >= virtual_deadline:
                    halt.stop(RunStatus.TIMED_OUT)
                    completions.put_nowait((task, idx, None, None))
                    return None
                if limiter:
                    if virtual_deadline is not None:
                        if not await limiter._wait_async_deadline(virtual_deadline):
                            halt.stop(RunStatus.TIMED_OUT)
                            completions.put_nowait((task, idx, None, None))
                            return None
                    else:
                        await limiter.wait_async()
                if run_stop.stopped:
                    completions.put_nowait((task, idx, None, None))
                    return None
                if drain is not None:
                    started.add(task)
                try:
                    outcome = await _async_execute_outcome(
                        fn,
                        item,
                        retry,
                        task_timeout=task_timeout,
                        limiter=limiter,
                        breaker=breaker,
                        clock=clock,
                        deadline=virtual_deadline,
                        stop_on=stop_on,
                        halt=halt,
                        stop=run_stop,
                        stop_event=stop_event,
                        keyed_limiter=keyed,
                        keyed_key=kkey,
                    )
                except _VirtualTimeout:
                    halt.stop(RunStatus.TIMED_OUT)
                    completions.put_nowait((task, idx, None, None))
                    return None
        except BaseException as exc:
            completions.put_nowait((task, idx, None, exc))
            raise
        finally:
            _CURRENT_RUN.reset(ctx_token)
        completions.put_nowait((task, idx, outcome, None))
        if outcome.fatal and outcome.error is not None:
            halt.stop(RunStatus.ABORTED, error=outcome.error)
        return outcome

    def _report() -> None:
        if on_progress:
            on_progress(completed, _progress_total(total, results))

    def _report_result(idx: int) -> None:
        if on_result:
            attempts, duration = meta[idx]
            on_result(
                _stored_item_result(
                    idx, results[idx], attempts, duration, key=keys[idx]
                )
            )

    def _consume_completion(
        event: tuple[
            asyncio.Task[Any] | None,
            int,
            _Outcome | None,
            BaseException | None,
        ],
    ) -> None:
        nonlocal completed, failures
        task, idx, outcome, infrastructure_error = event
        if task is None:  # checkpoint hit
            completed += 1
            _report_result(idx)
            _report()
            return

        if task not in in_flight:
            started.discard(task)
            return
        in_flight.pop(task, None)
        started.discard(task)
        if keyed is not None and idx in keyed_in_flight:
            keyed._release(keyed_in_flight.pop(idx))
        orig_item = item_payloads.pop(idx, _MISSING)
        error: Exception | None
        if infrastructure_error is not None:
            # Mark an infrastructure exception retrieved; task failures from
            # the user function already travel inside _Outcome and never raise.
            task.exception()
            if not isinstance(infrastructure_error, Exception):
                raise infrastructure_error
            error = infrastructure_error
            meta[idx] = (1, 0.0)
        elif outcome is None:
            # Bailout before/during execution (virtual-clock timeout or
            # run_stop fired while queued): mark uniformly and release probe.
            if halt.timed_out:
                assert timeout is not None
                results[idx] = _timeout_failure(timeout, idx)
            elif halt.aborted:
                reason = (
                    f"aborted by stop_on ({type(halt.error).__name__})"
                    if halt.error is not None
                    else f"aborted after {failures} failures (max_errors={max_errors})"
                )
                results[idx] = _Failure(Aborted(reason))
            else:
                results[idx] = _Failure(Cancelled("cancelled by StopToken"))
            if breaker is not None and idx in breaker_probe:
                bkey_p, is_p = breaker_probe.pop(idx)
                if is_p:
                    breaker._on_probe_aborted(bkey_p)
            return
        elif outcome.deferred_until is not None:
            if breaker is not None and idx in breaker_probe:
                bkey_p, is_p = breaker_probe.pop(idx)
                if is_p:
                    breaker._on_probe_aborted(bkey_p)
            dcount = defer_counts.get(idx, 0) + 1
            defer_counts[idx] = dcount
            if dcount > max_deferrals:
                meta[idx] = (0, outcome.duration)
                results[idx] = _Failure(Starved(dcount, outcome.deferred_reason))
                failures += 1
                if max_errors is not None and failures >= max_errors:
                    halt.stop(RunStatus.ABORTED)
                completed += 1
                _report_result(idx)
                _report()
                return
            heapq.heappush(
                deferred_heap,
                (
                    outcome.deferred_until,
                    idx,
                    orig_item,
                    dcount,
                    outcome.deferred_reason,
                ),
            )
            return
        else:
            error = outcome.error
            meta[idx] = (outcome.attempts, outcome.duration)
        if error is not None:
            if outcome is not None and outcome.fatal:
                if breaker is not None and idx in breaker_probe:
                    bkey_p, is_p = breaker_probe.pop(idx)
                    if is_p:
                        breaker._on_probe_aborted(bkey_p)
                results[idx] = _Failure(error)
                failures += 1
                halt.stop(RunStatus.ABORTED, error=error)
            elif outcome is not None and outcome.stopped:
                if breaker is not None and idx in breaker_probe:
                    bkey_p, is_p = breaker_probe.pop(idx)
                    if is_p:
                        breaker._on_probe_aborted(bkey_p)
                results[idx] = _Failure(error)
                halt.stop(RunStatus.CANCELLED)
                return
            else:
                if breaker is not None and idx in breaker_probe:
                    bkey_p, is_p = breaker_probe.pop(idx)
                    breaker._on_exception(
                        bkey_p,
                        error,
                        is_probe=is_p,
                        refused=outcome.refused if outcome is not None else False,
                    )
                results[idx] = _Failure(error)
                failures += 1
                if max_errors is not None and failures >= max_errors:
                    halt.stop(RunStatus.ABORTED)
        else:
            assert outcome is not None
            if breaker is not None and idx in breaker_probe:
                bkey_p, is_p = breaker_probe.pop(idx)
                breaker._on_success(bkey_p, is_probe=is_p)
            results[idx] = outcome.value
            if store is not None:
                store.put(idx, results[idx])
        completed += 1
        _report_result(idx)
        _report()

    def _drain_completions() -> int:
        drained = 0
        while True:
            try:
                event = completions.get_nowait()
            except asyncio.QueueEmpty:
                return drained
            _consume_completion(event)
            drained += 1

    def _launch_async_item(idx: int, item: Any, kkey: KeyType | None) -> bool:
        try:
            if breaker is not None:
                bkey = breaker._extract_key(item)
                allowed, is_probe = breaker._admit(bkey)
                if not allowed:
                    if keyed is not None and kkey is not None:
                        keyed._release(kkey)
                    results[idx] = _Failure(
                        Skipped(_format_breaker_reason(bkey), key=bkey)
                    )
                    completions.put_nowait((None, idx, None, None))
                    _drain_completions()
                    return False
                breaker_probe[idx] = (bkey, is_probe)
            item_payloads[idx] = item
            if keyed is not None and kkey is not None:
                keyed_in_flight[idx] = kkey
            task = asyncio.create_task(_run(item, idx, kkey))
            in_flight[task] = idx
            return True
        except BaseException:
            if keyed is not None and kkey is not None:
                keyed_in_flight.pop(idx, None)
                keyed._release(kkey)
            raise

    async def _submit_next() -> bool:
        nonlocal completed, source_exhausted, buffered_count, next_wake
        nonlocal has_in_flight_blocked
        next_wake = None
        has_in_flight_blocked = False
        if source_exhausted and not deferred_heap and not key_queues:
            return False
        if run_stop.stopped:
            halt.stop(RunStatus.CANCELLED)
            return False
        if deadline is not None and eff_clock.now() >= deadline:
            halt.stop(RunStatus.TIMED_OUT)
            return False

        # 1. Re-admit ready deferred items.
        now = eff_clock.now()
        while deferred_heap and deferred_heap[0][0] <= now:
            _u, d_idx, d_item, _dc, _dr = heapq.heappop(deferred_heap)
            if keyed is not None:
                dk = keyed._extract_key(d_item)
                if dk not in key_queues:
                    adm, _del = await keyed._try_admit_async(dk)
                    if adm:
                        if _launch_async_item(d_idx, d_item, dk):
                            return True
                        if halt.stopped:
                            return False
                        continue
                key_queues.setdefault(dk, deque()).append((d_idx, d_item))
                buffered_count += 1
            else:
                if _launch_async_item(d_idx, d_item, None):
                    return True
                if halt.stopped:
                    return False

        # 2. Check queued keys ONCE per _submit_next call in per-key FIFO order.
        earliest_delay = math.inf
        if keyed is not None and key_queues:
            for kkey in list(key_queues.keys()):
                while kkey in key_queues:
                    adm, delay = await keyed._try_admit_async(kkey)
                    if adm:
                        q = key_queues[kkey]
                        q_idx, q_item = q.popleft()
                        buffered_count -= 1
                        if not q:
                            del key_queues[kkey]
                        else:
                            key_queues.move_to_end(kkey)
                        if _launch_async_item(q_idx, q_item, kkey):
                            return True
                        if halt.stopped:
                            return False
                        continue
                    if math.isinf(delay):
                        has_in_flight_blocked = True
                    elif delay < earliest_delay:
                        earliest_delay = delay
                    break

        # 3. Pull from source while we have lookahead room (no O(K*N) rescan).
        while not source_exhausted and (keyed is None or buffered_count < max_buffered):
            if run_stop.stopped:
                halt.stop(RunStatus.CANCELLED)
                return False
            if deadline is not None and eff_clock.now() >= deadline:
                halt.stop(RunStatus.TIMED_OUT)
                return False

            if stop_task is None:
                try:
                    item = await anext(source)
                except StopAsyncIteration:
                    source_exhausted = True
                    break
            else:
                pull = asyncio.ensure_future(_pull_once(source))
                race: set[asyncio.Task[Any]] = {pull, stop_task}
                await asyncio.wait(race, return_when=asyncio.FIRST_COMPLETED)
                if not pull.done():
                    pull.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await pull
                    halt.stop(RunStatus.CANCELLED)
                    return False
                item = pull.result()
                if item is _SOURCE_EXHAUSTED:
                    source_exhausted = True
                    break

            idx = len(results)
            results.append(_PENDING)
            meta.append((0, 0.0))
            cached: tuple[Any] | None = None
            checkpoint_item_key: str | int | bytes | None = None
            if store is not None:
                cached, checkpoint_item_key = store.lookup(idx, item)
            if item_key is None or item_key is checkpoint_key:
                key = checkpoint_item_key
            else:
                key = _validate_item_key(item_key(item))
            keys.append(key)
            if cached is not None:
                results[idx] = cached[0]
                completions.put_nowait((None, idx, None, None))
                _drain_completions()
                if halt.stopped:
                    return False
                continue
            if run_stop.stopped:
                if halt.timed_out:
                    assert timeout is not None
                    results[idx] = _timeout_failure(timeout, idx)
                elif halt.aborted:
                    abort_reason = (
                        f"aborted by stop_on ({type(halt.error).__name__})"
                        if halt.error is not None
                        else (
                            f"aborted after {failures} failures "
                            f"(max_errors={max_errors})"
                        )
                    )
                    results[idx] = _Failure(Aborted(abort_reason))
                else:
                    results[idx] = _Failure(Cancelled("cancelled by StopToken"))
                halt.stop(RunStatus.CANCELLED)
                return False
            if deadline is not None and eff_clock.now() >= deadline:
                assert timeout is not None
                results[idx] = _timeout_failure(timeout, idx)
                halt.stop(RunStatus.TIMED_OUT)
                return False

            if keyed is not None:
                kkey = keyed._extract_key(item)
                if kkey not in key_queues:
                    adm, delay = await keyed._try_admit_async(kkey)
                    if adm:
                        if _launch_async_item(idx, item, kkey):
                            return True
                        if halt.stopped:
                            return False
                        continue
                    if math.isinf(delay):
                        has_in_flight_blocked = True
                    elif delay < earliest_delay:
                        earliest_delay = delay
                key_queues.setdefault(kkey, deque()).append((idx, item))
                buffered_count += 1
                continue

            if _launch_async_item(idx, item, None):
                return True
            if halt.stopped:
                return False

        cands: list[float] = []
        if deferred_heap:
            cands.append(deferred_heap[0][0])
        if math.isfinite(earliest_delay):
            cands.append(eff_clock.now() + earliest_delay)
        next_wake = min(cands) if cands else None
        return False

    async def _drive() -> None:
        while True:
            while not halt.stopped and len(in_flight) < window and await _submit_next():
                pass
            if halt.stopped:
                break
            if not in_flight:
                if not deferred_heap and not key_queues:
                    break
                if has_in_flight_blocked and keyed is not None:
                    rem_budget = (
                        max(0.0, deadline - eff_clock.now())
                        if deadline is not None
                        else None
                    )
                    if rem_budget is not None and rem_budget <= 0:
                        halt.stop(RunStatus.TIMED_OUT)
                        break
                    await keyed._wait_for_release_async(
                        rem_budget, stop_event=stop_event
                    )
                    continue
                if next_wake is not None:
                    if deadline is not None and next_wake > deadline:
                        halt.stop(RunStatus.TIMED_OUT)
                        break
                    sleep_for = max(0.0, next_wake - eff_clock.now())
                    if sleep_for > 0:
                        if eff_clock is _SYSTEM_CLOCK:
                            assert stop_task is not None
                            wake_task = asyncio.create_task(asyncio.sleep(sleep_for))
                            try:
                                done, _ = await asyncio.wait(
                                    {wake_task, stop_task},
                                    return_when=asyncio.FIRST_COMPLETED,
                                )
                                if stop_task in done:
                                    halt.stop(RunStatus.CANCELLED)
                                    break
                            finally:
                                if not wake_task.done():
                                    wake_task.cancel()
                                    with contextlib.suppress(asyncio.CancelledError):
                                        await wake_task
                        else:
                            await eff_clock.asleep(sleep_for)
                continue
            assert stop_task is not None
            next_completion = asyncio.create_task(completions.get())
            wait_to = (
                max(0.0, next_wake - eff_clock.now())
                if next_wake is not None and eff_clock is _SYSTEM_CLOCK
                else None
            )
            try:
                done, _pending = await asyncio.wait(
                    {next_completion, stop_task},
                    timeout=wait_to,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            except asyncio.CancelledError:
                if next_completion.done() and not next_completion.cancelled():
                    completions.put_nowait(next_completion.result())
                raise
            finally:
                if not next_completion.done():
                    next_completion.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await next_completion
            stopped_now = stop_task in done
            if next_completion in done:
                _consume_completion(next_completion.result())
                _drain_completions()
            if stopped_now:
                halt.stop(RunStatus.CANCELLED)
            if (
                deadline is not None
                and eff_clock.now() >= deadline
                and (in_flight or deferred_heap or key_queues or not source_exhausted)
            ):
                halt.stop(RunStatus.TIMED_OUT)
            if halt.stopped:
                break

    try:
        if run_stop.stopped:
            # Stop beats the clock — same ordering as every sync gate.
            halt.stop(RunStatus.CANCELLED)
        elif timeout is not None and timeout <= 0:
            # Already expired: admit no work (asyncio.timeout alone
            # cancels only at the first suspension point).
            halt.stop(RunStatus.TIMED_OUT)
        elif timeout is not None and eff_clock is _SYSTEM_CLOCK:
            scope = asyncio.timeout(timeout)
            try:
                async with scope:
                    await _drive()
            except TimeoutError:
                # Only our own deadline is a timeout-stop. A TimeoutError
                # raised by the source iterator itself is an input error
                # and must propagate, not be repackaged as expiry.
                if not scope.expired():
                    raise
                halt.stop(RunStatus.TIMED_OUT)
        else:
            await _drive()

        unstarted_indices: list[int] = []
        if halt.stopped:
            _drain_completions()
            if drain is not None and in_flight:
                # Cancel tasks still queued on semaphore/limiter; give
                # already-started tasks up to `drain` seconds to finish cleanly.
                to_cancel = [t for t in list(in_flight) if t not in started]
                for t in to_cancel:
                    unstarted_indices.append(in_flight.pop(t))
                    t.cancel()
                if to_cancel:
                    await asyncio.gather(*to_cancel, return_exceptions=True)
                if in_flight and drain > 0:
                    await asyncio.wait(set(in_flight), timeout=drain)
                _drain_completions()

        _fill_collected_aftermath(
            results,
            meta,
            keys,
            halt=halt,
            timeout=timeout,
            total=total,
            failures=failures,
            max_errors=max_errors,
            unresolved=list(in_flight.values()) + unstarted_indices,
            deferred_heap=deferred_heap,
            key_queues=key_queues.values(),
        )
    finally:
        if keyed is not None:
            keyed._release_all(keyed_in_flight)
        if breaker is not None and breaker_probe:
            for bkey_p, is_p in list(breaker_probe.values()):
                if is_p:
                    breaker._on_probe_aborted(bkey_p)
            breaker_probe.clear()
        await _detach_async_stop(unregister, stop_task)
        await _cancel_tasks(in_flight)
        if store is not None:
            store.close()

    return ParallelResult(
        results, status=halt.status, meta=meta, keys=keys, stop_error=halt.error
    )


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
    eff_clock = (
        clock
        if clock is not None
        else (keyed._clock if keyed is not None else _SYSTEM_CLOCK)
    )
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
    key_queues: OrderedDict[KeyType, deque[tuple[int, Any]]] = OrderedDict()
    buffered_count = 0
    max_buffered = max(window * 64, 4096)
    deferred_heap: list[tuple[float, int, Any, int, str]] = []
    item_payloads: dict[int, Any] = {}
    defer_counts: dict[int, int] = {}
    next_wake: float | None = None
    has_in_flight_blocked = False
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
        nonlocal buffered_count, next_wake, has_in_flight_blocked
        next_wake = None
        has_in_flight_blocked = False
        if halt.stopped or run_stop.stopped:
            return
        if max_errors is not None and failures >= max_errors:
            return
        now = eff_clock.now()
        while deferred_heap and deferred_heap[0][0] <= now and len(in_flight) < window:
            can_slot = len(in_flight) + len(buffered) < window or (
                ordered and next_yield not in buffered
            )
            if not can_slot:
                break
            _u, d_idx, d_item, _dc, _dr = heapq.heappop(deferred_heap)
            if keyed is not None:
                dk = keyed._extract_key(d_item)
                if dk not in key_queues:
                    adm, _del = await keyed._try_admit_async(dk)
                    if adm:
                        _launch_iter_task(d_idx, d_item, dk)
                        continue
                key_queues.setdefault(dk, deque()).append((d_idx, d_item))
                buffered_count += 1
            else:
                _launch_iter_task(d_idx, d_item, None)

        earliest_delay = math.inf
        if keyed is not None and key_queues:
            while len(in_flight) < window and key_queues:
                can_slot = len(in_flight) + len(buffered) < window or (
                    ordered and next_yield not in buffered
                )
                if not can_slot:
                    break
                launched_any = False
                earliest_delay = math.inf
                for kkey in list(key_queues.keys()):
                    adm, delay = await keyed._try_admit_async(kkey)
                    if adm:
                        q = key_queues[kkey]
                        q_idx, q_item = q.popleft()
                        buffered_count -= 1
                        if not q:
                            del key_queues[kkey]
                        else:
                            key_queues.move_to_end(kkey)
                        _launch_iter_task(q_idx, q_item, kkey)
                        launched_any = True
                        break
                    if math.isinf(delay):
                        has_in_flight_blocked = True
                    elif delay < earliest_delay:
                        earliest_delay = delay
                if not launched_any:
                    break
        cands: list[float] = []
        if deferred_heap:
            cands.append(deferred_heap[0][0])
        if math.isfinite(earliest_delay):
            cands.append(eff_clock.now() + earliest_delay)
        next_wake = min(cands) if cands else None

    def _maybe_start_pull() -> None:
        nonlocal pull
        if (
            pull is None
            and not exhausted
            and not halt.stopped
            and not run_stop.stopped
            and (max_errors is None or failures < max_errors)
            and len(in_flight) + len(buffered) < window
            and (keyed is None or buffered_count < max_buffered)
        ):
            pull = asyncio.create_task(_pull_once())

    async def _absorb_pull(task: asyncio.Task[Any]) -> None:
        nonlocal pull, seen, exhausted, buffered_count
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
            if kkey not in key_queues:
                adm, _delay = await keyed._try_admit_async(kkey)
                if adm:
                    _launch_iter_task(idx, item, kkey)
                    await _admit_ready()
                    _maybe_start_pull()
                    return
            key_queues.setdefault(kkey, deque()).append((idx, item))
            buffered_count += 1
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
        while in_flight or pull is not None or deferred_heap or key_queues:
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
                    if not deferred_heap and not key_queues:
                        break
                    if has_in_flight_blocked and keyed is not None:
                        await keyed._wait_for_release_async(0.05, stop_event=stop_event)
                    elif next_wake is not None:
                        sleep_for = max(0.0, next_wake - eff_clock.now())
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
                max(0.0, next_wake - eff_clock.now())
                if next_wake is not None and eff_clock is _SYSTEM_CLOCK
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
                        starved = _handle_stream_defer(
                            idx,
                            orig_item,
                            key,
                            outcome,
                            defer_counts,
                            max_deferrals,
                            deferred_heap,
                        )
                        if starved is None:
                            continue
                        keys.pop(idx, None)
                        result = starved
                    elif outcome.stopped and not outcome.fatal:
                        keys.pop(idx, None)
                        continue
                    else:
                        keys.pop(idx, None)
                        if outcome.fatal and outcome.error is not None:
                            fatal_indices.add(idx)
                            halt.stop(RunStatus.ABORTED, error=outcome.error)
                        result = _item_result(idx, outcome, key=key)
                except Exception as exc:
                    keys.pop(idx, None)
                    result = ItemResult(idx, error=exc, key=key)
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
        if keyed is not None:
            keyed._release_all(keyed_in_flight)
        if pull is not None:
            await _cancel_tasks((pull,))
        await _cancel_tasks(in_flight)
