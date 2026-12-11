"""Async task execution, source normalization, stop bridging, and validation.

Internal module shared by ``aio.py`` and ``_async_drivers.py`` so the public
entrypoints and driver classes form a strict acyclic dependency graph.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import (
    AsyncIterable,
    AsyncIterator,
    Callable,
    Coroutine,
    Iterable,
)
from typing import Any

from ._run import (
    StopOn,
    _abort_limiter_backend,
    _matches_stop_on,
    _RunStop,
    _stop_outcome_error,
    _validate_max_deferrals,
    _validate_max_errors,
    _validate_stop_on,
    _validate_timeout,
)
from .breaker import KeyedBreaker
from .clock import _SYSTEM_CLOCK, Clock
from .context import _CURRENT_ATTEMPT, _CURRENT_RUN
from .limiter import KeyedLimiter, KeyType, Limiter
from .policies import RateLimit, Retry
from .result import Defer, _Outcome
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
    directly, so backpressure reaches all the way to the producer. Sync
    iterables are wrapped without adding a suspension point.
    """
    if isinstance(items, AsyncIterable):
        return aiter(items)
    iterator = iter(items)

    async def _wrap() -> AsyncIterator[Any]:
        for item in iterator:
            yield item

    return _wrap()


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


async def _await_or_stop(
    coro: Coroutine[Any, Any, Any], stop_event: asyncio.Event
) -> bool:
    """Await *coro* unless *stop_event* fires first; returns True if *coro* won."""
    main_task: asyncio.Task[Any] = asyncio.create_task(coro)
    stop_wait = asyncio.create_task(stop_event.wait())
    try:
        done, _ = await asyncio.wait(
            {main_task, stop_wait}, return_when=asyncio.FIRST_COMPLETED
        )
        if main_task not in done:
            return False
        main_task.result()
        return True
    finally:
        for t in (main_task, stop_wait):
            if not t.done():
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
            elif not t.cancelled():
                t.exception()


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
    elif (
        breaker is not None
        and breaker._on_open == "defer"
        and breaker._clock is not _SYSTEM_CLOCK
    ):
        raise ValueError(
            "KeyedBreaker(on_open='defer') uses a custom clock; pass the same "
            "clock= to async_parallel_map"
        )


async def _wait_retry_limiter_async(
    retry_limiter: Limiter,
    *,
    deadline: float | None,
    eff_clock: Clock,
    stop_event: asyncio.Event | None,
) -> bool:
    """Acquire a retry token; returns False if stopped before grant."""
    if deadline is not None and eff_clock is not _SYSTEM_CLOCK:
        if not await retry_limiter._wait_async_deadline(deadline):
            raise _VirtualTimeout
        return True
    if stop_event is not None and eff_clock is _SYSTEM_CLOCK:
        return await _await_or_stop(retry_limiter.wait_async(), stop_event)
    await retry_limiter.wait_async()
    return True


async def _pause_async_limiters(
    server_wait: float,
    limiter: Limiter | None,
    keyed_limiter: KeyedLimiter | None,
    keyed_key: KeyType | None,
    halt: _RunStop | None,
) -> Exception | None:
    """Pause the active limiter(s); return backend error if a backend failed."""
    try:
        if keyed_limiter is not None and keyed_key is not None:
            await keyed_limiter._pause_async(keyed_key, server_wait)
        elif limiter is not None:
            await limiter._pause_async(server_wait)
    except Exception as backend_exc:
        has_backend = (
            keyed_limiter is not None and keyed_limiter._backend is not None
        ) or (limiter is not None and limiter._backend is not None)
        if not has_backend:
            raise
        _abort_limiter_backend(halt, backend_exc)
        return backend_exc
    return None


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
    prior_attempts: int = 0,
) -> _Outcome:
    """Run one async item to its final outcome, counting attempts and timing.

    Async twin of ``_sync_exec._execute_outcome``: the clock starts here
    (queue and semaphore wait excluded) and stops at the final success or
    failure, retry backoff sleeps included. Task exceptions travel inside
    the outcome; ``CancelledError`` still propagates.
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
                try:
                    granted = await _wait_retry_limiter_async(
                        retry_limiter,
                        deadline=deadline,
                        eff_clock=eff_clock,
                        stop_event=stop_event,
                    )
                except Exception as exc:
                    if retry_limiter._backend is None or isinstance(
                        exc, _VirtualTimeout
                    ):
                        raise
                    _abort_limiter_backend(halt, exc)
                    return _Outcome(None, exc, made, now_fn() - start, fatal=True)
                if not granted or (stop is not None and stop.stopped):
                    return _Outcome(
                        None,
                        _stop_outcome_error(halt, "stopped while waiting to retry"),
                        made,
                        now_fn() - start,
                        stopped=True,
                    )
        made = attempt + 1
        sent_at: float | None = None
        att_token = _CURRENT_ATTEMPT.set(
            (_CURRENT_RUN.get(), prior_attempts + made, attempts - made)
        )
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
            run_ctx = _CURRENT_RUN.get()
            if run_ctx is not None and run_ctx._backend_error is exc:
                _abort_limiter_backend(halt, exc)
                last_fatal = True
                break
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
                backend_err = await _pause_async_limiters(
                    server_wait, limiter, keyed_limiter, keyed_key, halt
                )
                if backend_err is not None:
                    last_exc = backend_err
                    last_fatal = True
                    break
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
                        if not await _await_or_stop(
                            eff_clock.asleep(delay), stop_event
                        ):
                            return _Outcome(
                                None,
                                _stop_outcome_error(
                                    halt, "stopped during retry backoff"
                                ),
                                made,
                                now_fn() - start,
                                stopped=True,
                            )
                    else:
                        await eff_clock.asleep(delay)
        else:
            if retry_limiter is not None:
                retry_limiter._on_success()
            return _Outcome(value, None, made, now_fn() - start)
        finally:
            _CURRENT_ATTEMPT.reset(att_token)
    return _Outcome(
        None,
        last_exc,
        made,
        now_fn() - start,
        refused=last_refused,
        fatal=last_fatal,
    )
