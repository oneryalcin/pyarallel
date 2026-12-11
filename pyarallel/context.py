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

import asyncio
import contextlib
import contextvars
import math
import threading

from .limiter import Limiter
from .stop import StopToken

_CURRENT_RUN: contextvars.ContextVar[RunContext | None] = contextvars.ContextVar(
    "pyarallel_current_run",
    default=None,
)
# Per-task (owner_run_ctx, attempt, attempts_left) triple so concurrent
# workers/coroutines sharing one RunContext observe their own isolated retry
# state, and nested/standalone RunContext instances never read another run's
# attempt counters.
_CURRENT_ATTEMPT: contextvars.ContextVar[tuple[RunContext | None, int, int] | None] = (
    contextvars.ContextVar(
        "pyarallel_current_attempt",
        default=None,
    )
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

    @property
    def attempt(self) -> int:
        """1-based attempt number for the current item, cumulative across ``Defer``.

        Returns ``0`` outside a task invocation on this run.
        """
        state = _CURRENT_ATTEMPT.get()
        if state is None or state[0] is not self:
            return 0
        return state[1]

    @property
    def attempts_left(self) -> int:
        """Remaining retry attempts after the current call (``0`` on the final try).

        Returns ``0`` outside a task invocation on this run.
        """
        state = _CURRENT_ATTEMPT.get()
        if state is None or state[0] is not self:
            return 0
        return state[2]

    def stop(self, reason: str | None = None) -> None:
        """Cooperatively stop the enclosing run (idempotent, thread-safe)."""
        if reason is not None:
            with self._lock:
                if self._reason is None:
                    self._reason = reason
        self._token.stop()
        if self._caller_stop is not None and self._caller_stop is not self._token:
            self._caller_stop.stop()

    def _validate_timeout(self, timeout: float | None) -> None:
        if timeout is not None and (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout < 0
        ):
            raise ValueError(
                f"wait timeout must be a finite float >= 0 (or None), got {timeout!r}"
            )

    def _wait_stop(self, timeout: float) -> bool:
        if self.stopped:
            return True
        if self._caller_stop is None or self._caller_stop is self._token:
            return self._token._wait(timeout) or self.stopped
        ev = threading.Event()
        u1 = self._token._register(ev.set)
        u2 = self._caller_stop._register(ev.set)
        try:
            if self.stopped:
                return True
            ev.wait(timeout)
            return self.stopped
        finally:
            u1()
            u2()

    def wait(self, timeout: float | None = None) -> bool:
        """Take one token from the run's limiter, waking immediately on stop.

        Returns ``False`` if the run stops or *timeout* expires before a token
        is granted; returns ``True`` when granted (or when no ``Limiter`` is
        active, including under ``KeyedLimiter``/``Bulkhead``, and the run is
        not stopped). Prefer this over ``ctx.limiter.wait()`` inside
        multi-request tasks so long ``Retry-After`` pauses unblock at once on
        ``Ctrl-C``, ``stop_on=``, or ``StopToken.stop()``.
        """
        self._validate_timeout(timeout)
        if self.stopped:
            return False
        if self._limiter is None:
            return True
        return self._limiter._wait_interruptible(
            timeout=timeout, stop_wait=self._wait_stop
        )

    async def wait_async(self, timeout: float | None = None) -> bool:  # noqa: ASYNC109
        """Async twin of :meth:`wait`: acquire a token, waking on run stop.

        Returns ``False`` if the run stops or *timeout* expires; returns
        ``True`` when granted (or when no ``Limiter`` is active and not stopped).
        """
        self._validate_timeout(timeout)
        if self.stopped:
            return False
        if self._limiter is None:
            return True
        lim = self._limiter
        deadline = (lim._clock.now() + timeout) if timeout is not None else None
        loop = asyncio.get_running_loop()
        stop_ev = asyncio.Event()

        def _wake() -> None:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(stop_ev.set)

        unreg_token = self._token._register(_wake)
        unreg_caller = (
            self._caller_stop._register(_wake)
            if self._caller_stop is not None and self._caller_stop is not self._token
            else None
        )
        wait_task: asyncio.Task[bool] | None = None
        stop_task: asyncio.Task[bool] | None = None
        try:
            if self.stopped:
                return False
            wait_task = asyncio.create_task(lim._wait_async_deadline(deadline))
            stop_task = asyncio.create_task(stop_ev.wait())
            done, _ = await asyncio.wait(
                {wait_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if stop_task in done or self.stopped:
                return False
            return wait_task.result()
        finally:
            unreg_token()
            if unreg_caller is not None:
                unreg_caller()
            for t in (wait_task, stop_task):
                if t is not None:
                    if not t.done():
                        t.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await t
                    elif not t.cancelled():
                        # Retrieve any concurrent exception so asyncio never
                        # logs an unretrieved task exception on stop races.
                        t.exception()


def current_run() -> RunContext | None:
    """Return the active ``RunContext`` for the enclosing run, or ``None``.

    Available inside tasks running on thread, sequential, and async engines.
    Returns ``None`` outside a pyarallel run (and inside process/interpreter
    workers, which do not share in-process contextvars).
    """
    return _CURRENT_RUN.get()
