"""Shared run bookkeeping for the sync and async engines.

The pieces of a run that are identical across runtimes and carry no
I/O: the stop state (``_RunStop`` — why a run ended, first writer
wins), input sizing (``len`` without materializing), progress totals,
and the timeout failure markers. Plain synchronous state; both engine
files use it directly.

(Previously ``_plan.py``, named for the batch-planning machinery the
v0.6 engine unification deleted.)
"""

from __future__ import annotations

import heapq
import math
import threading
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Literal

from .result import (
    _PENDING,
    Aborted,
    Cancelled,
    Deferred,
    RunStatus,
    Starved,
    _Failure,
)

StopOn = tuple[type[Exception], ...] | Callable[[Exception], bool]


class _RunStop:
    """The stop state of one run — first writer wins (thread-safe).

    Stop reasons speak the public ``RunStatus`` vocabulary directly
    (v0.8 — the internal ``_StopReason`` duplicate is gone).
    ``timed_out``/``aborted`` exclusivity is structural: a failure
    salvaged after the deadline may still call ``stop(ABORTED)`` — it
    no-ops, first writer wins.

    When *on_stop* is supplied, it is invoked once on the first stop so
    every early end (``stop_on``, ``max_errors``, ``timeout``, ``StopToken``,
    ``interrupt="stop"``) flips the same unified stop state.
    """

    __slots__ = ("_lock", "reason", "error", "message", "_on_stop")

    def __init__(self, on_stop: Callable[[], None] | None = None) -> None:
        self._lock = threading.Lock()
        self.reason: RunStatus | None = None
        self.error: Exception | None = None
        self.message: str | None = None
        self._on_stop = on_stop

    def stop(
        self,
        reason: RunStatus,
        *,
        error: Exception | None = None,
        message: str | None = None,
    ) -> None:
        assert reason is not RunStatus.COMPLETED  # completion isn't a *stop*
        fire = False
        with self._lock:
            if self.reason is None:
                self.reason = reason
                self.error = error
                self.message = message
                fire = True
        if fire and self._on_stop is not None:
            self._on_stop()

    @property
    def status(self) -> RunStatus:
        """How the run ended — COMPLETED unless a stop was recorded."""
        return self.reason if self.reason is not None else RunStatus.COMPLETED

    @property
    def stopped(self) -> bool:
        return self.reason is not None

    @property
    def timed_out(self) -> bool:
        return self.reason is RunStatus.TIMED_OUT

    @property
    def aborted(self) -> bool:
        return self.reason is RunStatus.ABORTED

    @property
    def cancelled(self) -> bool:
        return self.reason is RunStatus.CANCELLED


def _validate_max_errors(max_errors: int | None) -> None:
    """Shared max_errors validation for sync and async entry points."""
    if max_errors is not None and max_errors < 1:
        raise ValueError(f"max_errors must be >= 1, got {max_errors}")


def _validate_max_deferrals(max_deferrals: int) -> None:
    """Shared max_deferrals validation for sync and async entry points."""
    if (
        isinstance(max_deferrals, bool)
        or not isinstance(max_deferrals, int)
        or max_deferrals < 0
    ):
        raise ValueError(f"max_deferrals must be an int >= 0, got {max_deferrals!r}")


def _validate_stop_on(stop_on: StopOn | None) -> None:
    """Validate ``stop_on=`` (tuple of Exception subclasses or predicate)."""
    if stop_on is None:
        return
    if isinstance(stop_on, tuple):
        if not stop_on or not all(
            isinstance(t, type) and issubclass(t, Exception) for t in stop_on
        ):
            raise TypeError(
                "stop_on= tuple must be non-empty and contain only Exception subclasses"
            )
        return
    if isinstance(stop_on, type):
        raise TypeError(
            f"stop_on= expects a tuple of exception types like "
            f"({stop_on.__name__},) or a predicate callable, "
            f"got class {stop_on.__name__}"
        )
    if not callable(stop_on):
        raise TypeError(
            f"stop_on= must be a tuple of Exception subclasses or a callable, "
            f"got {type(stop_on).__name__}"
        )


def _matches_stop_on(stop_on: StopOn | None, exc: Exception) -> bool:
    """Return True when *exc* matches the caller's ``stop_on=`` rule."""
    if stop_on is None:
        return False
    if isinstance(stop_on, tuple):
        return isinstance(exc, stop_on)
    return bool(stop_on(exc))


def _validate_timeout(value: float | None, name: str) -> None:
    """Reject NaN/inf/negative deadlines for sync and async entry points.

    NaN is the silent killer: every deadline comparison is False, so
    ``timeout=float("nan")`` disables the safety net while the run
    reports COMPLETED. ``inf`` is a redundant spelling of None and
    negative is nonsense — same finite/nonnegative rule as the policy
    objects (v0.8).
    """
    if value is not None and (not math.isfinite(value) or value < 0):
        raise ValueError(f"{name} must be >= 0 and finite (or None), got {value}")


def _total_if_known(items: object) -> int | None:
    """Return len(items) when available without forcing materialization.

    Accepts any source shape (sync or async iterable) — async sources
    simply have no ``len`` and report None, like generators.
    """
    try:
        return len(items)  # type: ignore[arg-type]
    except TypeError:
        return None


