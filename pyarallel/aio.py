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
    _mark_timeout_indices,
    _matches_stop_on,
    _progress_total,
    _RunStop,
    _timeout_failure,
    _total_if_known,
    _validate_max_errors,
    _validate_stop_on,
    _validate_timeout,
)
from .breaker import KeyedBreaker, _format_breaker_reason
from .checkpoint import _open_checkpoint
from .clock import _SYSTEM_CLOCK, Clock
from .context import _CURRENT_RUN, RunContext
from .limiter import Limiter, _as_limiter
from .policies import RateLimit, Retry
from .result import (
    _PENDING,
    Aborted,
    Cancelled,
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
    rate_limit: Limiter | RateLimit | float | None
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


class AsyncStarmapOptions(TypedDict, total=False):
    """Per-call options of ``async_parallel_starmap`` (no checkpoint)."""

    concurrency: int
    rate_limit: Limiter | RateLimit | float | None
    timeout: float | None
    task_timeout: float | None
    on_progress: Callable[[int, int], None] | None
    on_result: Callable[[ItemResult[Any]], None] | None
    window_size: int | None
    retry: Retry | None
    item_key: Callable[[tuple[Any, ...]], str | int | bytes] | None
    stop_on: StopOn | None
    drain: float | None
    breaker: KeyedBreaker | None
    clock: Clock | None


class AsyncStreamOptions(TypedDict, total=False):
    """Per-call options of ``async_parallel_iter`` — ``.stream()``."""

    concurrency: int
    rate_limit: Limiter | RateLimit | float | None
    task_timeout: float | None
    window_size: int | None
    retry: Retry | None
    item_key: Callable[[Any], str | int | bytes] | None
    ordered: bool | None
    on_progress: Callable[[int, int], None] | None
    max_errors: int | None
    stop_on: StopOn | None
    clock: Clock | None


class _VirtualTimeout(Exception):
    """Internal signal that a custom-clock deadline expired inside an async task."""


def _validate_async_clock(
    clock: Clock | None,
    retry: Retry | None,
    rate_limit: Limiter | RateLimit | float | None = None,
    breaker: KeyedBreaker | None = None,
) -> None:
    if clock is not None and not isinstance(clock, Clock):
        raise TypeError(
            f"clock= must satisfy the Clock protocol, got {type(clock).__name__}"
        )
    if clock is not None:
        if isinstance(rate_limit, Limiter) and rate_limit._clock is not clock:
            raise ValueError(
                "clock= does not match the Limiter's clock; pass the same "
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


def _async_stop_outcome_error(halt: _RunStop | None, msg: str) -> Exception:
    if halt is not None and halt.aborted:
        return Aborted(msg)
    if halt is not None and halt.timed_out:
        return TimeoutError(msg)
    return Cancelled(msg)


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
    if stop is not None and stop.stopped:
        return _Outcome(
            None,
            _async_stop_outcome_error(halt, "stopped before start"),
            0,
            0.0,
            stopped=True,
        )
    for attempt in range(attempts):
        if attempt > 0:
            if stop is not None and stop.stopped:
                return _Outcome(
                    None,
                    _async_stop_outcome_error(halt, "stopped before retry"),
                    made,
                    now_fn() - start,
                    stopped=True,
                )
            if limiter is not None:
                if deadline is not None and eff_clock is not _SYSTEM_CLOCK:
                    if not await limiter._wait_async_deadline(deadline):
                        raise _VirtualTimeout
                elif stop_event is not None and eff_clock is _SYSTEM_CLOCK:
                    wait_task = asyncio.create_task(limiter.wait_async())
                    stop_wait = asyncio.create_task(stop_event.wait())
                    try:
                        done, _ = await asyncio.wait(
                            {wait_task, stop_wait},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if wait_task not in done:
                            return _Outcome(
                                None,
                                _async_stop_outcome_error(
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
                    await limiter.wait_async()
                if stop is not None and stop.stopped:
                    return _Outcome(
                        None,
                        _async_stop_outcome_error(
                            halt, "stopped while waiting to retry"
                        ),
                        made,
                        now_fn() - start,
                        stopped=True,
                    )
        made = attempt + 1
        sent_at: float | None = None
        try:
            if limiter is not None:
                sent_at = limiter._clock.now()
            if task_timeout is not None:
                value = await asyncio.wait_for(fn(item), timeout=task_timeout)
            else:
                value = await fn(item)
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
                    limiter is not None
                    and retry is not None
                    and retry._is_throttle(exc)
                ):
                    limiter._on_throttle(sent_at)
                break
            server_wait = retry._server_wait(exc)
            if limiter is not None:
                if (server_wait is not None and server_wait > 0) or retry._is_throttle(
                    exc
                ):
                    limiter._on_throttle(sent_at)
                if server_wait is not None:
                    await limiter._pause_async(server_wait)
            if attempt < attempts - 1:
                delay = (
                    server_wait if server_wait is not None else retry._delay(attempt)
                )
                if delay > 0:
                    if stop is not None and stop.stopped:
                        return _Outcome(
                            None,
                            _async_stop_outcome_error(
                                halt, "stopped during retry backoff"
                            ),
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
                                    _async_stop_outcome_error(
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
            if limiter is not None:
                limiter._on_success()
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
    rate_limit: Limiter | RateLimit | float | None = None,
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
    )


async def _async_collected_map(
    fn: Callable[..., Awaitable[Any]],
    items: Iterable[Any] | AsyncIterable[Any],
    *,
    concurrency: int,
    rate_limit: Limiter | RateLimit | float | None,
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
) -> ParallelResult[Any]:
    """The async collected-map engine: bounded admission through a window.

    Async twin of ``core._collected_map`` — one engine for every
    collected map. Lazy input, at most ``window`` unresolved tasks, the
    source never touched after a stop; the window is also what makes
    ``max_errors`` cheap (abort-trigger plus one window, not thousands
    of upfront task creations).
    """
    eff_clock = clock if clock is not None else _SYSTEM_CLOCK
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
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _wake_driver() -> None:
        # Must work from any thread (signal handlers, watchdogs).
        # The run may have ended between stop()'s callback copy and
        # this call — a closed loop is a no-op, not an error.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(stop_event.set)

    unregister: Callable[[], None] | None = run_stop._register(_wake_driver)
    stop_task: asyncio.Task[Any] | None = asyncio.create_task(stop_event.wait())

    async def _run(item: Any, idx: int) -> _Outcome | None:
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

    async def _submit_next() -> bool:
        nonlocal completed, source_exhausted
        while True:
            if source_exhausted:
                return False
            # Cached checkpoint hits consume real time (lookup + key_fn)
            # without ever reaching an await, so asyncio.timeout() cannot
            # preempt them — the deadline must bind here too. (A genuinely
            # async source pull IS preemptible: asyncio.timeout cancels
            # it, so a stuck cursor cannot outlive the deadline — for
            # cancellation-respecting sources; one that swallows the
            # CancelledError and blocks is a hang, as everywhere in
            # asyncio. The cancellation lands in the source and runs its
            # finally — the documented exception to never-touching it.)
            # Stop first: a user's cancel beats the clock.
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
                    return False
            else:
                # Race the pull against the stop token (Codex adversarial:
                # a wedged cursor made cancel latency = source latency).
                # Cancelling the losing pull lands in the source and runs
                # its finally — the documented closure-contract exception.
                pull = asyncio.ensure_future(_pull_once(source))
                race: set[asyncio.Task[Any]] = {pull, stop_task}
                await asyncio.wait(race, return_when=asyncio.FIRST_COMPLETED)
                if not pull.done():
                    pull.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await pull
                    halt.stop(RunStatus.CANCELLED)
                    return False
                item = pull.result()  # source errors propagate here
                if item is _SOURCE_EXHAUSTED:
                    source_exhausted = True
                    return False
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
                continue  # cached — keep looking for work to admit
            # Key evaluation and checkpoint lookup are admission work. A stop
            # that lands during either must prevent the live task from starting.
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
            if breaker is not None:
                bkey = breaker._extract_key(item)
                allowed, is_probe = breaker._admit(bkey)
                if not allowed:
                    results[idx] = _Failure(
                        Skipped(_format_breaker_reason(bkey), key=bkey)
                    )
                    completions.put_nowait((None, idx, None, None))
                    _drain_completions()
                    if halt.stopped:
                        return False
                    continue
                breaker_probe[idx] = (bkey, is_probe)
            task = asyncio.create_task(_run(item, idx))
            in_flight[task] = idx
            return True

    async def _drive() -> None:
        # Same lap as the sync driver (see core.py's DRIVER LOOP map):
        # fill window → stop check → block → absorb → lap. Two laps are
        # simpler here: the deadline gate lives in asyncio.timeout()
        # around this whole call (plus the pre-check for timeout<=0),
        # and there is no mid-fill sweep — task creation never blocks,
        # limiter waits happen inside tasks. On abort those tasks are
        # cancelled: queued ones never reach fn; one already past the
        # semaphore may enter fn once and is cancelled at its next
        # await — the documented abort-plus-one-window bound.
        while True:
            while not halt.stopped and len(in_flight) < window and await _submit_next():
                pass
            if halt.stopped or not in_flight:
                break
            if stop_task is None:
                _consume_completion(await completions.get())
                _drain_completions()
                if (
                    deadline is not None
                    and eff_clock.now() >= deadline
                    and (in_flight or not source_exhausted)
                ):
                    halt.stop(RunStatus.TIMED_OUT)
                    break
                continue

            next_completion = asyncio.create_task(completions.get())
            try:
                done, _pending = await asyncio.wait(
                    {next_completion, stop_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            except asyncio.CancelledError:
                # A deadline can cancel the driver after Queue.get() has
                # removed an event but before this frame consumes it. Restore
                # ownership so timeout aftermath can salvage that completion.
                if next_completion.done() and not next_completion.cancelled():
                    completions.put_nowait(next_completion.result())
                raise
            finally:
                if not next_completion.done():
                    next_completion.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await next_completion
            # Completion wins a simultaneous wake, preserving the existing
            # first-classification rule for max_errors versus StopToken.
            stopped_now = stop_task in done
            if next_completion in done:
                _consume_completion(next_completion.result())
                _drain_completions()
            if stopped_now:
                halt.stop(RunStatus.CANCELLED)
            if (
                deadline is not None
                and eff_clock.now() >= deadline
                and (in_flight or not source_exhausted)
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

        unresolved = list(in_flight.values()) + unstarted_indices
        if halt.timed_out:
            assert timeout is not None
            _mark_timeout_indices(results, unresolved, timeout)
            if total is not None:
                for idx in range(len(results), total):
                    results.append(_timeout_failure(timeout, idx))
                    meta.append((0, 0.0))
                    keys.append(None)
        elif halt.aborted:
            reason = (
                f"aborted by stop_on ({type(halt.error).__name__})"
                if halt.error is not None
                else f"aborted after {failures} failures (max_errors={max_errors})"
            )
            for idx in unresolved:
                if results[idx] is _PENDING:
                    results[idx] = _Failure(Aborted(reason))
            if total is not None:
                pad = total - len(results)
                results.extend(_Failure(Aborted(reason)) for _ in range(pad))
                meta.extend((0, 0.0) for _ in range(pad))
                keys.extend(None for _ in range(pad))
        elif halt.cancelled:
            reason = "cancelled by StopToken"
            for idx in unresolved:
                if results[idx] is _PENDING:
                    results[idx] = _Failure(Cancelled(reason))
            if total is not None:
                pad = total - len(results)
                results.extend(_Failure(Cancelled(reason)) for _ in range(pad))
                meta.extend((0, 0.0) for _ in range(pad))
                keys.extend(None for _ in range(pad))
    finally:
        if breaker is not None and breaker_probe:
            for bkey_p, is_p in list(breaker_probe.values()):
                if is_p:
                    breaker._on_probe_aborted(bkey_p)
            breaker_probe.clear()
        if unregister is not None:
            unregister()
        if stop_task is not None:
            stop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stop_task
        for task in in_flight:
            task.cancel()
        for task in in_flight:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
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
    rate_limit: Limiter | RateLimit | float | None = None,
    timeout: float | None = None,
    task_timeout: float | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    on_result: Callable[[ItemResult[R]], None] | None = None,
    window_size: int | None = None,
    retry: Retry | None = None,
    item_key: Callable[[tuple[Any, ...]], str | int | bytes] | None = None,
    stop_on: StopOn | None = None,
    drain: float | None = None,
    breaker: KeyedBreaker | None = None,
    clock: Clock | None = None,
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
        stop_on=stop_on,
        drain=drain,
        breaker=breaker,
        clock=clock,
    )


async def async_parallel_iter[T, R](
    fn: Callable[[T], Awaitable[R]],
    items: Iterable[T] | AsyncIterable[T],
    *,
    concurrency: int = 4,
    rate_limit: Limiter | RateLimit | float | None = None,
    task_timeout: float | None = None,
    window_size: int | None = None,
    retry: Retry | None = None,
    item_key: Callable[[T], str | int | bytes] | None = None,
    ordered: bool = False,
    on_progress: Callable[[int, int], None] | None = None,
    max_errors: int | None = None,
    stop_on: StopOn | None = None,
    clock: Clock | None = None,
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
    if window_size is not None and window_size < 1:
        raise ValueError(f"window_size must be >= 1, got {window_size}")
    if not isinstance(concurrency, int) or concurrency < 1:
        raise ValueError(f"concurrency must be >= 1, got {concurrency}")
    _validate_timeout(task_timeout, "task_timeout")
    _validate_max_errors(max_errors)
    _validate_stop_on(stop_on)
    _validate_async_clock(clock, retry, rate_limit)

    window = window_size if window_size is not None else 2 * concurrency
    semaphore = asyncio.Semaphore(concurrency)
    limiter = _as_limiter(rate_limit, clock=clock)
    run_stop = StopToken()
    run_ctx = RunContext(limiter=limiter, token=run_stop)
    halt = _RunStop(on_stop=run_ctx.stop)

    async def _run(item: Any) -> _Outcome:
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
    next_yield = 0

    # THE PULL RACES AS A TASK (v0.9 review): parking the driver in
    # `await anext(source)` hid already-completed results from the
    # consumer — a paginated source stalling on a page fetch stalled the
    # yields of everything that had finished. At most one pull is
    # outstanding; it sits in the same asyncio.wait as the worker tasks,
    # so a slow producer delays only admission, never delivery.
    _EXHAUSTED: Any = object()
    pull: asyncio.Task[Any] | None = None

    async def _pull_once() -> Any:
        # StopAsyncIteration must not cross a Task boundary — sentinel it.
        try:
            return await anext(source)
        except StopAsyncIteration:
            return _EXHAUSTED

    def _maybe_start_pull() -> None:
        # The engine invariant: in_flight + buffered never exceeds the
        # window. Gating admission on the sum (not on completions) is
        # what keeps ordered mode bounded when a straggler blocks the
        # buffer. The single outstanding pull starts only when a slot is
        # free, so admitting its item cannot overshoot.
        nonlocal pull
        if (
            pull is None
            and not exhausted
            and not halt.stopped
            and not run_stop.stopped
            and (max_errors is None or failures < max_errors)
            and len(in_flight) + len(buffered) < window
        ):
            pull = asyncio.create_task(_pull_once())

    def _absorb_pull(task: asyncio.Task[Any]) -> None:
        # A raising source is an input error and must propagate —
        # task.result() re-raises it here, in the driver.
        nonlocal pull, seen, exhausted
        pull = None
        item = task.result()
        if item is _EXHAUSTED:
            exhausted = True
            return
        if halt.stopped or run_stop.stopped:
            return
        idx = seen  # admission order is the item's index
        seen += 1
        keys[idx] = _validate_item_key(item_key(item)) if item_key is not None else None
        in_flight[asyncio.create_task(_run(item))] = idx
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
        _maybe_start_pull()
        while in_flight or pull is not None:
            waiting: set[asyncio.Task[Any]] = set(in_flight)
            if pull is not None:
                waiting.add(pull)
            done, _pending = await asyncio.wait(
                waiting, return_when=asyncio.FIRST_COMPLETED
            )
            if pull is not None and pull in done:
                done.discard(pull)
                _absorb_pull(pull)
            for task in done:
                idx = in_flight.pop(task)
                key = keys.pop(idx)
                result: ItemResult[R]
                try:
                    outcome = task.result()
                    if outcome.stopped and not outcome.fatal:
                        continue
                    if outcome.fatal and outcome.error is not None:
                        fatal_indices.add(idx)
                        halt.stop(RunStatus.ABORTED, error=outcome.error)
                    result = _item_result(idx, outcome, key=key)
                except Exception as exc:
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
                if run_stop.stopped and not halt.aborted and not buffered:
                    return
                if fatal_yielded:
                    return
            _maybe_start_pull()
    finally:
        # Runs on exhaustion, on caller break (generator close), and when
        # the items iterator itself raises: cancel everything in flight,
        # including an in-progress pull — the cancellation lands in the
        # source and runs its finally (standard asyncio pipeline
        # semantics; an *idle* source is never touched).
        if pull is not None:
            pull.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await pull
        for task in in_flight:
            task.cancel()
        for task in in_flight:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
