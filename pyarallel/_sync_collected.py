"""Collected sync run drivers: ``_SyncCollectedRun`` and ``_SequentialCollectedRun``."""

from __future__ import annotations

import math
import queue
import sys
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import Future
from pathlib import Path
from typing import Any

from ._run import (
    StopOn,
    _AdmissionQueue,
    _Completion,
    _fill_collected_aftermath,
    _progress_total,
    _RunStop,
    _stop_outcome_error,
    _timeout_failure,
    _total_if_known,
)
from ._sync_exec import (
    ExecutorType,
    _build_task_fn,
    _effective_workers,
    _is_thread_like_executor,
    _make_pool,
    _release_keyed_on_done,
    _submit_task,
)
from .breaker import KeyedBreaker, _format_breaker_reason
from .checkpoint import CheckpointBackend, _open_checkpoint
from .clock import _SYSTEM_CLOCK, Clock
from .context import _CURRENT_RUN, RunContext
from .limiter import KeyedLimiter, KeyType, Limiter, _as_limiter
from .policies import RateLimit, Retry
from .result import (
    _MISSING,
    _PENDING,
    ItemResult,
    ParallelResult,
    RunStatus,
    Skipped,
    _Failure,
    _Outcome,
    _stored_item_result,
    _validate_item_key,
)
from .stop import StopToken


