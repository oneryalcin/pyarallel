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

import math
import threading
from collections.abc import Callable, Iterable
from typing import Any

from .result import _PENDING, RunStatus, _Failure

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

    __slots__ = ("_lock", "reason", "error", "_on_stop")

    def __init__(self, on_stop: Callable[[], None] | None = None) -> None:
        self._lock = threading.Lock()
        self.reason: RunStatus | None = None
        self.error: Exception | None = None
        self._on_stop = on_stop

    def stop(self, reason: RunStatus, *, error: Exception | None = None) -> None:
        assert reason is not RunStatus.COMPLETED  # completion isn't a *stop*
        fire = False
        with self._lock:
            if self.reason is None:
                self.reason = reason
                self.error = error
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
