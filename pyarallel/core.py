"""Sync engine: parallel_map, parallel_starmap, parallel_iter.

Simple, explicit parallel execution over ``concurrent.futures``. No magic
type detection, no global config singletons, no enterprise astronautics.

TWIN FILE: ``aio.py`` mirrors the engines here in async form, and the
duplication is deliberate — a shared-ledger extraction was designed,
adversarially reviewed, and *held* (see
``docs/development/plans/v0.6-ledger-refactor.md``): the state and the
control flow in these drivers are too entangled to split without smearing
the invariants across files. The price of that decision is on you, the
editor: an engine fix here almost always needs its mirror in ``aio.py`` —
both historical drift bugs happened by forgetting exactly that.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import heapq
import math
import os
import pickle
import queue
import signal
import sys
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import (
    FIRST_COMPLETED,
    Future,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
    wait,
)
from pathlib import Path
from typing import Any, Literal, TypedDict

from ._procexec import (
    _call_resolved,
    _call_resolved_args,
    _load_process_target,
    _resolve_process_target,
)
from ._run import (
    StopOn,
    _mark_timeout_indices,
    _matches_stop_on,
    _progress_total,
    _RunStop,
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
    Deferred,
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

ExecutorType = Literal["thread", "process", "interpreter"]
InterruptMode = Literal["raise", "stop"]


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
    checkpoint: str | Path | None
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
    stop_on: StopOn | None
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
    clock: Clock | None
    max_deferrals: int
    sequential: bool | None
    worker_init: Callable[[], None] | None
    max_tasks_per_worker: int | None


def _stop_outcome_error(halt: _RunStop | None, msg: str) -> Exception:
    if halt is not None and halt.aborted:
        return Aborted(msg)
    if halt is not None and halt.timed_out:
        return TimeoutError(msg)
    return Cancelled(msg)


def _execute_outcome(
    fn: Callable[..., Any],
    item: Any,
    retry: Retry | None = None,
    limiter: Limiter | None = None,
    stop: StopToken | None = None,
    breaker: KeyedBreaker | None = None,
    clock: Clock | None = None,
    stop_on: StopOn | None = None,
    halt: _RunStop | None = None,
    keyed_limiter: KeyedLimiter | None = None,
    keyed_key: KeyType | None = None,
) -> _Outcome:
    """Run one item to its final outcome, counting attempts and timing.

    The clock starts inside the worker (queue wait excluded) and stops at
    the final success or failure — retry backoff sleeps included. That is
    the duration a latency budget cares about.

    Every retry attempt is a fresh API call, so it draws a fresh token from
    the shared *limiter* (the first attempt's token was paid at submission).
    A server-mandated wait (``Retry.wait_from``) also pauses the limiter —
    even on the final attempt, so a 429 from a task that is about to give
    up still slows the rest of the pool.

    When *stop* is provided (thread / sequential paths), retry backoff and
    retry pacing wake immediately on cancellation instead of pinning the
    worker thread for a long ``Retry-After`` delay.
    """
    attempts = retry.attempts if retry is not None else 1
    last_exc: Exception | None = None
    last_refused = False
    last_fatal = False
    made = 0
    stop_wait = stop._wait if stop is not None else None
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
            if retry_limiter is not None and not retry_limiter._wait_interruptible(
                stop_wait=stop_wait
            ):
                return _Outcome(
                    None,
                    _stop_outcome_error(halt, "stopped while waiting to retry"),
                    made,
                    now_fn() - start,
                    stopped=True,
                )
        made = attempt + 1
        sent_at = retry_limiter._clock.now() if retry_limiter is not None else None
        try:
            value = fn(item)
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
                # Consistent across all engines: a raising stop_on predicate
                # replaces the item error instead of crashing the driver.
                return _Outcome(None, pred_exc, made, now_fn() - start)
            if is_fatal:
                # Fatal stop_on error wins over both Retry and KeyedBreaker:
                # never retry. Caller records halt after enqueueing completion
                # so the fatal item is always visible before halt.stopped flips.
                last_fatal = True
                break
            if breaker is not None and breaker._matches_refusal(exc):
                # Breaker refusal classification always wins over Retry:
                # never keep knocking on a refusing target.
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
                    keyed_limiter.pause(keyed_key, server_wait)
                elif limiter is not None:
                    limiter.pause(server_wait)
            if attempt < attempts - 1:
                delay = (
                    server_wait if server_wait is not None else retry._delay(attempt)
                )
                if delay > 0:
                    if stop_wait is not None and eff_clock is _SYSTEM_CLOCK:
                        if stop_wait(delay):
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
                        if stop is not None and stop.stopped:
                            return _Outcome(
                                None,
                                _stop_outcome_error(
                                    halt, "stopped during retry backoff"
                                ),
                                made,
                                now_fn() - start,
                                stopped=True,
                            )
                        eff_clock.sleep(delay)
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


def _validate_common(
    workers: int | None,
    executor: str,
    window_size: int | None,
    timeout: float | None = None,
) -> None:
    """Shared argument validation for the sync entry points."""
    _validate_timeout(timeout, "timeout")
    if window_size is not None and window_size < 1:
        raise ValueError(f"window_size must be >= 1, got {window_size}")
    if workers is not None and workers < 1:
        raise ValueError(f"workers must be >= 1, got {workers}")
    if executor not in ("thread", "process", "interpreter"):
        raise ValueError(
            f'executor must be "thread", "process", or "interpreter", got {executor!r}'
        )


def _validate_interrupt(interrupt: str) -> None:
    if interrupt not in ("raise", "stop"):
        raise ValueError(f'interrupt must be "raise" or "stop", got {interrupt!r}')


@contextlib.contextmanager
def _interrupt_context(
    stop: StopToken | None, interrupt: InterruptMode
) -> Iterator[StopToken | None]:
    """Install a scoped SIGINT handler for ``interrupt="stop"`` on the main thread.

    First SIGINT stops the run cooperatively; second SIGINT restores the
    previous handler and raises ``KeyboardInterrupt`` immediately. Off the
    main thread, falls back to ``interrupt="raise"`` (Python only delivers
    signals to the main thread).
    """
    if interrupt != "stop" or threading.current_thread() is not threading.main_thread():
        yield stop
        return

    effective = StopToken()
    unregister = stop._register(effective.stop) if stop is not None else None
    triggered = False
    restored = False
    prev_handler = signal.getsignal(signal.SIGINT)

    def _handle_sigint(signum: int, frame: Any) -> None:
        nonlocal triggered, restored
        if not triggered:
            triggered = True
            # Set the Event directly without acquiring _lock: sync runs never
            # register callbacks on `effective`, and avoiding the lock makes
            # the handler re-entrancy safe if SIGINT lands mid-callback.
            effective._event.set()
            return
        if not restored:
            restored = True
            signal.signal(signal.SIGINT, prev_handler)
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _handle_sigint)
    try:
        yield effective
    finally:
        if not restored:
            restored = True
            signal.signal(signal.SIGINT, prev_handler)
        if unregister is not None:
            unregister()


def _validate_worker_options(
    executor: str,
    worker_init: Callable[[], None] | None,
    max_tasks_per_worker: int | None,
) -> None:
    """Validation for the pool path (fail fast, fail loud).

    Called only when a pool will actually be built — ``sequential=True``
    skips it, so a production config with ``executor="interpreter"``
    stays one flag away from inline debugging on any supported Python.
    """
    if executor == "interpreter" and sys.version_info < (3, 14):
        raise ValueError(
            'executor="interpreter" requires Python 3.14+ '
            "(concurrent.futures.InterpreterPoolExecutor); this is Python "
            f"{sys.version_info.major}.{sys.version_info.minor}"
        )
    if max_tasks_per_worker is not None:
        if executor != "process":
            raise ValueError(
                "max_tasks_per_worker requires executor='process' — only "
                f"process pools recycle workers, {executor!r} workers have "
                "no per-worker task budget"
            )
        if max_tasks_per_worker < 1:
            raise ValueError(
                f"max_tasks_per_worker must be >= 1, got {max_tasks_per_worker}"
            )
    if worker_init is not None and executor == "interpreter":
        # Interpreter workers re-import worker_init by (module, qualname)
        # after mirroring the parent's sys.path — so it must be a named
        # module-level function. A __main__ one would pickle fine by
        # reference, then break the pool: sub-interpreters get a fresh,
        # empty __main__.
        resolved = _resolve_process_target(worker_init)
        if resolved is None or resolved[0] == "__main__":
            raise ValueError(
                "worker_init for executor='interpreter' must be a "
                "module-level function in an importable module — not a "
                "lambda, closure, partial, or anything defined in __main__."
            )
    elif worker_init is not None and executor == "process":
        try:
            pickle.dumps(worker_init)
        except Exception as exc:
            raise ValueError(
                "worker_init cannot be pickled for executor='process' — "
                "use a module-level function, not a lambda or closure."
            ) from exc


def _interpreter_worker_init(
    paths: list[str],
    init_module: str | None,
    init_qualname: str | None,
) -> None:
    """Runs first in each interpreter worker, before any task.

    Mirrors the parent's ``sys.path`` — exactly what multiprocessing
    spawn does for process workers — so targets importable only via a
    runtime path addition (pytest, app servers) resolve here too. The
    user's worker_init is shipped as (module, qualname) and resolved
    *after* the path is set: pickled by reference it would need the
    import to succeed before this initializer ran.
    """
    sys.path[:] = paths
    if init_module is not None and init_qualname is not None:
        _load_process_target(init_module, init_qualname)()


def _make_pool(
    executor: ExecutorType,
    workers: int | None,
    worker_init: Callable[[], None] | None,
    max_tasks_per_worker: int | None,
) -> ThreadPoolExecutor | ProcessPoolExecutor:
    """Build the executor pool with the worker-lifecycle options applied."""
    if executor == "thread":
        return ThreadPoolExecutor(max_workers=workers, initializer=worker_init)
    if executor == "interpreter":
        # The version check (not the executor check) is what lets mypy
        # prune this branch when type-checking at the 3.12 floor.
        if sys.version_info >= (3, 14):
            from concurrent.futures import InterpreterPoolExecutor

            init_module = init_qualname = None
            if worker_init is not None:
                resolved = _resolve_process_target(worker_init)
                if resolved is None:
                    raise AssertionError(
                        "unreachable — gated in _validate_worker_options"
                    )
                init_module, init_qualname = resolved
            return InterpreterPoolExecutor(
                max_workers=workers,
                initializer=functools.partial(
                    _interpreter_worker_init,
                    list(sys.path),
                    init_module,
                    init_qualname,
                ),
            )
        raise AssertionError("unreachable — gated in _validate_worker_options")
    return ProcessPoolExecutor(
        max_workers=workers,
        initializer=worker_init,
        max_tasks_per_child=max_tasks_per_worker,
    )


def _submit_task(
    pool: ThreadPoolExecutor | ProcessPoolExecutor,
    executor: ExecutorType,
    task_fn: Callable[..., _Outcome],
    item: Any,
) -> Future[_Outcome]:
    """Submit one item, propagating the caller's context to thread workers.

    ``copy_context()`` runs here, in the submitting thread, once per item
    — copying inside the worker would capture the worker's own (empty)
    context and propagate nothing. Per-item capture is also what makes
    concurrent execution legal: a single ``Context`` cannot be entered
    twice at once. Writes inside tasks land in the copy and stay
    isolated. Contexts don't pickle, so process workers are skipped.
    """
    if executor == "thread":
        return pool.submit(contextvars.copy_context().run, task_fn, item)
    return pool.submit(task_fn, item)


def _effective_workers(workers: int | None, executor: ExecutorType) -> int:
    """The worker count actually in force — the caller's, else the stdlib default.

    Used to size the streaming window: ``parallel_iter(..., workers=2)``
    must window at 4, not at the thread pool's default of up to 64.
    """
    if workers is not None:
        return workers
    if executor in ("thread", "interpreter"):
        # InterpreterPoolExecutor subclasses ThreadPoolExecutor and inherits
        # its default — window sizing must match pool reality.
        return min(32, (os.cpu_count() or 1) + 4)  # ThreadPoolExecutor default
    return os.cpu_count() or 1  # ProcessPoolExecutor default


def _reject_interpreter_main_target(
    fn: Callable[..., Any], resolved: tuple[str, str] | None
) -> None:
    """Reject a ``__main__``-defined target upfront for interpreter workers.

    Process workers survive these (spawn bootstraps the script as
    ``__main__``); a sub-interpreter gets a fresh empty ``__main__`` and
    every item would fail with the same AttributeError.
    """
    if resolved is not None and resolved[0] == "__main__":
        raise ValueError(
            f"{fn.__qualname__} is defined in __main__, which "
            "interpreter workers cannot see — move it into an "
            "importable module, or use executor='process'."
        )


def _validate_clock(
    clock: Clock | None,
    executor: str,
    sequential: bool,
    retry: Retry | None,
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None = None,
    breaker: KeyedBreaker | None = None,
) -> None:
    if clock is not None and not isinstance(clock, Clock):
        raise TypeError(
            f"clock= must satisfy the Clock protocol, got {type(clock).__name__}"
        )
    has_custom_clock = clock is not None or (
        retry is not None and retry.clock is not None
    )
    if has_custom_clock and not sequential and executor != "thread":
        raise ValueError(
            f"clock= is only supported with executor='thread' or "
            f"sequential=True, got executor={executor!r}"
        )
    if isinstance(rate_limit, KeyedLimiter) and not sequential and executor != "thread":
        raise ValueError(
            f"KeyedLimiter is only supported with executor='thread' or "
            f"sequential=True, got executor={executor!r}"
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


def _build_task_fn(
    fn: Callable[..., Any],
    executor: ExecutorType,
    retry: Retry | None,
    limiter: Limiter | None,
    stop: StopToken | None = None,
    breaker: KeyedBreaker | None = None,
    clock: Clock | None = None,
    stop_on: StopOn | None = None,
    halt: _RunStop | None = None,
    keyed_limiter: KeyedLimiter | None = None,
) -> Callable[..., _Outcome]:
    """Compose the per-item callable: process-safe target, then execution.

    Every task runs through ``_execute_outcome``, which owns retries,
    attempt counting, and wall-clock timing — the future always resolves
    to an ``_Outcome``, and task exceptions travel inside it.

    The limiter is threaded into the retry loop for thread executors only:
    a ``Limiter`` holds a lock and cannot be pickled, and pausing a copy in
    a worker process would not affect the parent's limiter anyway. Process
    workers still honor server-mandated waits as their own retry delay.
    """
    task_fn = fn
    if executor in ("process", "interpreter"):
        if retry is not None:
            try:
                pickle.dumps(retry)
            except Exception as exc:
                raise ValueError(
                    f"This Retry cannot be pickled for executor={executor!r} "
                    "— its retry_if/wait_from callables must be module-level "
                    "functions, not lambdas or closures. Alternatively use "
                    "executor='thread'."
                ) from exc
        if stop_on is not None:
            try:
                pickle.dumps(stop_on)
            except Exception as exc:
                raise ValueError(
                    f"This stop_on= cannot be pickled for executor={executor!r} "
                    "— pass a tuple of exception classes or a module-level "
                    "function, not a lambda or closure. Alternatively use "
                    "executor='thread'."
                ) from exc
        resolved = _resolve_process_target(fn)
        if executor == "interpreter":
            _reject_interpreter_main_target(fn, resolved)
        if resolved is not None:
            module_name, qualname = resolved
            task_fn = functools.partial(
                _call_resolved,
                module_name=module_name,
                qualname=qualname,
            )
    return functools.partial(
        _execute_outcome,
        task_fn,
        retry=retry,
        limiter=limiter if executor == "thread" else None,
        stop=stop if executor == "thread" else None,
        breaker=breaker if executor == "thread" else None,
        clock=clock if executor == "thread" else None,
        stop_on=stop_on,
        halt=halt if executor == "thread" else None,
        keyed_limiter=keyed_limiter if executor == "thread" else None,
    )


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
    checkpoint: str | Path | None = None,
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
        workers: Number of parallel workers. Defaults to ``None`` which lets
            the executor decide — ``min(32, cpu_count+4)`` for threads,
            ``cpu_count()`` for processes.
        executor: ``"thread"`` for I/O-bound, ``"process"`` for CPU-bound,
            ``"interpreter"`` (Python 3.14+) for pure-Python CPU-bound work
            without process overhead — process rules apply (importable
            module-level functions, no shared limiter, no contextvars), and
            C extensions that don't support subinterpreters (numpy among
            them) fail with ``ImportError`` inside workers.
        rate_limit: ``RateLimit`` spec, a plain number (ops per second), or
            a shared ``Limiter`` instance to draw from one budget across
            multiple calls.
        timeout: Total wall-clock timeout in seconds for the whole
            operation. On expiry the result's ``timed_out`` flag is set;
            unfinished sized slots are marked with ``TimeoutError``,
            while unsized inputs return a shorter result — the source is
            never drained after a stop.
        on_progress: ``callback(completed, total)`` fired after each task.
            When ``items`` has no known length, ``total`` is the number
            of items *admitted* so far (one window ahead of
            completions) — it grows as the run progresses, so a
            percentage over it is meaningless; pass a sized input for a
            real total.
        on_result: ``callback(item_result)`` fired for each completed item
            on the driver thread, in completion order. The callback receives
            successes and failures with attempts/duration metadata; checkpoint
            hits report ``attempts=0``. Exceptions propagate like
            ``on_progress``. For awaited callback work, use
            ``async_parallel_iter`` instead.
        window_size: The admission window — the maximum number of items
            submitted but not yet resolved (default ``2 × workers``).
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
            position, so prepending or reordering inputs no longer
            invalidates completed work. Requires ``checkpoint=``.
            Duplicate keys raise ``CheckpointError``; the item fingerprint
            check still applies (a changed payload under the same key
            recomputes).
        max_errors: Abort after this many failures (counted after retries
            are exhausted). Because admission is windowed, a dead API
            costs the abort-trigger point plus one window of calls, not
            thousands. Items that never ran are marked with ``Aborted``
            — distinguishable from real failures — and the result's
            ``aborted`` flag is set. The source is never consumed after
            the stop: sized inputs get one ``Aborted`` entry per unseen
            item, unsized inputs return a result covering only the items
            actually pulled.
        sequential: Run every item inline in the calling thread — no
            pool, real stack traces, working breakpoints, deterministic
            order. Honors rate_limit, retry, checkpoint, on_progress, and
            max_errors; ``timeout`` is checked between items only (an
            in-flight item cannot be interrupted); ``workers`` and
            ``executor`` are both ignored (debug mode always runs
            in-thread), so one env flag can flip production code into
            debug mode. ``worker_init`` runs once in the calling thread.
        worker_init: Run once in each worker before it takes tasks — open
            one DB connection or load one model per worker, not per item.
            For ``executor="process"`` it must be picklable (module-level
            function); for ``executor="interpreter"`` it must be a named
            module-level function in an importable module (not ``__main__``).
        max_tasks_per_worker: Recycle each process worker after this many
            tasks (guards against native-library memory leaks). Requires
            ``executor="process"``.

    Contextvars set by the caller are visible inside thread-executor
    tasks — each item runs under a fresh copy of the submitting thread's
    context, so correlation IDs survive and writes inside tasks stay
    isolated. Process workers are skipped (contexts don't pickle).

    If the input iterable itself raises mid-run, the error propagates
    promptly: queued work is cancelled, but tasks already running cannot
    be interrupted and may complete — side effects included — in the
    background. If you need no-work-after-error guarantees, materialize
    the input first (``list(items)``) so source errors cannot happen
    mid-run, or use ``async_parallel_map`` (async tasks are cancelled
    and awaited).

    Returns:
        ``ParallelResult`` — acts like a list when all tasks succeed.
    """
    _validate_common(workers, executor, window_size, timeout)
    _validate_max_errors(max_errors)
    _validate_max_deferrals(max_deferrals)
    _validate_stop_on(stop_on)
    _validate_timeout(drain, "drain")
    _validate_interrupt(interrupt)
    _validate_clock(clock, executor, sequential, retry, rate_limit, breaker)
    if not sequential:
        # Debug mode ignores the pool entirely — a process-configured call
        # with a local worker_init must still be one flag away from inline.
        _validate_worker_options(executor, worker_init, max_tasks_per_worker)
        if breaker is not None and executor != "thread":
            raise ValueError(
                f"breaker= is only supported with executor='thread' or "
                f"sequential=True, got executor={executor!r}"
            )
    if checkpoint_version is not None and checkpoint is None:
        raise ValueError("checkpoint_version requires checkpoint=")
    if checkpoint_key is not None and checkpoint is None:
        raise ValueError("checkpoint_key requires checkpoint= to be set")

    with _interrupt_context(stop, interrupt) as effective_stop:
        if sequential:
            return _sequential_collected_map(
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
            )

        return _collected_map(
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
            breaker=breaker,
            clock=clock,
            max_deferrals=max_deferrals,
            worker_init=worker_init,
            max_tasks_per_worker=max_tasks_per_worker,
        )


def _collected_map(
    fn: Callable[..., Any],
    items: Iterable[Any],
    *,
    workers: int | None,
    executor: ExecutorType,
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None,
    timeout: float | None,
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
    caller_stop: StopToken | None = None,
    drain: float | None = None,
    breaker: KeyedBreaker | None = None,
    clock: Clock | None = None,
    max_deferrals: int = 12,
    worker_init: Callable[[], None] | None = None,
    max_tasks_per_worker: int | None = None,
) -> ParallelResult[Any]:
    """The collected-map engine: bounded admission through a window.

    One engine for every non-sequential collected map. Input is
    consumed lazily, at most ``window`` items are unresolved at any
    moment, and the source is never touched after a stop. The window
    is also what makes ``max_errors`` cheap: a dead API costs the
    abort-trigger point plus one window, not thousands of upfront
    submissions. Keeping the window small is deliberate: it bounds
    admission and the completion FIFO while preserving the O(n) driver
    behavior benchmarked in the v0.6 plan.
    """
    keyed = rate_limit if isinstance(rate_limit, KeyedLimiter) else None
    eff_clock = (
        clock
        if clock is not None
        else (keyed._clock if keyed is not None else _SYSTEM_CLOCK)
    )
    bucket = _as_limiter(rate_limit, clock=clock)
    run_stop = stop if stop is not None else StopToken()
    run_ctx = RunContext(limiter=bucket, token=run_stop, caller_stop=caller_stop)
    halt = _RunStop(on_stop=run_ctx.stop)
    task_fn = _build_task_fn(
        fn,
        executor,
        retry,
        bucket,
        run_stop,
        breaker,
        clock,
        stop_on,
        halt,
        keyed_limiter=keyed,
    )
    window = (
        window_size
        if window_size is not None
        else 2 * _effective_workers(workers, executor)
    )
    total = _total_if_known(items)
    source = iter(items)
    results: list[Any] = []
    # Per-index (attempts, duration), grown in lockstep with results.
    # Default (0, 0.0) = "nothing ran this run" — the honest value a cache
    # hit or truncation placeholder keeps; _absorb overwrites with the
    # worker's real receipt.
    meta: list[tuple[int, float]] = []
    keys: list[str | int | bytes | None] = []
    in_flight: dict[Future[_Outcome], int] = {}
    breaker_probe: dict[int, tuple[str | int | bytes, bool]] = {}
    keyed_in_flight: dict[int, KeyType] = {}
    key_queues: OrderedDict[KeyType, deque[tuple[int, Any]]] = OrderedDict()
    buffered_count = 0
    max_buffered = max(window * 64, 4096)
    deferred_heap: list[tuple[float, int, Any, int, str]] = []
    item_payloads: dict[int, Any] = {}
    defer_counts: dict[int, int] = {}
    source_exhausted = False
    next_wake: float | None = None
    has_in_flight_blocked = False
    # (future, index, outcome, infrastructure_error). Thread workers enqueue
    # from inside the submitted callable, before their Future becomes done;
    # process/interpreter workers enqueue from the Future callback. That makes
    # a live completion visible before a later checkpoint hit even when the
    # source observes Future.result() immediately.
    completions: queue.Queue[
        tuple[Future[_Outcome] | None, int, _Outcome | None, BaseException | None]
    ] = queue.Queue()
    future_by_idx: dict[int, Future[_Outcome]] = {}
    publication = threading.Condition()
    published: set[Future[_Outcome]] = set()
    completed = 0
    failures = 0
    deadline = (eff_clock.now() + timeout) if timeout is not None else None

    store = (
        _open_checkpoint(checkpoint, fn, checkpoint_key, checkpoint_version)
        if checkpoint is not None
        else None
    )
    pool = _make_pool(executor, workers, worker_init, max_tasks_per_worker)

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
            Future[_Outcome] | None,
            int,
            _Outcome | None,
            BaseException | None,
        ],
    ) -> None:
        nonlocal completed
        future, idx, outcome, infrastructure_error = event
        if future is None and outcome is None and infrastructure_error is None:
            # Checkpoint hit.
            completed += 1
            _report_result(idx)
            _report()
            return
        if future is None:
            # Thread workers publish their outcome before returning, so the
            # Future may not be done yet. Remove it by index and absorb the
            # already-published payload directly.
            submitted = future_by_idx.pop(idx)
            in_flight.pop(submitted, None)
            _absorb_payload(outcome, infrastructure_error, idx)
            return
        if future.cancelled() or future not in in_flight:
            return
        future_by_idx.pop(idx, None)
        in_flight.pop(future, None)
        _absorb(future, idx)

    def _drain_completions() -> int:
        drained = 0
        while True:
            try:
                event = completions.get_nowait()
            except queue.Empty:
                return drained
            _consume_completion(event)
            drained += 1

    def _launch_item(idx: int, item: Any, kkey: KeyType | None) -> bool:
        """Apply breaker/global-limiter admission and submit *item* to the pool."""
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
                    completions.put((None, idx, None, None))
                    _drain_completions()
                    return False
                breaker_probe[idx] = (bkey, is_probe)
            if bucket is not None:
                budget = (
                    max(0.0, deadline - eff_clock.now())
                    if deadline is not None
                    else None
                )
                stop_wait = run_stop._wait
                if not bucket._wait_interruptible(timeout=budget, stop_wait=stop_wait):
                    if breaker is not None and idx in breaker_probe:
                        bkey_p, is_p = breaker_probe.pop(idx)
                        if is_p:
                            breaker._on_probe_aborted(bkey_p)
                    if keyed is not None and kkey is not None:
                        keyed._release(kkey)
                    if run_stop.stopped:
                        results[idx] = _Failure(
                            _stop_outcome_error(
                                halt, "cancelled while waiting for a rate-limit slot"
                            )
                        )
                        halt.stop(RunStatus.CANCELLED)
                    else:
                        assert timeout is not None
                        results[idx] = _timeout_failure(timeout, idx)
                        halt.stop(RunStatus.TIMED_OUT)
                    return False
            item_payloads[idx] = item
            if keyed is not None and kkey is not None:
                keyed_in_flight[idx] = kkey
            if executor == "thread":

                def _run_and_enqueue(
                    value: Any,
                    item_idx: int = idx,
                    item_kkey: KeyType | None = kkey,
                ) -> _Outcome:
                    try:
                        outcome = (
                            task_fn(value, keyed_key=item_kkey)
                            if item_kkey is not None
                            else task_fn(value)
                        )
                    except BaseException as exc:
                        completions.put((None, item_idx, None, exc))
                        raise
                    completions.put((None, item_idx, outcome, None))
                    if outcome.fatal and outcome.error is not None:
                        halt.stop(RunStatus.ABORTED, error=outcome.error)
                    return outcome

                ctx_token = _CURRENT_RUN.set(run_ctx)
                try:
                    future = _submit_task(pool, executor, _run_and_enqueue, item)
                finally:
                    _CURRENT_RUN.reset(ctx_token)
            else:
                future = _submit_task(pool, executor, task_fn, item)
            in_flight[future] = idx
            future_by_idx[idx] = future

            def _enqueue_done(done: Future[_Outcome], item_idx: int = idx) -> None:
                completions.put((done, item_idx, None, None))
                with publication:
                    published.add(done)
                    publication.notify_all()

            if executor != "thread":
                future.add_done_callback(_enqueue_done)
            return True
        except BaseException:
            if keyed is not None and kkey is not None:
                keyed_in_flight.pop(idx, None)
                keyed._release(kkey)
            raise

    def _submit_next() -> bool:
        nonlocal completed, buffered_count, source_exhausted, next_wake
        nonlocal has_in_flight_blocked
        next_wake = None
        has_in_flight_blocked = False
        if run_stop.stopped:
            halt.stop(RunStatus.CANCELLED)
            return False
        if deadline is not None and eff_clock.now() >= deadline:
            halt.stop(RunStatus.TIMED_OUT)
            return False

        # 1. Re-admit any ready deferred items first.
        now = eff_clock.now()
        while deferred_heap and deferred_heap[0][0] <= now:
            _until, d_idx, d_item, _dcount, _dreason = heapq.heappop(deferred_heap)
            if keyed is not None:
                kkey = keyed._extract_key(d_item)
                if kkey not in key_queues:
                    admitted, _delay = keyed._try_admit(kkey)
                    if admitted:
                        if _launch_item(d_idx, d_item, kkey):
                            return True
                        if halt.stopped:
                            return False
                        continue
                key_queues.setdefault(kkey, deque()).append((d_idx, d_item))
                buffered_count += 1
            else:
                if _launch_item(d_idx, d_item, None):
                    return True
                if halt.stopped:
                    return False

        # 2. Check queued keys ONCE per _submit_next call in per-key FIFO order.
        earliest_delay = math.inf
        if keyed is not None and key_queues:
            for kkey in list(key_queues.keys()):
                while kkey in key_queues:
                    admitted, delay = keyed._try_admit(kkey)
                    if admitted:
                        q = key_queues[kkey]
                        q_idx, q_item = q.popleft()
                        buffered_count -= 1
                        if not q:
                            del key_queues[kkey]
                        else:
                            key_queues.move_to_end(kkey)
                        if _launch_item(q_idx, q_item, kkey):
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
            try:
                item = next(source)
            except StopIteration:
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
                if executor != "thread":
                    with publication:
                        while any(
                            future.done() and future not in published
                            for future in in_flight
                        ):
                            publication.wait()
                completions.put((None, idx, None, None))
                _drain_completions()
                if halt.stopped:
                    return False
                continue
            if run_stop.stopped:
                results[idx] = _Failure(
                    _stop_outcome_error(halt, "cancelled by StopToken")
                )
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
                    admitted, delay = keyed._try_admit(kkey)
                    if admitted:
                        if _launch_item(idx, item, kkey):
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

            if _launch_item(idx, item, None):
                return True
            if halt.stopped:
                return False

        candidates: list[float] = []
        if deferred_heap:
            candidates.append(deferred_heap[0][0])
        if math.isfinite(earliest_delay):
            candidates.append(eff_clock.now() + earliest_delay)
        next_wake = min(candidates) if candidates else None
        return False

    def _absorb_payload(
        outcome: _Outcome | None,
        infrastructure_error: BaseException | None,
        idx: int,
    ) -> None:
        nonlocal completed, failures
        if keyed is not None and idx in keyed_in_flight:
            keyed._release(keyed_in_flight.pop(idx))
        orig_item = item_payloads.pop(idx, _MISSING)
        error: Exception | None
        if infrastructure_error is not None:
            if not isinstance(infrastructure_error, Exception):
                raise infrastructure_error
            error = infrastructure_error
            # No _Outcome came back (pool/worker died): one dispatch,
            # duration unmeasured. Never 0 — the item did run.
            meta[idx] = (1, 0.0)
        else:
            assert outcome is not None
            if outcome.deferred_until is not None:
                if breaker is not None and idx in breaker_probe:
                    bkey_p, is_p = breaker_probe.pop(idx)
                    if is_p:
                        breaker._on_probe_aborted(bkey_p)
                dcount = defer_counts.get(idx, 0) + 1
                defer_counts[idx] = dcount
                if dcount > max_deferrals:
                    error = Starved(dcount, outcome.deferred_reason)
                    meta[idx] = (0, outcome.duration)
                    results[idx] = _Failure(error)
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
            # Outside the except: a checkpoint write failure raises
            # CheckpointError instead of mislabeling a success as a failure.
            if store is not None:
                store.put(idx, results[idx])
        completed += 1
        _report_result(idx)
        _report()

    def _absorb(future: Future[_Outcome], idx: int) -> None:
        try:
            outcome = future.result()
        except Exception as exc:
            _absorb_payload(None, exc, idx)
        else:
            _absorb_payload(outcome, None, idx)

    # The mid-fill absorb sweep exists so a dead API stops admission
    # mid-fill (max_errors) and so progress stays timely while a rate
    # limiter stretches the fill over seconds. Without either, filling
    # is fast and the sweep is only an O(window) scan per admission.
    sweep_mid_fill = (
        max_errors is not None
        or stop_on is not None
        or bucket is not None
        or breaker is not None
    )

    # THE DRIVER LOOP — one lap:
    #
    #   1. deadline gate   expired? stop before admitting anything
    #                      (timeout=0 must run zero tasks)
    #   2. fill window     _submit_next() pulls from the source: cache
    #                      hits absorbed inline, pacing waits bounded by
    #                      the deadline; the sweep absorbs completions
    #                      between paced submissions
    #   3. stop check      a stop raised during the fill (mid-fill abort,
    #                      pacing timeout) must not reach the blocking wait
    #   4. block           wait for one completion, bounded by the deadline
    #   5. absorb, lap     classify results; the Nth failure stops the run
    #
    # The order is load-bearing: every place a stop reason can be set is
    # followed by a stop check *before* the next blocking point, so no
    # stop is ever delayed by a wait it no longer needs — that ordering
    # is what the v0.5/v0.6 review races were about. The aftermath below
    # the loop fills unresolved slots according to the stop reason and
    # never touches the source again (no-drain).
    try:
        while True:
            # Stop first, then deadline — an already-stopped token or
            # already-expired timeout must not admit any work at all.
            if run_stop.stopped:
                halt.stop(RunStatus.CANCELLED)
                break
            if deadline is not None and eff_clock.now() >= deadline:
                halt.stop(RunStatus.TIMED_OUT)
                break
            while not halt.stopped and len(in_flight) < window:
                if not _submit_next():
                    break
                if sweep_mid_fill:
                    _drain_completions()
            # A mid-fill abort must stop here — falling through to the
            # blocking wait would delay the abort by a task completion
            # (or repackage it as a timeout if the deadline fires first).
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
                    keyed._wait_for_release(rem_budget)
                    continue
                if next_wake is not None:
                    if deadline is not None and next_wake > deadline:
                        halt.stop(RunStatus.TIMED_OUT)
                        break
                    sleep_for = max(0.0, next_wake - eff_clock.now())
                    if sleep_for > 0:
                        if eff_clock is _SYSTEM_CLOCK:
                            if run_stop._wait(sleep_for):
                                halt.stop(RunStatus.CANCELLED)
                                break
                        else:
                            eff_clock.sleep(sleep_for)
                continue
            # The completion wait is sliced when a StopToken is present
            # (~100ms cancel latency); without one it blocks exactly as
            # before, bounded only by the deadline.
            event: (
                tuple[
                    Future[_Outcome] | None,
                    int,
                    _Outcome | None,
                    BaseException | None,
                ]
                | None
            ) = None
            while True:
                wait_timeout: float | None = None
                if deadline is not None and eff_clock is _SYSTEM_CLOCK:
                    wait_timeout = max(0.0, deadline - eff_clock.now())
                if next_wake is not None and eff_clock is _SYSTEM_CLOCK:
                    wake_in = max(0.0, next_wake - eff_clock.now())
                    wait_timeout = (
                        wake_in if wait_timeout is None else min(wait_timeout, wake_in)
                    )
                wait_timeout = 0.1 if wait_timeout is None else min(wait_timeout, 0.1)
                try:
                    event = completions.get(timeout=wait_timeout)
                except queue.Empty:
                    event = None
                if event is not None:
                    break
                if run_stop.stopped:
                    halt.stop(RunStatus.CANCELLED)
                    break
                if deadline is not None and eff_clock.now() >= deadline:
                    halt.stop(RunStatus.TIMED_OUT)
                    break
                if next_wake is not None and eff_clock.now() >= next_wake:
                    break
            if event is not None:
                _consume_completion(event)
                _drain_completions()
            if halt.stopped:
                break

        # Aftermath fills never touch the source again: a poison, blocking,
        # or infinite input must not be consumed after the run has stopped.
        # Sized inputs get one placeholder per unseen item (by count);
        # unsized inputs yield a shorter result — documented.
        unstarted_indices: list[int] = []
        if halt.stopped:
            _drain_completions()
            if drain is not None and in_flight:
                # Cancel queued (not-yet-started) futures immediately; let
                # already-running items finish within the bounded drain window
                # so their real outcomes land in results and the checkpoint.
                for future in list(in_flight):
                    if future.cancel():
                        idx = in_flight.pop(future)
                        future_by_idx.pop(idx, None)
                        unstarted_indices.append(idx)
                drain_deadline = time.monotonic() + drain
                while in_flight:
                    remaining = drain_deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        event = completions.get(timeout=min(remaining, 0.05))
                    except queue.Empty:
                        continue
                    _consume_completion(event)
                    _drain_completions()
            else:
                for future in in_flight:
                    future.cancel()

        for d_until, d_idx, _d_item, _dcount, d_reason in deferred_heap:
            if results[d_idx] is _PENDING:
                results[d_idx] = _Failure(Deferred(d_until, d_reason))
        for q in key_queues.values():
            for q_idx, _q_item in q:
                unstarted_indices.append(q_idx)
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
        if keyed is not None and keyed_in_flight:
            for kkey_rem in list(keyed_in_flight.values()):
                keyed._release(kkey_rem)
            keyed_in_flight.clear()
        # Release any in-flight half-open breaker probes even on escaping errors.
        if breaker is not None and breaker_probe:
            for bkey_p, is_p in list(breaker_probe.values()):
                if is_p:
                    breaker._on_probe_aborted(bkey_p)
            breaker_probe.clear()
        # Every stop — timeout, abort, or an escaping driver error — cancels
        # queued work. Without drain= (or if tasks hung past drain=, or an
        # exception is escaping), return promptly without waiting on workers.
        stopped = halt.stopped or sys.exc_info()[0] is not None
        wait_for_pool = (not stopped) or (
            drain is not None and not in_flight and sys.exc_info()[0] is None
        )
        pool.shutdown(wait=wait_for_pool, cancel_futures=stopped)
        if store is not None:
            store.close()

    return ParallelResult(
        results, status=halt.status, meta=meta, keys=keys, stop_error=halt.error
    )