def _progress_total(total: int | None, results: list[Any]) -> int:
    """Return the best total to report in progress callbacks."""
    return total if total is not None else len(results)


def _timeout_failure(timeout: float, idx: int) -> _Failure:
    """Create a consistent timeout failure wrapper."""
    return _Failure(TimeoutError(f"Task {idx} did not complete within {timeout}s"))


def _mark_timeout_indices(
    results: list[Any], indices: Iterable[int], timeout: float
) -> None:
    """Fill any still-pending result slots at *indices* with timeout failures."""
    for idx in indices:
        if results[idx] is _PENDING:
            results[idx] = _timeout_failure(timeout, idx)


def _stop_outcome_error(halt: _RunStop | None, msg: str) -> Exception:
    """Build the outcome exception matching the run's recorded stop reason."""
    if halt is not None and halt.aborted:
        return Aborted(halt.message or msg)
    if halt is not None and halt.timed_out:
        return TimeoutError(msg)
    return Cancelled(msg)


def _abort_limiter_backend(halt: _RunStop | None, exc: Exception) -> str:
    """Latch a fail-closed ABORTED stop for a ``LimiterBackend`` failure."""
    msg = f"aborted by limiter backend ({type(exc).__name__})"
    if halt is not None:
        halt.stop(RunStatus.ABORTED, error=exc, message=msg)
    return msg


@dataclass(slots=True, frozen=True)
class _Completion:
    """One event on a collected driver's completion queue.

    Replaces untyped 4-tuple sentinels with explicit kinds: ``"wake"``
    (stop wakeup), ``"inline"`` (checkpoint hit or ``KeyedBreaker`` skip),
    ``"payload"`` (worker outcome), and ``"future"`` (process/interpreter
    ``Future`` completion).
    """

    kind: Literal["wake", "inline", "payload", "future"]
    idx: int = -1
    handle: Any = None
    outcome: Any = None
    error: BaseException | None = None


class _AdmissionQueue:
    """Pure I/O-free deferral heap and per-key queue state shared by engines.

    Encapsulates non-FIFO per-key buffering (FIFO within each key, round-robin
    across keys), ``Defer`` heap scheduling, starvation counting, and next-wake
    computation without any threads, locks, or asyncio primitives.
    """

    __slots__ = (
        "deferred_heap",
        "key_queues",
        "breaker_waiters",
        "ready_breaker",
        "breaker_wait_count",
        "buffered_count",
        "defer_counts",
        "defer_attempts",
        "next_wake",
        "has_in_flight_blocked",
    )

    def __init__(self) -> None:
        self.deferred_heap: list[tuple[float, int, Any, int, str]] = []
        self.key_queues: OrderedDict[Any, deque[tuple[int, Any]]] = OrderedDict()
        self.breaker_waiters: dict[Any, deque[tuple[int, Any]]] = {}
        self.ready_breaker: deque[tuple[int, Any]] = deque()
        self.breaker_wait_count = 0
        self.buffered_count = 0
        self.defer_counts: dict[int, int] = {}
        self.defer_attempts: dict[int, int] = {}
        self.next_wake: float | None = None
        self.has_in_flight_blocked = False

    @property
    def has_waiting(self) -> bool:
        return bool(
            self.deferred_heap
            or self.key_queues
            or self.breaker_waiters
            or self.ready_breaker
        )

    @property
    def deferred_count(self) -> int:
        return (
            len(self.deferred_heap) + self.breaker_wait_count + len(self.ready_breaker)
        )

    def enqueue_breaker_wait(self, bkey: Any, idx: int, item: Any) -> None:
        """Park *(idx, item)* while an in-flight half-open probe runs for *bkey*."""
        self.breaker_waiters.setdefault(bkey, deque()).append((idx, item))
        self.breaker_wait_count += 1

    def release_breaker_waiters(self, bkey: Any) -> None:
        """Move all probe waiters for *bkey* to the ready queue."""
        waiters = self.breaker_waiters.pop(bkey, None)
        if waiters:
            self.breaker_wait_count -= len(waiters)
            self.ready_breaker.extend(waiters)

    def pop_ready_breaker(self) -> tuple[int, Any] | None:
        """Pop the next probe-woken ``(idx, item)`` if any."""
        return self.ready_breaker.popleft() if self.ready_breaker else None

    def pop_ready(self, now: float) -> tuple[int, Any] | None:
        """Pop the earliest ready deferred ``(idx, item)`` at or before *now*."""
        if self.deferred_heap and self.deferred_heap[0][0] <= now:
            _u, d_idx, d_item, _dc, _dr = heapq.heappop(self.deferred_heap)
            return d_idx, d_item
        return None

    def record_defer(
        self,
        idx: int,
        item: Any,
        until: float,
        reason: str,
        max_deferrals: int,
        attempts: int = 0,
    ) -> Starved | None:
        """Record one deferral; return ``Starved`` if *max_deferrals* is exceeded."""
        if attempts > 0:
            self.defer_attempts[idx] = self.defer_attempts.get(idx, 0) + attempts
        dcount = self.defer_counts.get(idx, 0) + 1
        self.defer_counts[idx] = dcount
        if dcount > max_deferrals:
            return Starved(dcount, reason)
        heapq.heappush(self.deferred_heap, (until, idx, item, dcount, reason))
        return None

    def take_attempts(self, idx: int) -> int:
        """Return and clear cumulative attempts accrued before prior deferrals."""
        return self.defer_attempts.pop(idx, 0)

    def clear_defer(self, idx: int) -> None:
        """Drop per-item deferral state once *idx* reaches a terminal outcome."""
        self.defer_counts.pop(idx, None)
        self.defer_attempts.pop(idx, None)

    def enqueue_key(self, kkey: Any, idx: int, item: Any) -> None:
        """Append *(idx, item)* to *kkey*'s FIFO queue."""
        self.key_queues.setdefault(kkey, deque()).append((idx, item))
        self.buffered_count += 1

    def dequeue_key(self, kkey: Any) -> tuple[int, Any]:
        """Pop the head item for *kkey* and rotate *kkey* to the back."""
        q = self.key_queues[kkey]
        entry = q.popleft()
        self.buffered_count -= 1
        if not q:
            del self.key_queues[kkey]
        else:
            self.key_queues.move_to_end(kkey)
        return entry

    def update_next_wake(self, now: float, earliest_delay: float) -> float | None:
        """Compute and store the earliest timestamp when waiting work becomes ready."""
        candidates: list[float] = []
        if self.deferred_heap:
            candidates.append(self.deferred_heap[0][0])
        if math.isfinite(earliest_delay):
            candidates.append(now + earliest_delay)
        self.next_wake = min(candidates) if candidates else None
        return self.next_wake


