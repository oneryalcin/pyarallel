"""Async run drivers: ``_AsyncCollectedRun`` and ``_AsyncStreamRun``."""

from __future__ import annotations

import asyncio
import contextlib
import math
from collections.abc import (
    AsyncIterable,
    Awaitable,
    Callable,
    Iterable,
)
from pathlib import Path
from typing import Any

from ._async_exec import (
    _SOURCE_EXHAUSTED,
    _aiter_source,
    _async_execute_outcome,
    _attach_async_stop,
    _cancel_tasks,
    _detach_async_stop,
    _pull_once,
    _sleep_until_or_stop,
    _VirtualTimeout,
)
from ._run import (
    StopOn,
    _AdmissionQueue,
    _Completion,
    _fill_collected_aftermath,
    _progress_total,
    _RunStop,
    _timeout_failure,
    _total_if_known,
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


class _AsyncCollectedRun:
    """Mutable state and lifecycle for one ``async_parallel_map`` run.

    Async twin of ``_sync_collected._SyncCollectedRun``. Holds the admission window,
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
        "probing_keys",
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
        checkpoint: str | Path | CheckpointBackend | None,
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
        self.probing_keys: set[KeyType] = set()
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
            limiter=self.limiter,
            token=self.run_stop,
            caller_stop=stop,
            keyed_limiter=self.keyed,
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
                breaker_waiters=self.aq.breaker_waiters,
                ready_breaker=self.aq.ready_breaker,
                now=self.eff_clock.now(),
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

    def _mark_bailout(self, idx: int) -> None:
        if self.halt.timed_out:
            assert self.timeout is not None
            self.results[idx] = _timeout_failure(self.timeout, idx)
        elif self.halt.aborted:
            reason = (
                self.halt.message
                if self.halt.message is not None
                else (
                    f"aborted by stop_on ({type(self.halt.error).__name__})"
                    if self.halt.error is not None
                    else (
                        f"aborted after {self.failures} failures "
                        f"(max_errors={self.max_errors})"
                    )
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
                    try:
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
                    except Exception as exc:
                        if self.limiter._backend is None:
                            raise
                        self._abort_backend(exc, idx)
                        self.completions.put_nowait(
                            _Completion("payload", idx=idx, handle=task)
                        )
                        return None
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
                        prior_attempts=self.aq.defer_attempts.get(idx, 0),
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

    def _drain_completions(self) -> int:
        drained = 0
        while True:
            try:
                event = self.completions.get_nowait()
            except asyncio.QueueEmpty:
                return drained
            self._consume_completion(event)
            drained += 1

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
        self.completions.put_nowait(_Completion("inline", idx=idx))
        self._drain_completions()

    def _launch_item(self, idx: int, item: Any, kkey: KeyType | None) -> bool:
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

    def _abort_backend(self, exc: Exception, idx: int | None = None) -> None:
        msg = f"aborted by limiter backend ({type(exc).__name__})"
        self.halt.stop(RunStatus.ABORTED, error=exc, message=msg)
        if idx is not None and self.results[idx] is _PENDING:
            self.results[idx] = _Failure(Aborted(msg))

    async def _try_admit_keyed_async(
        self, kkey: KeyType, idx: int | None = None
    ) -> tuple[bool, float] | None:
        assert self.keyed is not None
        if self.keyed._backend is None:
            return await self.keyed._try_admit_async(kkey)
        try:
            return await self.keyed._try_admit_async(kkey)
        except Exception as exc:
            self._abort_backend(exc, idx)
            return None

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

        # 1. Re-admit probe-woken and ready deferred items.
        now = self.eff_clock.now()
        while (
            ready := self.aq.pop_ready_breaker() or self.aq.pop_ready(now)
        ) is not None:
            d_idx, d_item = ready
            if self.keyed is not None:
                dk = self.keyed._extract_key(d_item)
                if dk not in self.aq.key_queues:
                    res = await self._try_admit_keyed_async(dk, d_idx)
                    if res is None:
                        return False
                    adm, _del = res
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
                    res = await self._try_admit_keyed_async(kkey)
                    if res is None:
                        return False
                    adm, delay = res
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
            and self.aq.deferred_count < self.max_deferred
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
                    try:
                        res = await self._try_admit_keyed_async(kkey, idx)
                    except asyncio.CancelledError:
                        self.aq.enqueue_key(kkey, idx, item)
                        raise
                    if res is None:
                        return False
                    adm, delay = res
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
                can_pull = self.aq.deferred_count < self.max_deferred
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


class _AsyncStreamRun[R]:
    """Slotted streaming async driver backing ``async_parallel_iter``."""

    __slots__ = (
        "fn",
        "task_timeout",
        "retry",
        "item_key",
        "ordered",
        "on_progress",
        "max_errors",
        "stop_on",
        "clock",
        "max_deferrals",
        "keyed",
        "eff_clock",
        "window",
        "semaphore",
        "limiter",
        "run_stop",
        "run_ctx",
        "halt",
        "stop_event",
        "unregister",
        "stop_task",
        "total",
        "source",
        "seen",
        "completed",
        "failures",
        "yielded_failures",
        "exhausted",
        "in_flight",
        "buffered",
        "keys",
        "keyed_in_flight",
        "aq",
        "max_buffered",
        "max_deferred",
        "item_payloads",
        "next_yield",
        "pull",
        "fatal_indices",
        "fatal_yielded",
    )

    def __init__(
        self,
        fn: Callable[..., Awaitable[R]],
        items: Iterable[Any] | AsyncIterable[Any],
        *,
        concurrency: int,
        rate_limit: Limiter | KeyedLimiter | RateLimit | float | None,
        task_timeout: float | None,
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
    ) -> None:
        self.fn = fn
        self.task_timeout = task_timeout
        self.retry = retry
        self.item_key = item_key
        self.ordered = ordered
        self.on_progress = on_progress
        self.max_errors = max_errors
        self.stop_on = stop_on
        self.clock = clock
        self.max_deferrals = max_deferrals

        self.keyed = rate_limit if isinstance(rate_limit, KeyedLimiter) else None
        self.eff_clock = clock or (
            self.keyed._clock if self.keyed is not None else _SYSTEM_CLOCK
        )
        self.window = window_size if window_size is not None else 2 * concurrency
        self.semaphore = asyncio.Semaphore(concurrency)
        self.limiter = _as_limiter(rate_limit, clock=clock)
        self.run_stop = stop if stop is not None else StopToken()
        self.run_ctx = RunContext(
            limiter=self.limiter,
            token=self.run_stop,
            caller_stop=stop,
            keyed_limiter=self.keyed,
        )
        self.halt = _RunStop(on_stop=self.run_ctx.stop)
        self.stop_event: asyncio.Event | None = None
        self.unregister: Callable[[], None] | None = None
        self.stop_task: asyncio.Task[Any] | None = None

        self.total = _total_if_known(items)
        self.source = _aiter_source(items)
        self.seen = 0
        self.completed = 0
        self.failures = 0
        self.yielded_failures = 0
        self.exhausted = False
        self.in_flight: dict[asyncio.Task[_Outcome], int] = {}
        self.buffered: dict[int, ItemResult[R]] = {}
        self.keys: dict[int, str | int | bytes | None] = {}
        self.keyed_in_flight: dict[int, KeyType] = {}
        self.aq = _AdmissionQueue()
        self.max_buffered = max(self.window * 64, 4096)
        self.max_deferred = max(self.window * 16, 64)
        self.item_payloads: dict[int, Any] = {}
        self.next_yield = 0
        self.pull: asyncio.Task[Any] | None = None
        self.fatal_indices: set[int] = set()
        self.fatal_yielded = False

    async def _run_item(
        self,
        item: Any,
        kkey: KeyType | None = None,
        prior_attempts: int = 0,
    ) -> _Outcome:
        ctx_token = _CURRENT_RUN.set(self.run_ctx)
        try:
            async with self.semaphore:
                if self.limiter:
                    await self.limiter.wait_async()
                return await _async_execute_outcome(
                    self.fn,
                    item,
                    self.retry,
                    task_timeout=self.task_timeout,
                    limiter=self.limiter,
                    clock=self.clock,
                    stop_on=self.stop_on,
                    halt=self.halt,
                    stop=self.run_stop,
                    stop_event=self.stop_event,
                    keyed_limiter=self.keyed,
                    keyed_key=kkey,
                    prior_attempts=prior_attempts,
                )
        finally:
            _CURRENT_RUN.reset(ctx_token)

    def _launch(self, idx: int, item: Any, kkey: KeyType | None) -> None:
        self.item_payloads[idx] = item
        if self.keyed is not None and kkey is not None:
            self.keyed_in_flight[idx] = kkey
        prior = self.aq.defer_attempts.get(idx, 0)
        self.in_flight[asyncio.create_task(self._run_item(item, kkey, prior))] = idx

    async def _admit_ready(self) -> None:
        self.aq.next_wake = None
        self.aq.has_in_flight_blocked = False
        if self.halt.stopped or self.run_stop.stopped:
            return
        if self.max_errors is not None and self.failures >= self.max_errors:
            return
        now = self.eff_clock.now()
        while len(self.in_flight) < self.window:
            can_slot = len(self.in_flight) + len(self.buffered) < self.window or (
                self.ordered and self.next_yield not in self.buffered
            )
            if not can_slot:
                break
            ready = self.aq.pop_ready(now)
            if ready is None:
                break
            d_idx, d_item = ready
            if self.keyed is not None:
                dk = self.keyed._extract_key(d_item)
                if dk not in self.aq.key_queues:
                    adm, _del = await self.keyed._try_admit_async(dk)
                    if adm:
                        self._launch(d_idx, d_item, dk)
                        continue
                self.aq.enqueue_key(dk, d_idx, d_item)
            else:
                self._launch(d_idx, d_item, None)

        earliest_delay = math.inf
        if self.keyed is not None and self.aq.key_queues:
            while len(self.in_flight) < self.window and self.aq.key_queues:
                can_slot = len(self.in_flight) + len(self.buffered) < self.window or (
                    self.ordered and self.next_yield not in self.buffered
                )
                if not can_slot:
                    break
                launched_any = False
                earliest_delay = math.inf
                for kkey in list(self.aq.key_queues.keys()):
                    adm, delay = await self.keyed._try_admit_async(kkey)
                    if adm:
                        q_idx, q_item = self.aq.dequeue_key(kkey)
                        self._launch(q_idx, q_item, kkey)
                        launched_any = True
                        break
                    if math.isinf(delay):
                        self.aq.has_in_flight_blocked = True
                    elif delay < earliest_delay:
                        earliest_delay = delay
                if not launched_any:
                    break
        self.aq.update_next_wake(self.eff_clock.now(), earliest_delay)

    def _maybe_start_pull(self) -> None:
        if (
            self.pull is None
            and not self.exhausted
            and not self.halt.stopped
            and not self.run_stop.stopped
            and (self.max_errors is None or self.failures < self.max_errors)
            and len(self.in_flight) + len(self.buffered) < self.window
            and len(self.aq.deferred_heap) < self.max_deferred
            and (self.keyed is None or self.aq.buffered_count < self.max_buffered)
        ):
            self.pull = asyncio.create_task(_pull_once(self.source))

    async def _absorb_pull(self, task: asyncio.Task[Any]) -> None:
        self.pull = None
        item = task.result()
        if item is _SOURCE_EXHAUSTED:
            self.exhausted = True
            return
        if self.halt.stopped or self.run_stop.stopped:
            return
        idx = self.seen
        self.seen += 1
        self.keys[idx] = (
            _validate_item_key(self.item_key(item))
            if self.item_key is not None
            else None
        )
        if self.keyed is not None:
            kkey = self.keyed._extract_key(item)
            if kkey not in self.aq.key_queues:
                adm, _delay = await self.keyed._try_admit_async(kkey)
                if adm:
                    self._launch(idx, item, kkey)
                    await self._admit_ready()
                    self._maybe_start_pull()
                    return
            self.aq.enqueue_key(kkey, idx, item)
            await self._admit_ready()
            self._maybe_start_pull()
            return
        self._launch(idx, item, None)
        self._maybe_start_pull()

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

    def _absorb_task(self, task: asyncio.Task[_Outcome]) -> ItemResult[R] | None:
        idx = self.in_flight.pop(task)
        if self.keyed is not None and idx in self.keyed_in_flight:
            self.keyed._release(self.keyed_in_flight.pop(idx))
        orig_item = self.item_payloads.pop(idx, _MISSING)
        key = self.keys.get(idx)
        result: ItemResult[R]
        try:
            outcome = task.result()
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

    async def _sleep_idle(self) -> bool:
        """Sleep while idle; returns False when stopped."""
        if self.aq.has_in_flight_blocked and self.keyed is not None:
            await self.keyed._wait_for_release_async(0.05, stop_event=self.stop_event)
            return True
        if self.aq.next_wake is not None:
            sleep_for = max(0.0, self.aq.next_wake - self.eff_clock.now())
            if await _sleep_until_or_stop(sleep_for, self.stop_task, self.eff_clock):
                return False
        return True

    def start(self) -> bool:
        """Attach stop bridge and start initial pull. Returns False if pre-stopped."""
        self.stop_event, self.unregister, self.stop_task = _attach_async_stop(
            self.run_stop
        )
        if self.run_stop.stopped:
            return False
        self._maybe_start_pull()
        return True

    def _pop_ordered_ready(self) -> list[ItemResult[R]]:
        ready: list[ItemResult[R]] = []
        while self.next_yield in self.buffered:
            ready.append(self.buffered.pop(self.next_yield))
            self.next_yield += 1
        return ready

    async def next_batch(self) -> tuple[list[ItemResult[R]], bool]:
        """Advance the stream until at least one item is ready or the stream ends.

        Returns ``(items_to_yield, finished)``. Keeping iteration out of a
        nested async generator ensures ``async_parallel_iter`` is the sole
        owner of async-generator lifecycle and ``loop.shutdown_asyncgens()``.
        """
        while self.in_flight or self.pull is not None or self.aq.has_waiting:
            if not self.in_flight and self.pull is None:
                if (
                    self.halt.stopped
                    or self.run_stop.stopped
                    or (
                        self.max_errors is not None and self.failures >= self.max_errors
                    )
                ):
                    return (
                        self._pop_ordered_ready() if self.ordered else [],
                        True,
                    )
                await self._admit_ready()
                self._maybe_start_pull()
                if not self.in_flight and self.pull is None:
                    if not self.aq.has_waiting:
                        return [], True
                    if not await self._sleep_idle():
                        return [], True
                continue
            if self.run_stop.stopped and not self.halt.aborted:
                return [], True
            waiting: set[asyncio.Task[Any]] = set(self.in_flight)
            if self.pull is not None:
                waiting.add(self.pull)
            if self.stop_task is not None and not self.stop_task.done():
                waiting.add(self.stop_task)
            wait_to = (
                max(0.0, self.aq.next_wake - self.eff_clock.now())
                if self.aq.next_wake is not None and self.eff_clock is _SYSTEM_CLOCK
                else None
            )
            done, _pending = await asyncio.wait(
                waiting, timeout=wait_to, return_when=asyncio.FIRST_COMPLETED
            )
            if self.stop_task is not None and self.stop_task in done:
                done.discard(self.stop_task)
                if self.run_stop.stopped and not self.halt.aborted and not done:
                    return [], True
            if not done:
                await self._admit_ready()
                self._maybe_start_pull()
                continue
            if self.pull is not None and self.pull in done:
                done.discard(self.pull)
                await self._absorb_pull(self.pull)
            batch: list[ItemResult[R]] = []
            for task in done:
                result = self._absorb_task(task)
                if result is None:
                    continue
                if self.ordered:
                    self.buffered[result.index] = result
                else:
                    batch.append(result)
            if self.ordered:
                batch = self._pop_ordered_ready()
            if batch:
                return batch, False
            await self._admit_ready()
            self._maybe_start_pull()
        return [], True

    async def after_batch(self) -> bool:
        """Re-admit work after a yielded batch; returns False if stream should stop."""
        if self.run_stop.stopped and not self.halt.aborted:
            return False
        if self.ordered and self.fatal_yielded:
            return False
        await self._admit_ready()
        self._maybe_start_pull()
        return True

    async def cleanup(self) -> None:
        """Cancel in-flight tasks/pull and release any held keyed reservations."""
        await _detach_async_stop(self.unregister, self.stop_task)
        if self.pull is not None:
            await _cancel_tasks((self.pull,))
        await _cancel_tasks(self.in_flight)
        if self.keyed is not None:
            self.keyed._release_all(self.keyed_in_flight)
