"""Sync task execution, worker-pool lifecycle, and argument validation helpers.

Internal module shared by ``core.py``, ``_sync_collected.py``, and
``_sync_stream.py`` so the public entrypoints and driver classes form a
strict acyclic dependency graph.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import multiprocessing
import os
import pickle
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import (
    Executor,
    Future,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
)
from typing import Any, Literal

from ._procexec import (
    _call_resolved,
    _load_process_target,
    _resolve_process_target,
)
from ._run import (
    StopOn,
    _abort_limiter_backend,
    _matches_stop_on,
    _RunStop,
    _stop_outcome_error,
    _validate_timeout,
)
from .breaker import KeyedBreaker
from .clock import _SYSTEM_CLOCK, Clock
from .context import _CURRENT_ATTEMPT, _CURRENT_RUN
from .limiter import KeyedLimiter, KeyType, Limiter
from .policies import RateLimit, Retry
from .result import Defer, _Outcome
from .stop import StopToken

ExecutorType = Literal["thread", "process", "interpreter"] | Executor
InterruptMode = Literal["raise", "stop"]


def _is_interpreter_executor(executor: ExecutorType) -> bool:
    """True for ``executor="interpreter"`` or an ``InterpreterPoolExecutor``."""
    if executor == "interpreter":
        return True
    if sys.version_info >= (3, 14) and isinstance(executor, Executor):
        from concurrent.futures import InterpreterPoolExecutor

        return isinstance(executor, InterpreterPoolExecutor)
    return False


def _is_thread_like_executor(executor: ExecutorType) -> bool:
    """True for in-process thread executors that share memory and contextvars.

    On Python 3.14+, ``InterpreterPoolExecutor`` subclasses
    ``ThreadPoolExecutor`` but isolates memory and contextvars, so it is
    explicitly excluded.
    """
    if executor == "thread":
        return True
    return isinstance(executor, ThreadPoolExecutor) and not _is_interpreter_executor(
        executor
    )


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
    prior_attempts: int = 0,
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
            if retry_limiter is not None:
                try:
                    granted = retry_limiter._wait_interruptible(stop_wait=stop_wait)
                except Exception as exc:
                    if retry_limiter._backend is None:
                        raise
                    _abort_limiter_backend(halt, exc)
                    return _Outcome(None, exc, made, now_fn() - start, fatal=True)
                if not granted:
                    return _Outcome(
                        None,
                        _stop_outcome_error(halt, "stopped while waiting to retry"),
                        made,
                        now_fn() - start,
                        stopped=True,
                    )
        made = attempt + 1
        sent_at = retry_limiter._clock.now() if retry_limiter is not None else None
        att_token = _CURRENT_ATTEMPT.set(
            (_CURRENT_RUN.get(), prior_attempts + made, attempts - made)
        )
        try:
            value = fn(item)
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
            server_wait = retry._raw_server_wait(exc)
            if retry_limiter is not None and (
                (server_wait is not None and server_wait > 0) or retry._is_throttle(exc)
            ):
                retry_limiter._on_throttle(sent_at)
            if server_wait is not None and server_wait > 0:
                try:
                    if keyed_limiter is not None and keyed_key is not None:
                        keyed_limiter.pause(keyed_key, server_wait)
                    elif limiter is not None:
                        limiter.pause(server_wait)
                except Exception as backend_exc:
                    has_backend = (
                        keyed_limiter is not None and keyed_limiter._backend is not None
                    ) or (limiter is not None and limiter._backend is not None)
                    if not has_backend:
                        raise
                    _abort_limiter_backend(halt, backend_exc)
                    last_exc = backend_exc
                    last_fatal = True
                    break
            if retry._exceeds_max_server_wait(server_wait):
                break  # max_server_wait bounds blocking, never early send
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


def _validate_common(
    workers: int | None,
    executor: ExecutorType,
    window_size: int | None,
    timeout: float | None = None,
) -> None:
    """Shared argument validation for the sync entry points."""
    _validate_timeout(timeout, "timeout")
    if window_size is not None and window_size < 1:
        raise ValueError(f"window_size must be >= 1, got {window_size}")
    if workers is not None and workers < 1:
        raise ValueError(f"workers must be >= 1, got {workers}")
    if not isinstance(executor, Executor) and executor not in (
        "thread",
        "process",
        "interpreter",
    ):
        raise ValueError(
            'executor must be "thread", "process", "interpreter", or a '
            f"concurrent.futures.Executor instance, got {executor!r}"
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
            # Set the Event directly without acquiring _lock: re-entrancy safe
            # if SIGINT lands mid-callback. _SyncCollectedRun uses sigint_stop=True
            # to keep a 0.1s wait slice so this direct _event.set() is observed.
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
    executor: ExecutorType,
    worker_init: Callable[[], None] | None,
    max_tasks_per_worker: int | None,
    workers: int | None = None,
) -> None:
    """Validation for the pool path (fail fast, fail loud).

    Called only when a pool will actually be built — ``sequential=True``
    skips it, so a production config with ``executor="interpreter"``
    stays one flag away from inline debugging on any supported Python.
    """
    if isinstance(executor, Executor):
        if workers is not None:
            raise ValueError(
                "workers= cannot be set when passing an Executor instance — "
                "configure max_workers on the executor itself"
            )
        if worker_init is not None:
            raise ValueError(
                "worker_init= cannot be set when passing an Executor instance — "
                "configure initializer on the executor itself"
            )
        if max_tasks_per_worker is not None:
            raise ValueError(
                "max_tasks_per_worker= cannot be set when passing an Executor instance"
            )
        return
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
) -> tuple[Executor, bool]:
    """Return ``(pool, owns_pool)`` with worker-lifecycle options applied.

    Caller-supplied ``Executor`` instances are borrowed (``owns_pool=False``)
    and never shut down by Pyarallel.
    """
    if isinstance(executor, Executor):
        return executor, False
    if executor == "thread":
        return ThreadPoolExecutor(max_workers=workers, initializer=worker_init), True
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
            return (
                InterpreterPoolExecutor(
                    max_workers=workers,
                    initializer=functools.partial(
                        _interpreter_worker_init,
                        list(sys.path),
                        init_module,
                        init_qualname,
                    ),
                ),
                True,
            )
        raise AssertionError("unreachable — gated in _validate_worker_options")
    # On Linux Python < 3.14, multiprocessing defaults to "fork", which can
    # deadlock at worker or interpreter exit once threads have run in the
    # process (especially on free-threaded 3.13t). Match CPython 3.14's default
    # ("forkserver") while respecting an explicit caller start method.
    mp_context = None
    if (
        sys.platform not in ("win32", "darwin")
        and "forkserver" in multiprocessing.get_all_start_methods()
        and multiprocessing.get_start_method(allow_none=True) in (None, "fork")
    ):
        mp_context = multiprocessing.get_context("forkserver")
    return (
        ProcessPoolExecutor(
            max_workers=workers,
            mp_context=mp_context,
            initializer=worker_init,
            max_tasks_per_child=max_tasks_per_worker,
        ),
        True,
    )


def _submit_task(
    pool: Executor,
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
    if _is_thread_like_executor(executor):
        return pool.submit(contextvars.copy_context().run, task_fn, item)
    return pool.submit(task_fn, item)


def _effective_workers(workers: int | None, executor: ExecutorType) -> int:
    """The worker count actually in force — the caller's, else the stdlib default.

    Used to size the streaming window: ``parallel_iter(..., workers=2)``
    must window at 4, not at the thread pool's default of up to 64.
    """
    if workers is not None:
        return workers
    if isinstance(executor, Executor):
        max_w = getattr(executor, "_max_workers", None)
        if isinstance(max_w, int) and not isinstance(max_w, bool) and max_w >= 1:
            return max_w
        return min(32, (os.cpu_count() or 1) + 4)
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
    executor: ExecutorType,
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
    if has_custom_clock and not sequential and not _is_thread_like_executor(executor):
        raise ValueError(
            f"clock= is only supported with executor='thread' or "
            f"sequential=True, got executor={executor!r}"
        )
    if (
        isinstance(rate_limit, KeyedLimiter)
        and not sequential
        and not _is_thread_like_executor(executor)
    ):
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
    elif (
        breaker is not None
        and breaker._on_open == "defer"
        and breaker._clock is not _SYSTEM_CLOCK
    ):
        raise ValueError(
            "KeyedBreaker(on_open='defer') uses a custom clock; pass the same "
            "clock= to parallel_map"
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
    is_thread = _is_thread_like_executor(executor)
    if not is_thread:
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
        if _is_interpreter_executor(executor):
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
        limiter=limiter if is_thread else None,
        stop=stop if is_thread else None,
        breaker=breaker if is_thread else None,
        clock=clock if is_thread else None,
        stop_on=stop_on,
        halt=halt if is_thread else None,
        keyed_limiter=keyed_limiter if is_thread else None,
    )


def _release_keyed_on_done(
    keyed: KeyedLimiter,
    in_flight: dict[Future[_Outcome], int],
    keyed_in_flight: dict[int, KeyType],
) -> None:
    """Release remaining keyed in-flight reservations when abandoned futures end."""
    for fut, idx in list(in_flight.items()):
        kkey = keyed_in_flight.pop(idx, None)
        if kkey is not None:
            _release_keyed_future(keyed, fut, kkey)
    # Release any orphaned reservation recorded before a failed submit.
    if keyed_in_flight:
        keyed._release_all(keyed_in_flight)


def _release_keyed_future(
    keyed: KeyedLimiter, fut: Future[_Outcome], kkey: KeyType
) -> None:
    def _on_done(_done: Future[_Outcome]) -> None:
        keyed._release(kkey)

    fut.add_done_callback(_on_done)