def _fill_collected_aftermath(
    results: list[Any],
    meta: list[tuple[int, float]],
    keys: list[str | int | bytes | None],
    *,
    halt: _RunStop,
    timeout: float | None,
    total: int | None,
    failures: int,
    max_errors: int | None,
    unresolved: list[int],
    deferred_heap: Iterable[tuple[float, int, Any, int, str]],
    key_queues: Iterable[Iterable[tuple[int, Any]]],
    defer_attempts: dict[int, int] | None = None,
    breaker_waiters: dict[Any, deque[tuple[int, Any]]] | None = None,
    ready_breaker: Iterable[tuple[int, Any]] | None = None,
    now: float = 0.0,
) -> None:
    """Populate unresolved, deferred, and unseen sized slots after a run ends.

    Shared pure bookkeeping for sync, sequential, and async collected maps:
    never touches the input source after a stop.
    """
    for d_until, d_idx, _d_item, _dcount, d_reason in deferred_heap:
        if results[d_idx] is _PENDING:
            results[d_idx] = _Failure(Deferred(d_until, d_reason))
            if defer_attempts and d_idx in defer_attempts:
                meta[d_idx] = (defer_attempts[d_idx], meta[d_idx][1])
    if breaker_waiters:
        for bkey, waiters in breaker_waiters.items():
            label = (
                bkey.decode("utf-8", errors="replace")
                if isinstance(bkey, bytes)
                else str(bkey)
            )
            reason = f"breaker:{label}"
            for w_idx, _w_item in waiters:
                if results[w_idx] is _PENDING:
                    results[w_idx] = _Failure(Deferred(now, reason))
                    if defer_attempts and w_idx in defer_attempts:
                        meta[w_idx] = (defer_attempts[w_idx], meta[w_idx][1])
    all_unresolved = list(unresolved)
    if ready_breaker:
        for r_idx, _r_item in ready_breaker:
            all_unresolved.append(r_idx)
    for q in key_queues:
        for q_idx, _q_item in q:
            all_unresolved.append(q_idx)

    if halt.timed_out:
        assert timeout is not None
        _mark_timeout_indices(results, all_unresolved, timeout)
        if total is not None:
            for idx in range(len(results), total):
                results.append(_timeout_failure(timeout, idx))
                meta.append((0, 0.0))
                keys.append(None)
    elif halt.aborted:
        reason = (
            halt.message
            if halt.message is not None
            else (
                f"aborted by stop_on ({type(halt.error).__name__})"
                if halt.error is not None
                else f"aborted after {failures} failures (max_errors={max_errors})"
            )
        )
        for idx in all_unresolved:
            if results[idx] is _PENDING:
                results[idx] = _Failure(Aborted(reason))
        if total is not None:
            pad = total - len(results)
            results.extend(_Failure(Aborted(reason)) for _ in range(pad))
            meta.extend((0, 0.0) for _ in range(pad))
            keys.extend(None for _ in range(pad))
    elif halt.cancelled:
        reason = "cancelled by StopToken"
        for idx in all_unresolved:
            if results[idx] is _PENDING:
                results[idx] = _Failure(Cancelled(reason))
        if total is not None:
            pad = total - len(results)
            results.extend(_Failure(Cancelled(reason)) for _ in range(pad))
            meta.extend((0, 0.0) for _ in range(pad))
            keys.extend(None for _ in range(pad))