class _SyncCollectedRun:
    """Slotted per-run driver for ``parallel_map`` / ``parallel_starmap``.

    Bounded admission through a window: input is consumed lazily, at most
    ``window`` items are unresolved at once, and the source is never touched
    after a stop. Each lifecycle phase is a focused method rather than a
    nested closure mutating ``nonlocal`` state.
    """

    __slots__ = (
        "executor",
        "is_thread",
        "timeout",
        "on_progress",
        "on_result",
        "item_key",
        "checkpoint_key",
        "max_errors",
        "drain",
        "sigint_stop",
        "breaker",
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
        "results",
        "meta",
        "keys",
        "in_flight",
        "breaker_probe",
        "probing_keys",
        "keyed_in_flight",
        "aq",
        "max_buffered",
        "max_deferred",
        "item_payloads",
        "source_exhausted",
        "completions",
        "unregister_stop",
        "future_by_idx",
        "publication",
        "published",
        "completed",
        "failures",
        "deadline",
        "sweep_mid_fill",
        "store",
        "pool",
        "owns_pool",
    )

    def __init__(
        self,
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
        checkpoint: str | Path | CheckpointBackend | None,
        checkpoint_key: Callable[[Any], str | int | bytes] | None,
        checkpoint_version: Any,
        max_errors: int | None,
        stop_on: StopOn | None,
        stop: StopToken | None,
        caller_stop: StopToken | None,
        drain: float | None,
        sigint_stop: bool,
        breaker: KeyedBreaker | None,
        clock: Clock | None,
        max_deferrals: int,
        worker_init: Callable[[], None] | None,
        max_tasks_per_worker: int | None,
    ) -> None:
        self.executor = executor
        self.is_thread = _is_thread_like_executor(executor)
        self.timeout = timeout
        self.on_progress = on_progress
        self.on_result = on_result
        self.item_key = item_key
        self.checkpoint_key = checkpoint_key
        self.max_errors = max_errors
        self.drain = drain
        self.sigint_stop = sigint_stop
        self.breaker = breaker
        self.max_deferrals = max_deferrals

        self.keyed = rate_limit if isinstance(rate_limit, KeyedLimiter) else None
        self.eff_clock = (
            clock
            if clock is not None
            else (self.keyed._clock if self.keyed is not None else _SYSTEM_CLOCK)
        )
        self.bucket = _as_limiter(rate_limit, clock=clock)
        self.run_stop = stop if stop is not None else StopToken()
        self.run_ctx = RunContext(
            limiter=self.bucket,
            token=self.run_stop,
            caller_stop=caller_stop,
            keyed_limiter=self.keyed,
        )
        self.halt = _RunStop(on_stop=self.run_ctx.stop)
        self.task_fn = _build_task_fn(
            fn,
            executor,
            retry,
            self.bucket,
            self.run_stop,
            breaker,
            clock,
            stop_on,
            self.halt,
            keyed_limiter=self.keyed,
        )
        self.window = (
            window_size
            if window_size is not None
            else 2 * _effective_workers(workers, executor)
        )
        self.total = _total_if_known(items)
        self.source = iter(items)
        self.results: list[Any] = []
        self.meta: list[tuple[int, float]] = []
        self.keys: list[str | int | bytes | None] = []
        self.in_flight: dict[Future[_Outcome], int] = {}
        self.breaker_probe: dict[int, tuple[str | int | bytes, bool]] = {}
        self.probing_keys: set[KeyType] = set()
        self.keyed_in_flight: dict[int, KeyType] = {}
        self.aq = _AdmissionQueue()
        self.max_buffered = max(self.window * 64, 4096)
        self.max_deferred = max(self.window * 16, 64)
        self.item_payloads: dict[int, Any] = {}
        self.source_exhausted = False
        # SimpleQueue avoids queue.Queue.mutex self-deadlock when a POSIX
        # signal handler calls StopToken.stop() while the main thread is inside
        # completions.get() / get_nowait() (#114).
        self.completions: queue.SimpleQueue[_Completion] = queue.SimpleQueue()
        self.unregister_stop: Callable[[], None] | None = None
        self.future_by_idx: dict[int, Future[_Outcome]] = {}
        self.publication = threading.Condition()
        self.published: set[Future[_Outcome]] = set()
        self.completed = 0
        self.failures = 0
        self.deadline = (
            (self.eff_clock.now() + timeout) if timeout is not None else None
        )
        self.sweep_mid_fill = (
            max_errors is not None
            or stop_on is not None
            or self.bucket is not None
            or breaker is not None
        )
        self.store = (
            _open_checkpoint(checkpoint, fn, checkpoint_key, checkpoint_version)
            if checkpoint is not None
            else None
        )
        try:
            self.pool, self.owns_pool = _make_pool(
                executor, workers, worker_init, max_tasks_per_worker
            )
        except BaseException:
            if self.store is not None:
                self.store.close()
            raise

    def run(self) -> ParallelResult[Any]:
        """Execute the full admission → wait → drain → aftermath lifecycle."""
        try:
            self.unregister_stop = self.run_stop._register(
                lambda: self.completions.put(_Completion("wake"))
            )
            while True:
                if self.run_stop.stopped:
                    self.halt.stop(RunStatus.CANCELLED)
                    break
                if self.deadline is not None and self.eff_clock.now() >= self.deadline:
                    self.halt.stop(RunStatus.TIMED_OUT)
                    break
                while not self.halt.stopped and len(self.in_flight) < self.window:
                    can_pull = self.aq.deferred_count < self.max_deferred
                    if not can_pull and not self.aq.has_waiting:
                        break
                    if not self._submit_next(allow_pull=can_pull):
                        break
                    if self.sweep_mid_fill:
                        self._drain_completions()
                if self.halt.stopped:
                    break
                if self.run_stop.stopped:
                    self.halt.stop(RunStatus.CANCELLED)
                    break
                if not self.in_flight:
                    if not self._wait_when_idle():
                        break
                    continue
                event = self._wait_for_completion()
                if event is not None:
                    self._consume_completion(event)
                    self._drain_completions()
                if self.halt.stopped:
                    break

            unstarted = self._handle_stop_drain() if self.halt.stopped else []
            _fill_collected_aftermath(
                self.results,
                self.meta,
                self.keys,
                halt=self.halt,
                timeout=self.timeout,
                total=self.total,
                failures=self.failures,
                max_errors=self.max_errors,
                unresolved=list(self.in_flight.values()) + unstarted,
                deferred_heap=self.aq.deferred_heap,
                key_queues=self.aq.key_queues.values(),
                defer_attempts=self.aq.defer_attempts,
                breaker_waiters=self.aq.breaker_waiters,
                ready_breaker=self.aq.ready_breaker,
                now=self.eff_clock.now(),
            )
        finally:
            self._cleanup()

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

    def _consume_completion(self, event: _Completion) -> None:
        if event.kind == "wake":
            return
        idx = event.idx
        if event.kind == "inline":
            self.completed += 1
            self._report_result(idx)
            self._report()
            return
        if event.kind == "payload":
            submitted = self.future_by_idx.pop(idx)
            self.in_flight.pop(submitted, None)
            self._absorb_payload(event.outcome, event.error, idx)
            return
        future: Future[_Outcome] = event.handle
        if future not in self.in_flight:
            return
        if future.cancelled() and self.halt.stopped:
            return
        self.future_by_idx.pop(idx, None)
        self.in_flight.pop(future, None)
        with self.publication:
            self.published.discard(future)
        try:
            outcome = future.result()
        except Exception as exc:
            self._absorb_payload(None, exc, idx)
        else:
            self._absorb_payload(outcome, None, idx)

    def _release_probe(self, bkey: KeyType, *, is_probe: bool) -> None:
        if is_probe:
            self.probing_keys.discard(bkey)
            self.aq.release_breaker_waiters(bkey)

    def _abort_probe(self, idx: int) -> None:
        if self.breaker is not None and idx in self.breaker_probe:
            bkey_p, is_p = self.breaker_probe.pop(idx)
            if is_p:
                self.breaker._on_probe_aborted(bkey_p)
                self._release_probe(bkey_p, is_probe=True)

    def _drain_completions(self) -> int:
        drained = 0
        while True:
            try:
                event = self.completions.get_nowait()
            except queue.Empty:
                return drained
            self._consume_completion(event)
            drained += 1

    def _abort_backend(self, exc: Exception, idx: int | None = None) -> None:
        msg = f"aborted by limiter backend ({type(exc).__name__})"
        self.halt.stop(RunStatus.ABORTED, error=exc, message=msg)
        if idx is not None and self.results[idx] is _PENDING:
            self.results[idx] = _Failure(_stop_outcome_error(self.halt, msg))

    def _try_admit_keyed(
        self, kkey: KeyType, idx: int | None = None
    ) -> tuple[bool, float] | None:
        assert self.keyed is not None
        if self.keyed._backend is None:
            return self.keyed._try_admit(kkey)
        try:
            return self.keyed._try_admit(kkey)
        except Exception as exc:
            self._abort_backend(exc, idx)
            return None

    def _handle_breaker_reject(
        self, idx: int, item: Any, bkey: KeyType, defer_until: float | None
    ) -> None:
        if defer_until is not None:
            if math.isinf(defer_until):
                if bkey in self.probing_keys:
                    self.aq.enqueue_breaker_wait(bkey, idx, item)
                    return
                assert self.breaker is not None
                defer_until = self.breaker._probe_poll_until()
            starved = self.aq.record_defer(
                idx,
                item,
                defer_until,
                _format_breaker_reason(bkey),
                self.max_deferrals,
            )
            if starved is None:
                return
            self.meta[idx] = (self.aq.take_attempts(idx), 0.0)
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
        else:
            self.results[idx] = _Failure(
                Skipped(_format_breaker_reason(bkey), key=bkey)
            )
        self.completions.put(_Completion("inline", idx=idx))
        self._drain_completions()

    def _launch_item(self, idx: int, item: Any, kkey: KeyType | None) -> bool:
        """Apply breaker/global-limiter admission and submit *item* to the pool."""
        keyed_held = self.keyed is not None and kkey is not None
        try:
            if self.breaker is not None:
                bkey = self.breaker._extract_key(item)
                allowed, is_probe, defer_until = self.breaker._admit_checked(bkey)
                if not allowed:
                    if keyed_held:
                        assert self.keyed is not None and kkey is not None
                        keyed_held = False
                        self.keyed._release(kkey)
                    self._handle_breaker_reject(idx, item, bkey, defer_until)
                    return False
                self.breaker_probe[idx] = (bkey, is_probe)
                if is_probe:
                    self.probing_keys.add(bkey)
            if self.bucket is not None:
                budget = (
                    max(0.0, self.deadline - self.eff_clock.now())
                    if self.deadline is not None
                    else None
                )
                try:
                    granted = self.bucket._wait_interruptible(
                        timeout=budget, stop_wait=self.run_stop._wait
                    )
                except Exception as exc:
                    if self.bucket._backend is None:
                        raise
                    self._abort_probe(idx)
                    if keyed_held:
                        assert self.keyed is not None and kkey is not None
                        keyed_held = False
                        self.keyed._release(kkey)
                    self._abort_backend(exc, idx)
                    return False
                if not granted:
                    self._abort_probe(idx)
                    if keyed_held:
                        assert self.keyed is not None and kkey is not None
                        keyed_held = False
                        self.keyed._release(kkey)
                    if self.run_stop.stopped:
                        self.results[idx] = _Failure(
                            _stop_outcome_error(
                                self.halt,
                                "cancelled while waiting for a rate-limit slot",
                            )
                        )
                        self.halt.stop(RunStatus.CANCELLED)
                    else:
                        assert self.timeout is not None
                        self.results[idx] = _timeout_failure(self.timeout, idx)
                        self.halt.stop(RunStatus.TIMED_OUT)
                    return False
            self.item_payloads[idx] = item
            if keyed_held:
                assert kkey is not None
                self.keyed_in_flight[idx] = kkey
                keyed_held = False
            if self.is_thread:
                task_fn = self.task_fn
                completions = self.completions
                halt = self.halt
                prior = self.aq.defer_attempts.get(idx, 0)

                def _run_and_enqueue(
                    value: Any,
                    item_idx: int = idx,
                    item_kkey: KeyType | None = kkey,
                    item_prior: int = prior,
                ) -> _Outcome:
                    try:
                        outcome = (
                            task_fn(
                                value,
                                keyed_key=item_kkey,
                                prior_attempts=item_prior,
                            )
                            if item_kkey is not None
                            else task_fn(value, prior_attempts=item_prior)
                        )
                    except BaseException as exc:
                        completions.put(_Completion("payload", idx=item_idx, error=exc))
                        raise
                    completions.put(
                        _Completion("payload", idx=item_idx, outcome=outcome)
                    )
                    if outcome.fatal and outcome.error is not None:
                        halt.stop(
                            RunStatus.ABORTED,
                            error=outcome.error,
                            message=(
                                f"aborted by stop_on ({type(outcome.error).__name__})"
                            ),
                        )
                    return outcome

                ctx_token = _CURRENT_RUN.set(self.run_ctx)
                try:
                    future = _submit_task(
                        self.pool, self.executor, _run_and_enqueue, item
                    )
                finally:
                    _CURRENT_RUN.reset(ctx_token)
            else:
                future = _submit_task(self.pool, self.executor, self.task_fn, item)
            self.in_flight[future] = idx
            self.future_by_idx[idx] = future

            if not self.is_thread:
                completions = self.completions
                publication = self.publication
                published = self.published

                def _enqueue_done(done: Future[_Outcome], item_idx: int = idx) -> None:
                    completions.put(_Completion("future", idx=item_idx, handle=done))
                    with publication:
                        published.add(done)
                        publication.notify_all()

                future.add_done_callback(_enqueue_done)
            elif not self.owns_pool:
                completions = self.completions

                def _enqueue_if_cancelled(
                    done: Future[_Outcome], item_idx: int = idx
                ) -> None:
                    if done.cancelled():
                        completions.put(
                            _Completion("future", idx=item_idx, handle=done)
                        )

                future.add_done_callback(_enqueue_if_cancelled)
            return True
        except BaseException:
            if (
                self.keyed is not None
                and kkey is not None
                and (keyed_held or self.keyed_in_flight.pop(idx, None) is not None)
            ):
                self.keyed._release(kkey)
            raise

    def _submit_next(self, *, allow_pull: bool = True) -> bool:
        self.aq.next_wake = None
        self.aq.has_in_flight_blocked = False
        if self.run_stop.stopped:
            self.halt.stop(RunStatus.CANCELLED)
            return False
        if self.deadline is not None and self.eff_clock.now() >= self.deadline:
            self.halt.stop(RunStatus.TIMED_OUT)
            return False

        # 1. Re-admit probe-woken and ready deferred items first.
        now = self.eff_clock.now()
        while (
            ready := self.aq.pop_ready_breaker() or self.aq.pop_ready(now)
        ) is not None:
            d_idx, d_item = ready
            if self.keyed is not None:
                kkey = self.keyed._extract_key(d_item)
                if kkey not in self.aq.key_queues:
                    res = self._try_admit_keyed(kkey, d_idx)
                    if res is None:
                        return False
                    admitted, _delay = res
                    if admitted:
                        if self._launch_item(d_idx, d_item, kkey):
                            return True
                        if self.halt.stopped:
                            return False
                        continue
                self.aq.enqueue_key(kkey, d_idx, d_item)
            else:
                if self._launch_item(d_idx, d_item, None):
                    return True
                if self.halt.stopped:
                    return False

        # 2. Check queued keys once per call in per-key FIFO order.
        earliest_delay = math.inf
        if self.keyed is not None and self.aq.key_queues:
            for kkey in list(self.aq.key_queues.keys()):
                while kkey in self.aq.key_queues:
                    res = self._try_admit_keyed(kkey)
                    if res is None:
                        return False
                    admitted, delay = res
                    if admitted:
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

        # 3. Pull from source while lookahead room remains.
        while (
            allow_pull
            and not self.source_exhausted
            and self.aq.deferred_count < self.max_deferred
            and (self.keyed is None or self.aq.buffered_count < self.max_buffered)
        ):
            if self.run_stop.stopped:
                self.halt.stop(RunStatus.CANCELLED)
                return False
            if self.deadline is not None and self.eff_clock.now() >= self.deadline:
                self.halt.stop(RunStatus.TIMED_OUT)
                return False
            try:
                item = next(self.source)
            except StopIteration:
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
                if not self.is_thread:
                    with self.publication:
                        while any(
                            future.done() and future not in self.published
                            for future in self.in_flight
                        ):
                            self.publication.wait()
                self.completions.put(_Completion("inline", idx=idx))
                self._drain_completions()
                if self.halt.stopped:
                    return False
                continue
            if self.run_stop.stopped:
                self.results[idx] = _Failure(
                    _stop_outcome_error(self.halt, "cancelled by StopToken")
                )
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
                    res = self._try_admit_keyed(kkey, idx)
                    if res is None:
                        return False
                    admitted, delay = res
                    if admitted:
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

    def _absorb_payload(
        self,
        outcome: _Outcome | None,
        infrastructure_error: BaseException | None,
        idx: int,
    ) -> None:
        if self.keyed is not None and idx in self.keyed_in_flight:
            self.keyed._release(self.keyed_in_flight.pop(idx))
        orig_item = self.item_payloads.pop(idx, _MISSING)
        error: Exception | None
        if infrastructure_error is not None:
            if not isinstance(infrastructure_error, Exception):
                raise infrastructure_error
            error = infrastructure_error
            self.meta[idx] = (1, 0.0)
        else:
            assert outcome is not None
            if outcome.deferred_until is not None:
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
                    prior = self.aq.take_attempts(idx)
                    self.meta[idx] = (prior, outcome.duration)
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
            error = outcome.error
            prior = self.aq.take_attempts(idx)
            self.meta[idx] = (prior + outcome.attempts, outcome.duration)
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
                    self._release_probe(bkey_p, is_probe=is_p)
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
                self._release_probe(bkey_p, is_probe=is_p)
            self.results[idx] = outcome.value
            if self.store is not None:
                self.store.put(idx, self.results[idx])
        self.completed += 1
        self._report_result(idx)
        self._report()

    def _wait_when_idle(self) -> bool:
        """Wait for a blocked key or deferred wake when ``in_flight`` is empty."""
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
            self.keyed._wait_for_release(rem_budget)
            return True
        if self.aq.next_wake is not None:
            if self.deadline is not None and self.aq.next_wake > self.deadline:
                self.halt.stop(RunStatus.TIMED_OUT)
                return False
            sleep_for = max(0.0, self.aq.next_wake - self.eff_clock.now())
            if sleep_for > 0:
                if self.eff_clock is _SYSTEM_CLOCK:
                    if self.run_stop._wait(sleep_for):
                        self.halt.stop(RunStatus.CANCELLED)
                        return False
                else:
                    self.eff_clock.sleep(sleep_for)
        return True

    def _wait_for_completion(self) -> _Completion | None:
        """Block until one completion, stop, deadline, or deferred wake arrives."""
        while True:
            if self.run_stop.stopped:
                self.halt.stop(RunStatus.CANCELLED)
                return None
            wait_timeout: float | None = None
            if self.deadline is not None and self.eff_clock is _SYSTEM_CLOCK:
                wait_timeout = max(0.0, self.deadline - self.eff_clock.now())
            if self.aq.next_wake is not None and self.eff_clock is _SYSTEM_CLOCK:
                wake_in = max(0.0, self.aq.next_wake - self.eff_clock.now())
                wait_timeout = (
                    wake_in if wait_timeout is None else min(wait_timeout, wake_in)
                )
            if self.sigint_stop:
                wait_timeout = 0.1 if wait_timeout is None else min(wait_timeout, 0.1)
            try:
                event = self.completions.get(timeout=wait_timeout)
            except queue.Empty:
                event = None
            if event is not None and event.kind != "wake":
                return event
            if self.run_stop.stopped:
                self.halt.stop(RunStatus.CANCELLED)
                return None
            if self.deadline is not None and self.eff_clock.now() >= self.deadline:
                self.halt.stop(RunStatus.TIMED_OUT)
                return None
            if (
                self.aq.next_wake is not None
                and self.eff_clock.now() >= self.aq.next_wake
            ):
                return None

    def _handle_stop_drain(self) -> list[int]:
        """Cancel queued futures and optionally drain already-running items."""
        unstarted: list[int] = []
        self._drain_completions()
        if self.drain is not None and self.in_flight:
            for future in list(self.in_flight):
                if future.cancel():
                    idx = self.in_flight.pop(future)
                    self.future_by_idx.pop(idx, None)
                    unstarted.append(idx)
                    if self.keyed is not None:
                        kkey = self.keyed_in_flight.pop(idx, None)
                        if kkey is not None:
                            self.keyed._release(kkey)
            drain_deadline = time.monotonic() + self.drain
            while self.in_flight:
                remaining = drain_deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    event = self.completions.get(timeout=min(remaining, 0.05))
                except queue.Empty:
                    continue
                self._consume_completion(event)
                self._drain_completions()
        else:
            for future in self.in_flight:
                future.cancel()
        return unstarted

    def _cleanup(self) -> None:
        if self.unregister_stop is not None:
            self.unregister_stop()
        if self.breaker is not None and self.breaker_probe:
            for bkey_p, is_p in list(self.breaker_probe.values()):
                if is_p:
                    self.breaker._on_probe_aborted(bkey_p)
            self.breaker_probe.clear()
        stopped = self.halt.stopped or sys.exc_info()[0] is not None
        wait_for_pool = (not stopped) or (
            self.drain is not None and not self.in_flight and sys.exc_info()[0] is None
        )
        try:
            if self.owns_pool:
                self.pool.shutdown(wait=wait_for_pool, cancel_futures=stopped)
            elif stopped:
                for fut in list(self.in_flight):
                    fut.cancel()
        finally:
            if self.keyed is not None:
                _release_keyed_on_done(self.keyed, self.in_flight, self.keyed_in_flight)
            if self.store is not None:
                self.store.close()


