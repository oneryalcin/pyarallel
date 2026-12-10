"""Run context exposed to tasks via ``contextvars`` (#64, #65).

Inside any running task (thread, sequential, or async), ``current_run()``
returns the enclosing run's ``RunContext``:

- ``current_run().limiter`` — the run's active ``Limiter`` (or ``None``),
  so multi-request items can take a token per request and share
  ``Retry-After`` pauses across the pool.
- ``current_run().stopped`` — ``True`` once the run has entered any early
  stop (``stop_on``, ``max_errors``, ``timeout``, ``StopToken``,
  ``interrupt="stop"``, or ``current_run().stop()``).
- ``current_run().stop(reason=None)`` — cooperatively stops the run.
"""

from __future__ import annotations

import contextvars
import threading

from .limiter import Limiter
from .stop import StopToken

_CURRENT_RUN: contextvars.ContextVar[RunContext | None] = contextvars.ContextVar(
    "pyarallel_current_run",
    default=None,
)


class RunContext:
    """Live handle to the enclosing pyarallel run, returned by ``current_run()``.

    Exposes the run's shared ``Limiter`` (if any) and unified stop state.
    Calling ``stop()`` signals the run to stop cooperatively and flips any
    caller-provided ``StopToken`` as well.
    """

    __slots__ = ("_limiter", "_token", "_caller_stop", "_lock", "_reason")

    def __init__(
        self,
        *,
        limiter: Limiter | None,
        token: StopToken,
        caller_stop: StopToken | None = None,
    ) -> None:
        self._limiter = limiter
        self._token = token
        self._caller_stop = caller_stop
        self._lock = threading.Lock()
        self._reason: str | None = None

    @property
    def limiter(self) -> Limiter | None:
        """The run's active ``Limiter``, or ``None`` if unthrottled."""
        return self._limiter

    @property
    def stopped(self) -> bool:
        """True once the enclosing run has started stopping for any reason."""
        return self._token.stopped or (
            self._caller_stop is not None and self._caller_stop.stopped
        )

    @property
    def stop_reason(self) -> str | None:
        """Optional reason string passed to ``stop(reason)``, if any."""
        with self._lock:
            return self._reason

    def stop(self, reason: str | None = None) -> None:
        """Cooperatively stop the enclosing run (idempotent, thread-safe)."""
        if reason is not None:
            with self._lock:
                if self._reason is None:
                    self._reason = reason
        self._token.stop()
        if self._caller_stop is not None and self._caller_stop is not self._token:
            self._caller_stop.stop()


def current_run() -> RunContext | None:
    """Return the active ``RunContext`` for the enclosing run, or ``None``.

    Available inside tasks running on thread, sequential, and async engines.
    Returns ``None`` outside a pyarallel run (and inside process/interpreter
    workers, which do not share in-process contextvars).
    """
    return _CURRENT_RUN.get()