def _sequential_collected_map(
    fn: Callable[..., Any],
    items: Iterable[Any],
    *,
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None,
    timeout: float | None,
    on_progress: Callable[[int, int], None] | None,
    on_result: Callable[[ItemResult[Any]], None] | None,
    retry: Retry | None,
    item_key: Callable[[Any], str | int | bytes] | None,
    checkpoint: str | Path | None,
    checkpoint_key: Callable[[Any], str | int | bytes] | None,
    checkpoint_version: Any = None,
    max_errors: int | None,
    stop_on: StopOn | None = None,
    stop: StopToken | None = None,
    caller_stop: StopToken | None = None,
    breaker: KeyedBreaker | None = None,
    clock: Clock | None = None,
    max_deferrals: int = 12,
    worker_init: Callable[[], None] | None,
) -> ParallelResult[Any]:
    """The debug engine: every item runs inline in the calling thread.

    No pool, no futures — real stack traces and working breakpoints.
    ``timeout`` is checked between items only (an in-flight item cannot
    be interrupted). On timeout or abort, sized inputs fill by count and
    unsized inputs return a shorter result — same policy as the windowed
    engine. ``worker_init`` runs once, here, in the calling thread.
    """
    keyed = rate_limit if isinstance(rate_limit, KeyedLimiter) else None
    eff_clock = (
        clock
        if clock is not None
        else (keyed._clock if keyed is not None else _SYSTEM_CLOCK)
    )
    bucket = _as_limiter(rate_limit, clock=clock)
    run_stop = stop if stop is not None else StopToken()
    run_ctx = RunContext(limiter=bucket, token=run_stop, caller_stop=caller_stop)
    halt = _RunStop(on_stop=run_ctx.stop)
    task_fn = _build_task_fn(
        fn,
        "thread",
        retry,
        bucket,
        run_stop,
        breaker,
        clock,
        stop_on,
        halt,
        keyed_limiter=keyed,
    )
    total = _total_if_known(items)
    deadline = (eff_clock.now() + timeout) if timeout is not None else None
    results: list[Any] = []
    meta: list[tuple[int, float]] = []
    keys: list[str | int | bytes | None] = []
    completed = 0
    failures = 0
    deferred_heap: list[tuple[float, int, Any, int, str]] = []
    defer_counts: dict[int, int] = {}
    key_queues: OrderedDict[KeyType, deque[tuple[int, Any]]] = OrderedDict()
    buffered_count = 0
    max_buffered = 4096
    source = iter(items)
    source_exhausted = False

    store = (
        _open_checkpoint(checkpoint, fn, checkpoint_key, checkpoint_version)
        if checkpoint is not None
        else None
    )
    if worker_init is not None:
        worker_init()

    def _run_seq_item(idx: int, item: Any, kkey: KeyType | None) -> bool:
        """Execute one ready item inline. Returns False if the run halted."""
        nonlocal completed, failures
        seq_bkey: str | int | bytes | None = None
        seq_is_probe = False
        probe_active = False
        try:
            if breaker is not None:
                seq_bkey = breaker._extract_key(item)
                allowed, seq_is_probe = breaker._admit(seq_bkey)
                if not allowed:
                    results[idx] = _Failure(
                        Skipped(_format_breaker_reason(seq_bkey), key=seq_bkey)
                    )
                    completed += 1
                    if on_result:
                        on_result(
                            _stored_item_result(
                                idx, results[idx], 0, 0.0, key=keys[idx]
                            )
                        )
                    if on_progress:
                        on_progress(completed, _progress_total(total, results))
                    return True
            probe_active = breaker is not None and seq_is_probe
            if bucket is not None:
                budget = (
                    max(0.0, deadline - eff_clock.now())
                    if deadline is not None
                    else None
                )
                stop_wait = run_stop._wait
                if not bucket._wait_interruptible(timeout=budget, stop_wait=stop_wait):
                    if run_stop.stopped:
                        results[idx] = _Failure(
                            _stop_outcome_error(
                                halt,
                                "cancelled while waiting for a rate-limit slot",
                            )
                        )
                        halt.stop(RunStatus.CANCELLED)
                    else:
                        assert timeout is not None
                        results[idx] = _timeout_failure(timeout, idx)
                        halt.stop(RunStatus.TIMED_OUT)
                    return False
            if run_stop.stopped:
                results[idx] = _Failure(
                    _stop_outcome_error(halt, "cancelled by StopToken")
                )
                halt.stop(RunStatus.CANCELLED)
                return False
            ctx_token = _CURRENT_RUN.set(run_ctx)
            try:
                outcome = (
                    task_fn(item, keyed_key=kkey) if kkey is not None else task_fn(item)
                )
            finally:
                _CURRENT_RUN.reset(ctx_token)
            if outcome.deferred_until is not None:
                dcount = defer_counts.get(idx, 0) + 1
                defer_counts[idx] = dcount
                if dcount > max_deferrals:
                    meta[idx] = (0, outcome.duration)
                    results[idx] = _Failure(Starved(dcount, outcome.deferred_reason))
                    failures += 1
                else:
                    heapq.heappush(
                        deferred_heap,
                        (
                            outcome.deferred_until,
                            idx,
                            item,
                            dcount,
                            outcome.deferred_reason,
                        ),
                    )
                    return True
            else:
                meta[idx] = (outcome.attempts, outcome.duration)
                if outcome.fatal and outcome.error is not None:
                    results[idx] = _Failure(outcome.error)
                    failures += 1
                    halt.stop(RunStatus.ABORTED, error=outcome.error)
                elif outcome.stopped and outcome.error is not None:
                    results[idx] = _Failure(outcome.error)
                    halt.stop(RunStatus.CANCELLED)
                    return False
                elif outcome.error is not None:
                    if breaker is not None and seq_bkey is not None:
                        breaker._on_exception(
                            seq_bkey,
                            outcome.error,
                            is_probe=seq_is_probe,
                            refused=outcome.refused,
                        )
                        probe_active = False
                    results[idx] = _Failure(outcome.error)
                    failures += 1
                else:
                    if breaker is not None and seq_bkey is not None:
                        breaker._on_success(seq_bkey, is_probe=seq_is_probe)
                        probe_active = False
                    results[idx] = outcome.value
                    if store is not None:
                        store.put(idx, results[idx])
        finally:
            if keyed is not None and kkey is not None:
                keyed._release(kkey)
            if probe_active and breaker is not None and seq_bkey is not None:
                breaker._on_probe_aborted(seq_bkey)
        completed += 1
        if on_result:
            on_result(
                _stored_item_result(
                    idx,
                    results[idx],
                    meta[idx][0],
                    meta[idx][1],
                    key=keys[idx],
                )
            )
        if on_progress:
            on_progress(completed, _progress_total(total, results))
        if halt.stopped:
            return False
        if run_stop.stopped:
            halt.stop(RunStatus.CANCELLED)
            return False
        if max_errors is not None and failures >= max_errors:
            halt.stop(RunStatus.ABORTED)
            return False
        return True

    try:
        while True:
            if run_stop.stopped:
                halt.stop(RunStatus.CANCELLED)
                break
            if deadline is not None and eff_clock.now() >= deadline:
                halt.stop(RunStatus.TIMED_OUT)
                break

            # 1. Re-admit ready deferred items.
            now = eff_clock.now()
            ran = False
            while deferred_heap and deferred_heap[0][0] <= now:
                _u, d_idx, d_item, _dc, _dr = heapq.heappop(deferred_heap)
                if keyed is not None:
                    dk = keyed._extract_key(d_item)
                    if dk not in key_queues:
                        adm, _del = keyed._try_admit(dk)
                        if adm:
                            ran = True
                            if not _run_seq_item(d_idx, d_item, dk):
                                break
                            now = eff_clock.now()
                            continue
                    key_queues.setdefault(dk, deque()).append((d_idx, d_item))
                    buffered_count += 1
                else:
                    ran = True
                    if not _run_seq_item(d_idx, d_item, None):
                        break
                    now = eff_clock.now()
            if halt.stopped:
                break
            if ran:
                continue

            # 2. Check queued keys.
            earliest_delay = math.inf
            if keyed is not None and key_queues:
                for kkey in list(key_queues.keys()):
                    adm, delay = keyed._try_admit(kkey)
                    if adm:
                        q = key_queues[kkey]
                        q_idx, q_item = q.popleft()
                        buffered_count -= 1
                        if not q:
                            del key_queues[kkey]
                        else:
                            key_queues.move_to_end(kkey)
                        ran = True
                        if not _run_seq_item(q_idx, q_item, kkey):
                            break
                        break
                    if delay < earliest_delay:
                        earliest_delay = delay
            if halt.stopped:
                break
            if ran:
                continue

            # 3. Pull next item from source.
            if not source_exhausted and (
                keyed is None or buffered_count < max_buffered
            ):
                try:
                    item = next(source)
                except StopIteration:
                    source_exhausted = True
                else:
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
                        completed += 1
                        if on_result:
                            on_result(
                                _stored_item_result(
                                    idx, results[idx], 0, 0.0, key=keys[idx]
                                )
                            )
                        if on_progress:
                            on_progress(completed, _progress_total(total, results))
                        continue
                    if run_stop.stopped:
                        results[idx] = _Failure(
                            _stop_outcome_error(halt, "cancelled by StopToken")
                        )
                        halt.stop(RunStatus.CANCELLED)
                        break
                    if deadline is not None and eff_clock.now() >= deadline:
                        assert timeout is not None
                        results[idx] = _timeout_failure(timeout, idx)
                        halt.stop(RunStatus.TIMED_OUT)
                        break
                    if keyed is not None:
                        kkey = keyed._extract_key(item)
                        if kkey not in key_queues:
                            adm, delay = keyed._try_admit(kkey)
                            if adm:
                                if not _run_seq_item(idx, item, kkey):
                                    break
                                continue
                            if delay < earliest_delay:
                                earliest_delay = delay
                        key_queues.setdefault(kkey, deque()).append((idx, item))
                        buffered_count += 1
                        continue
                    if not _run_seq_item(idx, item, None):
                        break
                    continue

            # 4. Nothing immediately ready — sleep until next deferred/key wake.
            if not deferred_heap and not key_queues:
                break
            candidates: list[float] = []
            if deferred_heap:
                candidates.append(deferred_heap[0][0])
            if math.isfinite(earliest_delay):
                candidates.append(eff_clock.now() + earliest_delay)
            if not candidates:
                # Blocked on another thread's shared max_in_flight slot.
                if keyed is not None:
                    rem_budget = (
                        max(0.0, deadline - eff_clock.now())
                        if deadline is not None
                        else None
                    )
                    if rem_budget is not None and rem_budget <= 0:
                        halt.stop(RunStatus.TIMED_OUT)
                        break
                    keyed._wait_for_release(rem_budget)
                    continue
                break
            wake_at = min(candidates)
            if deadline is not None and wake_at > deadline:
                halt.stop(RunStatus.TIMED_OUT)
                break
            sleep_for = max(0.0, wake_at - eff_clock.now())
            if sleep_for > 0:
                if eff_clock is _SYSTEM_CLOCK:
                    if run_stop._wait(sleep_for):
                        halt.stop(RunStatus.CANCELLED)
                        break
                else:
                    eff_clock.sleep(sleep_for)

        # Same no-drain policy as the windowed engine: never touch the
        # source after the stop.
        for d_until, d_idx, _d_item, _dc, d_reason in deferred_heap:
            if results[d_idx] is _PENDING:
                results[d_idx] = _Failure(Deferred(d_until, d_reason))
        seq_unstarted = [q_idx for q in key_queues.values() for q_idx, _ in q]
        if halt.timed_out:
            assert timeout is not None
            _mark_timeout_indices(results, seq_unstarted, timeout)
            if total is not None:
                for idx in range(len(results), total):
                    results.append(_timeout_failure(timeout, idx))
                    meta.append((0, 0.0))
                    keys.append(None)
        elif halt.cancelled:
            for q_idx in seq_unstarted:
                if results[q_idx] is _PENDING:
                    results[q_idx] = _Failure(Cancelled("cancelled by StopToken"))
            if total is not None:
                pad = total - len(results)
                results.extend(
                    _Failure(Cancelled("cancelled by StopToken")) for _ in range(pad)
                )
                meta.extend((0, 0.0) for _ in range(pad))
                keys.extend(None for _ in range(pad))
        elif halt.aborted:
            reason = (
                f"aborted by stop_on ({type(halt.error).__name__})"
                if halt.error is not None
                else f"aborted after {failures} failures (max_errors={max_errors})"
            )
            for q_idx in seq_unstarted:
                if results[q_idx] is _PENDING:
                    results[q_idx] = _Failure(Aborted(reason))
            if total is not None:
                pad = total - len(results)
                results.extend(_Failure(Aborted(reason)) for _ in range(pad))
                meta.extend((0, 0.0) for _ in range(pad))
                keys.extend(None for _ in range(pad))
    finally:
        if store is not None:
            store.close()

    return ParallelResult(
        results, status=halt.status, meta=meta, keys=keys, stop_error=halt.error
    )