class _SequentialCollectedRun:
    """Slotted debug driver: runs every item inline in the calling thread.

    No pool, no futures — real stack traces and working breakpoints.
    ``timeout`` is checked between items only (an in-flight item cannot
    be interrupted). On timeout or abort, sized inputs fill by count and
    unsized inputs return a shorter result — same policy as
    ``_SyncCollectedRun``. ``worker_init`` runs once in the calling thread.
    """

    __slots__ = (
        "timeout",
        "on_progress",
        "on_result",
        "item_key",
        "checkpoint_key",
        "max_errors",
        "breaker",
        "max_deferrals",
        "worker_init",
        "keyed",
        "eff_clock",
        "bucket",
        "run_stop",
        "run_ctx",
        "halt",
        "task_fn",
        "total",
        "deadline",
        "results",
        "meta",
        "keys",
        "completed",
        "failures",
        "aq",
        "max_buffered",
        "max_deferred",
        "source",
        "source_exhausted",
        "store",
    )

    def __init__(
        self,
        fn: Callable[..., Any],
        items: Iterable[Any],
        *,
        rate_limit: Limiter | KeyedLimiter | RateLimit | float | None,
        timeout: float | None,
        on_progress: Callable[[int, int], None] | None,
        on_result: Callable[[ItemResult[Any]], None] | None,
        retry: Retry | None,
        item_key: Callable[[Any], str | int | bytes] | None,
        checkpoint: str | Path | CheckpointBackend | None,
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
    ) -> None:
        self.timeout = timeout
        self.on_progress = on_progress
        self.on_result = on_result
        self.item_key = item_key
        self.checkpoint_key = checkpoint_key
        self.max_errors = max_errors
        self.breaker = breaker
        self.max_deferrals = max_deferrals
        self.worker_init = worker_init

        self.keyed = rate_limit if isinstance(rate_limit, KeyedLimiter) else None
        self.eff_clock = clock or (
            self.keyed._clock if self.keyed is not None else _SYSTEM_CLOCK
        )
        self.bucket = _as_limiter(rate_limit, clock=clock)
        self.run_stop = stop if stop is not None else StopToken()
        self.run_ctx = RunContext(
            limiter=self.bucket,
            token=self.run_stop,
            caller_stop=caller_stop,
            keyed_limiter=self.keyed,
        )
        self.halt = _RunStop(on_stop=self.run_ctx.stop)
        self.task_fn = _build_task_fn(
            fn,
            "thread",
            retry,
            self.bucket,
            self.run_stop,
            breaker,
            clock,
            stop_on,
            self.halt,
            keyed_limiter=self.keyed,
        )
        self.total = _total_if_known(items)
        self.deadline = (
            (self.eff_clock.now() + timeout) if timeout is not None else None
        )
        self.results: list[Any] = []
        self.meta: list[tuple[int, float]] = []
        self.keys: list[str | int | bytes | None] = []
        self.completed = 0
        self.failures = 0
        self.aq = _AdmissionQueue()
        self.max_buffered = 4096
        self.max_deferred = 64
        self.source = iter(items)
        self.source_exhausted = False
        self.store = (
            _open_checkpoint(checkpoint, fn, checkpoint_key, checkpoint_version)
            if checkpoint is not None
            else None
        )

    def _run_item(self, idx: int, item: Any, kkey: KeyType | None) -> bool:
        """Execute one ready item inline. Returns False if the run halted."""
        seq_bkey: str | int | bytes | None = None
        seq_is_probe = False
        probe_active = False
        keyed_held = self.keyed is not None and kkey is not None
        try:
            if self.breaker is not None:
                seq_bkey = self.breaker._extract_key(item)
                allowed, seq_is_probe, defer_until = self.breaker._admit_checked(
                    seq_bkey
                )
                if not allowed:
                    if keyed_held:
                        assert self.keyed is not None and kkey is not None
                        keyed_held = False
                        self.keyed._release(kkey)
                    if defer_until is not None:
                        if math.isinf(defer_until):
                            defer_until = self.breaker._probe_poll_until()
                        starved = self.aq.record_defer(
                            idx,
                            item,
                            defer_until,
                            _format_breaker_reason(seq_bkey),
                            self.max_deferrals,
                        )
                        if starved is None:
                            return True
                        self.meta[idx] = (self.aq.take_attempts(idx), 0.0)
                        self.results[idx] = _Failure(starved)
                        self.failures += 1
                    else:
                        self.results[idx] = _Failure(
                            Skipped(_format_breaker_reason(seq_bkey), key=seq_bkey)
                        )
                    self.completed += 1
                    if self.on_result:
                        self.on_result(
                            _stored_item_result(
                                idx,
                                self.results[idx],
                                self.meta[idx][0],
                                0.0,
                                key=self.keys[idx],
                            )
                        )
                    if self.on_progress:
                        self.on_progress(
                            self.completed, _progress_total(self.total, self.results)
                        )
                    if self.max_errors is not None and self.failures >= self.max_errors:
                        self.halt.stop(RunStatus.ABORTED)
                        return False
                    return True
            probe_active = self.breaker is not None and seq_is_probe
            if self.bucket is not None:
                budget = (
                    max(0.0, self.deadline - self.eff_clock.now())
                    if self.deadline is not None
                    else None
                )
                try:
                    granted = self.bucket._wait_interruptible(
                        timeout=budget, stop_wait=self.run_stop._wait
                    )
                except Exception as exc:
                    if self.bucket._backend is None:
                        raise
                    self._abort_backend(exc, idx)
                    return False
                if not granted:
                    if self.run_stop.stopped:
                        self.results[idx] = _Failure(
                            _stop_outcome_error(
                                self.halt,
                                "cancelled while waiting for a rate-limit slot",
                            )
                        )
                        self.halt.stop(RunStatus.CANCELLED)
                    else:
                        assert self.timeout is not None
                        self.results[idx] = _timeout_failure(self.timeout, idx)
                        self.halt.stop(RunStatus.TIMED_OUT)
                    return False
            if self.run_stop.stopped:
                self.results[idx] = _Failure(
                    _stop_outcome_error(self.halt, "cancelled by StopToken")
                )
                self.halt.stop(RunStatus.CANCELLED)
                return False
            ctx_token = _CURRENT_RUN.set(self.run_ctx)
            prior = self.aq.defer_attempts.get(idx, 0)
            try:
                outcome = (
                    self.task_fn(item, keyed_key=kkey, prior_attempts=prior)
                    if kkey is not None
                    else self.task_fn(item, prior_attempts=prior)
                )
            finally:
                _CURRENT_RUN.reset(ctx_token)
            if outcome.deferred_until is not None:
                starved = self.aq.record_defer(
                    idx,
                    item,
                    outcome.deferred_until,
                    outcome.deferred_reason,
                    self.max_deferrals,
                    attempts=outcome.attempts,
                )
                if starved is not None:
                    self.meta[idx] = (self.aq.take_attempts(idx), outcome.duration)
                    self.results[idx] = _Failure(starved)
                    self.failures += 1
                else:
                    return True
            else:
                self.meta[idx] = (
                    self.aq.take_attempts(idx) + outcome.attempts,
                    outcome.duration,
                )
                if outcome.fatal and outcome.error is not None:
                    self.results[idx] = _Failure(outcome.error)
                    self.failures += 1
                    self.halt.stop(RunStatus.ABORTED, error=outcome.error)
                elif outcome.stopped and outcome.error is not None:
                    self.results[idx] = _Failure(outcome.error)
                    self.halt.stop(RunStatus.CANCELLED)
                    return False
                elif outcome.error is not None:
                    if self.breaker is not None and seq_bkey is not None:
                        self.breaker._on_exception(
                            seq_bkey,
                            outcome.error,
                            is_probe=seq_is_probe,
                            refused=outcome.refused,
                        )
                        probe_active = False
                    self.results[idx] = _Failure(outcome.error)
                    self.failures += 1
                else:
                    if self.breaker is not None and seq_bkey is not None:
                        self.breaker._on_success(seq_bkey, is_probe=seq_is_probe)
                        probe_active = False
                    self.results[idx] = outcome.value
                    if self.store is not None:
                        self.store.put(idx, self.results[idx])
        finally:
            if keyed_held:
                assert self.keyed is not None and kkey is not None
                self.keyed._release(kkey)
            if probe_active and self.breaker is not None and seq_bkey is not None:
                self.breaker._on_probe_aborted(seq_bkey)
        self.completed += 1
        if self.on_result:
            self.on_result(
                _stored_item_result(
                    idx,
                    self.results[idx],
                    self.meta[idx][0],
                    self.meta[idx][1],
                    key=self.keys[idx],
                )
            )
        if self.on_progress:
            self.on_progress(self.completed, _progress_total(self.total, self.results))
        if self.halt.stopped:
            return False
        if self.run_stop.stopped:
            self.halt.stop(RunStatus.CANCELLED)
            return False
        if self.max_errors is not None and self.failures >= self.max_errors:
            self.halt.stop(RunStatus.ABORTED)
            return False
        return True

    def _abort_backend(self, exc: Exception, idx: int | None = None) -> None:
        msg = f"aborted by limiter backend ({type(exc).__name__})"
        self.halt.stop(RunStatus.ABORTED, error=exc, message=msg)
        if idx is not None and self.results[idx] is _PENDING:
            self.results[idx] = _Failure(_stop_outcome_error(self.halt, msg))

    def _try_admit_keyed(
        self, kkey: KeyType, idx: int | None = None
    ) -> tuple[bool, float] | None:
        assert self.keyed is not None
        if self.keyed._backend is None:
            return self.keyed._try_admit(kkey)
        try:
            return self.keyed._try_admit(kkey)
        except Exception as exc:
            self._abort_backend(exc, idx)
            return None

    def _drain_ready_deferred(self) -> bool:
        now = self.eff_clock.now()
        ran = False
        while (ready := self.aq.pop_ready(now)) is not None:
            d_idx, d_item = ready
            if self.keyed is not None:
                dk = self.keyed._extract_key(d_item)
                if dk not in self.aq.key_queues:
                    res = self._try_admit_keyed(dk, d_idx)
                    if res is None:
                        break
                    adm, _del = res
                    if adm:
                        ran = True
                        if not self._run_item(d_idx, d_item, dk):
                            break
                        now = self.eff_clock.now()
                        continue
                self.aq.enqueue_key(dk, d_idx, d_item)
            else:
                ran = True
                if not self._run_item(d_idx, d_item, None):
                    break
                now = self.eff_clock.now()
        return ran

    def _drain_ready_keys(self) -> tuple[bool, float]:
        earliest_delay = math.inf
        if self.keyed is None or not self.aq.key_queues:
            return False, earliest_delay
        for kkey in list(self.aq.key_queues.keys()):
            res = self._try_admit_keyed(kkey)
            if res is None:
                return False, earliest_delay
            adm, delay = res
            if adm:
                q_idx, q_item = self.aq.dequeue_key(kkey)
                self._run_item(q_idx, q_item, kkey)
                return True, earliest_delay
            if delay < earliest_delay:
                earliest_delay = delay
        return False, earliest_delay

    def _pull_next(self, earliest_delay: float) -> tuple[bool, float]:
        if (
            self.source_exhausted
            or len(self.aq.deferred_heap) >= self.max_deferred
            or (self.keyed is not None and self.aq.buffered_count >= self.max_buffered)
        ):
            return False, earliest_delay
        try:
            item = next(self.source)
        except StopIteration:
            self.source_exhausted = True
            return False, earliest_delay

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
            self.completed += 1
            if self.on_result:
                self.on_result(
                    _stored_item_result(
                        idx, self.results[idx], 0, 0.0, key=self.keys[idx]
                    )
                )
            if self.on_progress:
                self.on_progress(
                    self.completed, _progress_total(self.total, self.results)
                )
            return True, earliest_delay
        if self.run_stop.stopped:
            self.results[idx] = _Failure(
                _stop_outcome_error(self.halt, "cancelled by StopToken")
            )
            self.halt.stop(RunStatus.CANCELLED)
            return True, earliest_delay
        if self.deadline is not None and self.eff_clock.now() >= self.deadline:
            assert self.timeout is not None
            self.results[idx] = _timeout_failure(self.timeout, idx)
            self.halt.stop(RunStatus.TIMED_OUT)
            return True, earliest_delay
        if self.keyed is not None:
            kkey = self.keyed._extract_key(item)
            if kkey not in self.aq.key_queues:
                res = self._try_admit_keyed(kkey, idx)
                if res is None:
                    return True, earliest_delay
                adm, delay = res
                if adm:
                    self._run_item(idx, item, kkey)
                    return True, earliest_delay
                if delay < earliest_delay:
                    earliest_delay = delay
            self.aq.enqueue_key(kkey, idx, item)
            return True, earliest_delay
        self._run_item(idx, item, None)
        return True, earliest_delay

    def _wait_next(self, earliest_delay: float) -> bool:
        """Wait until the next deferred/key wake. Returns False to end loop."""
        if not self.aq.has_waiting:
            return False
        wake_at = self.aq.update_next_wake(self.eff_clock.now(), earliest_delay)
        if wake_at is None:
            if self.keyed is not None:
                rem_budget = (
                    max(0.0, self.deadline - self.eff_clock.now())
                    if self.deadline is not None
                    else None
                )
                if rem_budget is not None and rem_budget <= 0:
                    self.halt.stop(RunStatus.TIMED_OUT)
                    return False
                self.keyed._wait_for_release(rem_budget)
                return True
            return False
        if self.deadline is not None and wake_at > self.deadline:
            self.halt.stop(RunStatus.TIMED_OUT)
            return False
        sleep_for = max(0.0, wake_at - self.eff_clock.now())
        if sleep_for > 0:
            if self.eff_clock is _SYSTEM_CLOCK:
                if self.run_stop._wait(sleep_for):
                    self.halt.stop(RunStatus.CANCELLED)
                    return False
            else:
                self.eff_clock.sleep(sleep_for)
        return True

    def run(self) -> ParallelResult[Any]:
        try:
            if self.worker_init is not None:
                self.worker_init()
            while True:
                if self.run_stop.stopped:
                    self.halt.stop(RunStatus.CANCELLED)
                    break
                if self.deadline is not None and self.eff_clock.now() >= self.deadline:
                    self.halt.stop(RunStatus.TIMED_OUT)
                    break
                if self._drain_ready_deferred():
                    if self.halt.stopped:
                        break
                    continue
                if self.halt.stopped:
                    break
                ran, earliest_delay = self._drain_ready_keys()
                if self.halt.stopped:
                    break
                if ran:
                    continue
                pulled, earliest_delay = self._pull_next(earliest_delay)
                if self.halt.stopped:
                    break
                if pulled:
                    continue
                if not self._wait_next(earliest_delay):
                    break

            _fill_collected_aftermath(
                self.results,
                self.meta,
                self.keys,
                halt=self.halt,
                timeout=self.timeout,
                total=self.total,
                failures=self.failures,
                max_errors=self.max_errors,
                unresolved=[],
                deferred_heap=self.aq.deferred_heap,
                key_queues=self.aq.key_queues.values(),
                defer_attempts=self.aq.defer_attempts,
                breaker_waiters=self.aq.breaker_waiters,
                ready_breaker=self.aq.ready_breaker,
                now=self.eff_clock.now(),
            )
        finally:
            if self.store is not None:
                self.store.close()

        return ParallelResult(
            self.results,
            status=self.halt.status,
            meta=self.meta,
            keys=self.keys,
            stop_error=self.halt.error,
        )
