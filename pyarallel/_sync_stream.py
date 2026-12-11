"""Streaming sync run drivers: ``_SyncStreamRun`` and ``_sequential_iter``."""

from __future__ import annotations

import functools
import math
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, wait
from typing import Any

from ._run import (
    StopOn,
    _AdmissionQueue,
    _RunStop,
    _total_if_known,
)
from ._sync_exec import (
    ExecutorType,
    _build_task_fn,
    _effective_workers,
    _make_pool,
    _release_keyed_on_done,
    _submit_task,
)
from .clock import _SYSTEM_CLOCK, Clock
from .context import _CURRENT_RUN, RunContext
from .limiter import KeyedLimiter, KeyType, Limiter, _as_limiter
from .policies import RateLimit, Retry
from .result import (
    _MISSING,
    ItemResult,
    RunStatus,
    Starved,
    _item_result,
    _Outcome,
    _validate_item_key,
)
from .stop import StopToken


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
    stop: StopToken | None = None,
    clock: Clock | None = None,
    max_deferrals: int = 12,
    worker_init: Callable[[], None] | None,
) -> Iterator[ItemResult[Any]]:
    """Streaming twin of the debug engine — inline, inherently ordered."""
    keyed = rate_limit if isinstance(rate_limit, KeyedLimiter) else None
    eff_clock = clock or (keyed._clock if keyed is not None else _SYSTEM_CLOCK)
    bucket = _as_limiter(rate_limit, clock=clock)
    run_stop = stop if stop is not None else StopToken()
    run_ctx = RunContext(
        limiter=bucket, token=run_stop, caller_stop=stop, keyed_limiter=keyed
    )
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
    if run_stop.stopped:
        return
    if worker_init is not None:
        worker_init()
    failures = 0
    for idx, item in enumerate(items):
        if halt.stopped or run_stop.stopped:
            return
        key = _validate_item_key(item_key(item)) if item_key is not None else None
        kkey = keyed._extract_key(item) if keyed is not None else None
        dcount = 0
        prior_attempts = 0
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
                    task_fn(item, keyed_key=kkey, prior_attempts=prior_attempts)
                    if kkey is not None
                    else task_fn(item, prior_attempts=prior_attempts)
                )
            finally:
                _CURRENT_RUN.reset(ctx_token)
                if keyed is not None and kkey is not None:
                    keyed._release(kkey)
            if outcome.deferred_until is not None:
                until_at = outcome.deferred_until
                prior_attempts += outcome.attempts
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
        result = _item_result(idx, outcome, key=key, extra_attempts=prior_attempts)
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