def _sequential_iter(
    fn: Callable[..., Any],
    items: Iterable[Any],
    *,
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None,
    retry: Retry | None,
    item_key: Callable[[Any], str | int | bytes] | None,
    on_progress: Callable[[int, int], None] | None,
    max_errors: int | None,
    stop_on: StopOn | None = None,
    clock: Clock | None = None,
    max_deferrals: int = 12,
    worker_init: Callable[[], None] | None,
) -> Iterator[ItemResult[Any]]:
    """Streaming twin of the debug engine — inline, inherently ordered."""
    keyed = rate_limit if isinstance(rate_limit, KeyedLimiter) else None
    eff_clock = (
        clock
        if clock is not None
        else (keyed._clock if keyed is not None else _SYSTEM_CLOCK)
    )
    bucket = _as_limiter(rate_limit, clock=clock)
    run_stop = StopToken()
    run_ctx = RunContext(limiter=bucket, token=run_stop)
    halt = _RunStop(on_stop=run_ctx.stop)
    task_fn = _build_task_fn(
        fn,
        "thread",
        retry,
        bucket,
        run_stop,
        clock=clock,
        stop_on=stop_on,
        halt=halt,
        keyed_limiter=keyed,
    )
    total = _total_if_known(items)
    if worker_init is not None:
        worker_init()
    failures = 0
    for idx, item in enumerate(items):
        if halt.stopped or run_stop.stopped:
            return
        key = _validate_item_key(item_key(item)) if item_key is not None else None
        kkey = keyed._extract_key(item) if keyed is not None else None
        dcount = 0
        while True:
            if keyed is not None and kkey is not None:
                while True:
                    if halt.stopped or run_stop.stopped:
                        return
                    adm, delay = keyed._try_admit(kkey)
                    if adm:
                        break
                    if math.isinf(delay):
                        keyed._wait_for_release(0.02)
                    elif delay > 0:
                        if eff_clock is _SYSTEM_CLOCK:
                            if run_stop._wait(delay):
                                return
                        else:
                            eff_clock.sleep(delay)
            elif bucket and not bucket._wait_interruptible(stop_wait=run_stop._wait):
                return
            ctx_token = _CURRENT_RUN.set(run_ctx)
            try:
                outcome = (
                    task_fn(item, keyed_key=kkey) if kkey is not None else task_fn(item)
                )
            finally:
                _CURRENT_RUN.reset(ctx_token)
                if keyed is not None and kkey is not None:
                    keyed._release(kkey)
            if outcome.deferred_until is not None:
                until_at = outcome.deferred_until
                dcount += 1
                if dcount > max_deferrals:
                    outcome = _Outcome(
                        None,
                        Starved(dcount, outcome.deferred_reason),
                        0,
                        outcome.duration,
                    )
                    break
                sleep_for = max(0.0, until_at - eff_clock.now())
                if sleep_for > 0:
                    if eff_clock is _SYSTEM_CLOCK:
                        if run_stop._wait(sleep_for):
                            return
                    else:
                        eff_clock.sleep(sleep_for)
                continue
            break
        result = _item_result(idx, outcome, key=key)
        if on_progress:
            done = idx + 1
            on_progress(done, total if total is not None else done)
        yield result
        if outcome.fatal or halt.stopped or run_stop.stopped:
            return
        if not result.ok:
            failures += 1
            if max_errors is not None and failures >= max_errors:
                run_ctx.stop()
                return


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
    stop_on: StopOn | None = None,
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
    if executor in ("process", "interpreter"):
        resolved = _resolve_process_target(fn)
        # The wrapper below hides fn's qualname from _build_task_fn, so the
        # interpreter __main__ rejection must happen here. Sequential runs
        # inline where __main__ is visible — no rejection there.
        if executor == "interpreter" and not sequential:
            _reject_interpreter_main_target(fn, resolved)
        if resolved is not None:
            module_name, qualname = resolved
            return parallel_map(
                functools.partial(
                    _call_resolved_args,
                    module_name=module_name,
                    qualname=qualname,
                ),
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

    # Wrap fn instead of packing items: the input passes through
    # untouched, so starmap keeps the engine contract — lazy
    # consumption, sized-ness, no-drain. (The old packing list-comp
    # materialized generators before the engine ever saw them.)
    return parallel_map(
        functools.partial(_apply_star, fn),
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
    clock: Clock | None = None,
    max_deferrals: int = 12,
    sequential: bool = False,
    worker_init: Callable[[], None] | None = None,
    max_tasks_per_worker: int | None = None,
) -> Iterator[ItemResult[R]]:
    """Execute *fn* over *items* in parallel, yielding ``ItemResult`` in
    completion order (or input order with ``ordered=True``).

    Results stream as tasks finish — a bounded window of items is in
    flight at any moment, so memory stays constant and a straggler delays
    only itself, never the items behind it. Input is consumed lazily,
    exactly one window ahead of the yields; generators are never
    materialized.

    ``window_size`` sets the window: the maximum number of
    submitted-but-unyielded items (default ``2 × workers``). It is a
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

    Breaking out of the loop closes the generator: submission stops and
    not-yet-started tasks are cancelled. Tasks already running in a
    worker thread or process cannot be interrupted and finish in the
    background.

    ``sequential=True`` runs every item inline in the calling thread
    (debug mode — no pool, real stack traces; inherently in input
    order). ``worker_init`` runs once per worker before it takes tasks;
    ``max_tasks_per_worker`` recycles process workers. Caller
    contextvars are visible inside thread-executor tasks.

    ``item_key`` is a fast synchronous function evaluated on the driver before
    submission. Its ``str``/``int``/``bytes`` value is attached to every
    yielded ``ItemResult``; ``index`` remains the ordering field.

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
        _validate_worker_options(executor, worker_init, max_tasks_per_worker)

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
            clock=clock,
            max_deferrals=max_deferrals,
            worker_init=worker_init,
        )
        return

    keyed = rate_limit if isinstance(rate_limit, KeyedLimiter) else None
    eff_clock = (
        clock
        if clock is not None
        else (keyed._clock if keyed is not None else _SYSTEM_CLOCK)
    )
    bucket = _as_limiter(rate_limit, clock=clock)
    run_stop = StopToken()
    run_ctx = RunContext(limiter=bucket, token=run_stop)
    halt = _RunStop(on_stop=run_ctx.stop)
    task_fn = _build_task_fn(
        fn,
        executor,
        retry,
        bucket,
        run_stop,
        clock=clock,
        stop_on=stop_on,
        halt=halt,
        keyed_limiter=keyed,
    )
    window = (
        window_size
        if window_size is not None
        else 2 * _effective_workers(workers, executor)
    )
    total = _total_if_known(items)
    source = enumerate(items)
    source_exhausted = False
    seen = 0
    completed = 0
    failures = 0
    yielded_failures = 0
    in_flight: dict[Future[_Outcome], int] = {}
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

    pool = _make_pool(executor, workers, worker_init, max_tasks_per_worker)

    def _launch_iter_item(idx: int, item: Any, kkey: KeyType | None) -> bool:
        if bucket and not bucket._wait_interruptible(stop_wait=run_stop._wait):
            if keyed is not None and kkey is not None:
                keyed._release(kkey)
            return False
        if halt.stopped or run_stop.stopped:
            if keyed is not None and kkey is not None:
                keyed._release(kkey)
            return False
        item_payloads[idx] = item
        if keyed is not None and kkey is not None:
            keyed_in_flight[idx] = kkey
        ctx_token = _CURRENT_RUN.set(run_ctx)
        try:
            call_fn = (
                functools.partial(task_fn, keyed_key=kkey)
                if kkey is not None
                else task_fn
            )
            in_flight[_submit_task(pool, executor, call_fn, item)] = idx
        finally:
            _CURRENT_RUN.reset(ctx_token)
        return True

    def _submit_next(*, allow_pull: bool = True) -> bool:
        nonlocal seen, source_exhausted, buffered_count, next_wake
        nonlocal has_in_flight_blocked
        next_wake = None
        has_in_flight_blocked = False
        if halt.stopped or run_stop.stopped:
            return False
        now = eff_clock.now()
        while deferred_heap and deferred_heap[0][0] <= now:
            _u, d_idx, d_item, _dc, _dr = heapq.heappop(deferred_heap)
            if keyed is not None:
                dk = keyed._extract_key(d_item)
                if dk not in key_queues:
                    adm, _del = keyed._try_admit(dk)
                    if adm:
                        return _launch_iter_item(d_idx, d_item, dk)
                key_queues.setdefault(dk, deque()).append((d_idx, d_item))
                buffered_count += 1
            else:
                return _launch_iter_item(d_idx, d_item, None)

        earliest_delay = math.inf
        if keyed is not None and key_queues:
            for kkey in list(key_queues.keys()):
                adm, delay = keyed._try_admit(kkey)
                if adm:
                    q = key_queues[kkey]
                    q_idx, q_item = q.popleft()
                    buffered_count -= 1
                    if not q:
                        del key_queues[kkey]
                    else:
                        key_queues.move_to_end(kkey)
                    return _launch_iter_item(q_idx, q_item, kkey)
                if math.isinf(delay):
                    has_in_flight_blocked = True
                elif delay < earliest_delay:
                    earliest_delay = delay

        while (
            allow_pull
            and not source_exhausted
            and (keyed is None or buffered_count < max_buffered)
        ):
            try:
                idx, item = next(source)
            except StopIteration:
                source_exhausted = True
                break

            seen += 1
            keys[idx] = (
                _validate_item_key(item_key(item)) if item_key is not None else None
            )
            if keyed is not None:
                kkey = keyed._extract_key(item)
                if kkey not in key_queues:
                    adm, delay = keyed._try_admit(kkey)
                    if adm:
                        return _launch_iter_item(idx, item, kkey)
                    if math.isinf(delay):
                        has_in_flight_blocked = True
                    elif delay < earliest_delay:
                        earliest_delay = delay
                key_queues.setdefault(kkey, deque()).append((idx, item))
                buffered_count += 1
                continue
            return _launch_iter_item(idx, item, None)

        cands: list[float] = []
        if deferred_heap:
            cands.append(deferred_heap[0][0])
        if math.isfinite(earliest_delay):
            cands.append(eff_clock.now() + earliest_delay)
        next_wake = min(cands) if cands else None
        return False

    def _failures_pending() -> tuple[int, bool]:
        # Completed-but-unprocessed failures, peeked without consuming
        # (Future.result() on a done future is idempotent). With a rate
        # limiter, filling the window can take whole seconds — a dead API
        # must stop admission mid-fill, not after the window is paid for.
        n = 0
        has_fatal = False
        for f in list(in_flight):
            if f.done():
                try:
                    out = f.result()
                    if out.fatal:
                        has_fatal = True
                    if out.error is not None:
                        n += 1
                except Exception:
                    n += 1
        return n, has_fatal

    def _admit() -> None:
        # The engine invariant: in_flight + buffered never exceeds the
        # window for NEW pulls. Already-seen items in deferred_heap /
        # key_queues may still re-admit when ordered=True is waiting for
        # next_yield (preventing head-of-line reorder deadlock).
        while len(in_flight) < window:
            can_pull = len(in_flight) + len(buffered) < window
            need_readmit = (
                ordered
                and next_yield not in buffered
                and bool(deferred_heap or key_queues)
            )
            if not can_pull and not need_readmit:
                return
            if halt.stopped or run_stop.stopped:
                return
            pending_errs, pending_fatal = _failures_pending()
            if pending_fatal:
                return
            if max_errors is not None and failures + pending_errs >= max_errors:
                return  # aborting — no new work
            if not _submit_next(allow_pull=can_pull):
                return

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
        _admit()
        while in_flight or deferred_heap or key_queues:
            if not in_flight:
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
                if has_in_flight_blocked and keyed is not None:
                    keyed._wait_for_release(0.02)
                elif next_wake is not None:
                    sleep_for = max(0.0, next_wake - eff_clock.now())
                    if sleep_for > 0:
                        if eff_clock is _SYSTEM_CLOCK:
                            if run_stop._wait(sleep_for):
                                return
                        else:
                            eff_clock.sleep(sleep_for)
                _admit()
                if not in_flight and not deferred_heap and not key_queues:
                    break
                continue
            wait_to = (
                max(0.0, next_wake - eff_clock.now())
                if next_wake is not None and eff_clock is _SYSTEM_CLOCK
                else None
            )
            done, _pending = wait(
                in_flight, timeout=wait_to, return_when=FIRST_COMPLETED
            )
            if not done:
                _admit()
                continue
            for future in done:
                idx = in_flight.pop(future)
                if keyed is not None and idx in keyed_in_flight:
                    keyed._release(keyed_in_flight.pop(idx))
                orig_item = item_payloads.pop(idx, _MISSING)
                key = keys.get(idx)
                result: ItemResult[R]
                try:
                    outcome = future.result()
                    if outcome.deferred_until is not None:
                        dcount = defer_counts.get(idx, 0) + 1
                        defer_counts[idx] = dcount
                        if dcount > max_deferrals:
                            keys.pop(idx, None)
                            result = ItemResult(
                                idx,
                                error=Starved(dcount, outcome.deferred_reason),
                                attempts=0,
                                duration=outcome.duration,
                                key=key,
                            )
                        else:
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
                            continue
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
                    _admit()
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
                _admit()
            else:
                _admit()
    finally:
        if keyed is not None and keyed_in_flight:
            for kkey_rem in list(keyed_in_flight.values()):
                keyed._release(kkey_rem)
            keyed_in_flight.clear()
        pool.shutdown(wait=False, cancel_futures=True)