class _SyncStreamRun[R]:
    """Slotted streaming sync driver backing ``parallel_iter``."""

    __slots__ = (
        "executor",
        "item_key",
        "ordered",
        "on_progress",
        "max_errors",
        "stop",
        "max_deferrals",
        "keyed",
        "eff_clock",
        "bucket",
        "run_stop",
        "run_ctx",
        "halt",
        "task_fn",
        "window",
        "total",
        "source",
        "source_exhausted",
        "seen",
        "completed",
        "failures",
        "yielded_failures",
        "in_flight",
        "buffered",
        "keys",
        "keyed_in_flight",
        "aq",
        "max_buffered",
        "max_deferred",
        "item_payloads",
        "next_yield",
        "fatal_indices",
        "fatal_yielded",
        "pool",
        "owns_pool",
    )

    def __init__(
        self,
        fn: Callable[..., R],
        items: Iterable[Any],
        *,
        workers: int | None,
        executor: ExecutorType,
        rate_limit: Limiter | KeyedLimiter | RateLimit | float | None,
        window_size: int | None,
        retry: Retry | None,
        item_key: Callable[[Any], str | int | bytes] | None,
        ordered: bool,
        on_progress: Callable[[int, int], None] | None,
        max_errors: int | None,
        stop_on: StopOn | None,
        stop: StopToken | None,
        clock: Clock | None,
        max_deferrals: int,
        worker_init: Callable[[], None] | None,
        max_tasks_per_worker: int | None,
    ) -> None:
        self.executor = executor
        self.item_key = item_key
        self.ordered = ordered
        self.on_progress = on_progress
        self.max_errors = max_errors
        self.stop = stop
        self.max_deferrals = max_deferrals

        self.keyed = rate_limit if isinstance(rate_limit, KeyedLimiter) else None
        self.eff_clock = clock or (
            self.keyed._clock if self.keyed is not None else _SYSTEM_CLOCK
        )
        self.bucket = _as_limiter(rate_limit, clock=clock)
        self.run_stop = stop if stop is not None else StopToken()
        self.run_ctx = RunContext(
            limiter=self.bucket,
            token=self.run_stop,
            caller_stop=stop,
            keyed_limiter=self.keyed,
        )
        self.halt = _RunStop(on_stop=self.run_ctx.stop)
        self.task_fn = _build_task_fn(
            fn,
            executor,
            retry,
            self.bucket,
            self.run_stop,
            clock=clock,
            stop_on=stop_on,
            halt=self.halt,
            keyed_limiter=self.keyed,
        )
        self.window = (
            window_size
            if window_size is not None
            else 2 * _effective_workers(workers, executor)
        )
        self.total = _total_if_known(items)
        self.source = enumerate(items)
        self.source_exhausted = False
        self.seen = 0
        self.completed = 0
        self.failures = 0
        self.yielded_failures = 0
        self.in_flight: dict[Future[_Outcome], int] = {}
        self.buffered: dict[int, ItemResult[R]] = {}
        self.keys: dict[int, str | int | bytes | None] = {}
        self.keyed_in_flight: dict[int, KeyType] = {}
        self.aq = _AdmissionQueue()
        self.max_buffered = max(self.window * 64, 4096)
        self.max_deferred = max(self.window * 16, 64)
        self.item_payloads: dict[int, Any] = {}
        self.next_yield = 0
        self.fatal_indices: set[int] = set()
        self.fatal_yielded = False
        self.pool, self.owns_pool = _make_pool(
            executor, workers, worker_init, max_tasks_per_worker
        )

    def _launch(self, idx: int, item: Any, kkey: KeyType | None) -> bool:
        if self.bucket and not self.bucket._wait_interruptible(
            stop_wait=self.run_stop._wait
        ):
            if self.keyed is not None and kkey is not None:
                self.keyed._release(kkey)
            return False
        if self.halt.stopped or self.run_stop.stopped:
            if self.keyed is not None and kkey is not None:
                self.keyed._release(kkey)
            return False
        self.item_payloads[idx] = item
        if self.keyed is not None and kkey is not None:
            self.keyed_in_flight[idx] = kkey
        ctx_token = _CURRENT_RUN.set(self.run_ctx)
        prior = self.aq.defer_attempts.get(idx, 0)
        try:
            call_fn: Callable[..., _Outcome]
            if kkey is not None and prior:
                call_fn = functools.partial(
                    self.task_fn, keyed_key=kkey, prior_attempts=prior
                )
            elif kkey is not None:
                call_fn = functools.partial(self.task_fn, keyed_key=kkey)
            elif prior:
                call_fn = functools.partial(self.task_fn, prior_attempts=prior)
            else:
                call_fn = self.task_fn
            self.in_flight[_submit_task(self.pool, self.executor, call_fn, item)] = idx
        except BaseException:
            self.item_payloads.pop(idx, None)
            if self.keyed is not None and kkey is not None:
                self.keyed_in_flight.pop(idx, None)
                self.keyed._release(kkey)
            raise
        finally:
            _CURRENT_RUN.reset(ctx_token)
        return True

    def _submit_next(self, *, allow_pull: bool = True) -> bool:
        self.aq.next_wake = None
        self.aq.has_in_flight_blocked = False
        if self.halt.stopped or self.run_stop.stopped:
            return False
        now = self.eff_clock.now()
        while (ready := self.aq.pop_ready(now)) is not None:
            d_idx, d_item = ready
            if self.keyed is not None:
                dk = self.keyed._extract_key(d_item)
                if dk not in self.aq.key_queues:
                    adm, _del = self.keyed._try_admit(dk)
                    if adm:
                        return self._launch(d_idx, d_item, dk)
                self.aq.enqueue_key(dk, d_idx, d_item)
            else:
                return self._launch(d_idx, d_item, None)

        earliest_delay = math.inf
        if self.keyed is not None and self.aq.key_queues:
            for kkey in list(self.aq.key_queues.keys()):
                adm, delay = self.keyed._try_admit(kkey)
                if adm:
                    q_idx, q_item = self.aq.dequeue_key(kkey)
                    return self._launch(q_idx, q_item, kkey)
                if math.isinf(delay):
                    self.aq.has_in_flight_blocked = True
                elif delay < earliest_delay:
                    earliest_delay = delay

        while (
            allow_pull
            and not self.source_exhausted
            and (self.keyed is None or self.aq.buffered_count < self.max_buffered)
        ):
            try:
                idx, item = next(self.source)
            except StopIteration:
                self.source_exhausted = True
                break

            self.seen += 1
            self.keys[idx] = (
                _validate_item_key(self.item_key(item))
                if self.item_key is not None
                else None
            )
            if self.keyed is not None:
                kkey = self.keyed._extract_key(item)
                if kkey not in self.aq.key_queues:
                    adm, delay = self.keyed._try_admit(kkey)
                    if adm:
                        return self._launch(idx, item, kkey)
                    if math.isinf(delay):
                        self.aq.has_in_flight_blocked = True
                    elif delay < earliest_delay:
                        earliest_delay = delay
                self.aq.enqueue_key(kkey, idx, item)
                continue
            return self._launch(idx, item, None)

        self.aq.update_next_wake(self.eff_clock.now(), earliest_delay)
        return False

    def _failures_pending(self) -> tuple[int, bool]:
        n = 0
        has_fatal = False
        for f in list(self.in_flight):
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

    def _admit(self) -> None:
        while len(self.in_flight) < self.window:
            can_pull = (len(self.in_flight) + len(self.buffered) < self.window) and (
                len(self.aq.deferred_heap) < self.max_deferred
            )
            need_readmit = self.aq.has_waiting and (
                bool(self.aq.deferred_heap)
                or (self.ordered and self.next_yield not in self.buffered)
            )
            if (
                (not can_pull and not need_readmit)
                or self.halt.stopped
                or self.run_stop.stopped
            ):
                return
            pending_errs, pending_fatal = self._failures_pending()
            if pending_fatal:
                return
            if (
                self.max_errors is not None
                and self.failures + pending_errs >= self.max_errors
            ):
                return
            if not self._submit_next(allow_pull=can_pull):
                return

    def _yield_ends_stream(self, item_result: ItemResult[R]) -> bool:
        if item_result.index in self.fatal_indices:
            self.fatal_yielded = True
            return True
        if item_result.ok or self.max_errors is None:
            return False
        self.yielded_failures += 1
        if self.yielded_failures >= self.max_errors:
            self.run_ctx.stop()
            return True
        return False

    def _absorb_future(self, future: Future[_Outcome]) -> ItemResult[R] | None:
        idx = self.in_flight.pop(future)
        if self.keyed is not None and idx in self.keyed_in_flight:
            self.keyed._release(self.keyed_in_flight.pop(idx))
        orig_item = self.item_payloads.pop(idx, _MISSING)
        key = self.keys.get(idx)
        result: ItemResult[R]
        try:
            outcome = future.result()
            if outcome.deferred_until is not None:
                starved = self.aq.record_defer(
                    idx,
                    orig_item,
                    outcome.deferred_until,
                    outcome.deferred_reason,
                    self.max_deferrals,
                    attempts=outcome.attempts,
                )
                if starved is None:
                    return None
                result = ItemResult(
                    idx,
                    error=starved,
                    attempts=self.aq.take_attempts(idx),
                    duration=outcome.duration,
                    key=key,
                )
            elif outcome.stopped and not outcome.fatal:
                self.keys.pop(idx, None)
                self.aq.clear_defer(idx)
                return None
            else:
                if outcome.fatal and outcome.error is not None:
                    self.fatal_indices.add(idx)
                    self.halt.stop(RunStatus.ABORTED, error=outcome.error)
                result = _item_result(
                    idx, outcome, key=key, extra_attempts=self.aq.take_attempts(idx)
                )
        except Exception as exc:
            result = ItemResult(idx, error=exc, key=key)
        self.keys.pop(idx, None)
        self.aq.clear_defer(idx)
        if not result.ok:
            self.failures += 1
        self.completed += 1
        if self.on_progress:
            self.on_progress(
                self.completed, self.total if self.total is not None else self.seen
            )
        return result

    def _sleep_idle(self) -> bool:
        """Sleep while nothing is in-flight. Returns False if stopped."""
        if self.aq.has_in_flight_blocked and self.keyed is not None:
            self.keyed._wait_for_release(0.02)
            return True
        if self.aq.next_wake is not None:
            sleep_for = max(0.0, self.aq.next_wake - self.eff_clock.now())
            if sleep_for > 0:
                if self.eff_clock is _SYSTEM_CLOCK:
                    if self.run_stop._wait(sleep_for):
                        return False
                else:
                    self.eff_clock.sleep(sleep_for)
        return True

    def run(self) -> Iterator[ItemResult[R]]:
        try:
            self._admit()
            while self.in_flight or self.aq.has_waiting:
                if not self.in_flight:
                    if (
                        self.halt.stopped
                        or self.run_stop.stopped
                        or (
                            self.max_errors is not None
                            and self.failures >= self.max_errors
                        )
                    ):
                        if self.ordered:
                            while self.next_yield in self.buffered:
                                ordered_result = self.buffered.pop(self.next_yield)
                                self.next_yield += 1
                                yield ordered_result
                                if self._yield_ends_stream(ordered_result):
                                    return
                        break
                    if not self._sleep_idle():
                        return
                    self._admit()
                    if not self.in_flight and not self.aq.has_waiting:
                        break
                    continue
                if self.run_stop.stopped and not self.halt.aborted:
                    return
                wait_to = (
                    max(0.0, self.aq.next_wake - self.eff_clock.now())
                    if self.aq.next_wake is not None and self.eff_clock is _SYSTEM_CLOCK
                    else None
                )
                if self.stop is not None:
                    wait_to = 0.1 if wait_to is None else min(wait_to, 0.1)
                done, _pending = wait(
                    self.in_flight, timeout=wait_to, return_when=FIRST_COMPLETED
                )
                if not done:
                    if self.run_stop.stopped and not self.halt.aborted:
                        return
                    self._admit()
                    continue
                for future in done:
                    result = self._absorb_future(future)
                    if result is None:
                        continue
                    if self.ordered:
                        self.buffered[result.index] = result
                    else:
                        yield result
                        if self._yield_ends_stream(result):
                            return
                        if self.run_stop.stopped and not self.halt.aborted:
                            return
                        self._admit()
                if self.ordered:
                    while self.next_yield in self.buffered:
                        ordered_result = self.buffered.pop(self.next_yield)
                        self.next_yield += 1
                        yield ordered_result
                        if self._yield_ends_stream(ordered_result):
                            return
                    if self.run_stop.stopped and not self.halt.aborted:
                        return
                    if self.fatal_yielded:
                        return
                    self._admit()
                else:
                    self._admit()
        finally:
            if self.owns_pool:
                self.pool.shutdown(wait=False, cancel_futures=True)
            else:
                for fut in list(self.in_flight):
                    fut.cancel()
            if self.keyed is not None:
                _release_keyed_on_done(self.keyed, self.in_flight, self.keyed_in_flight)
