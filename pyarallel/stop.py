"""Cooperative stop: ``StopToken`` — land the plane, don't crash it.

A token is a latch: ``stop()`` flips it once, from any thread — a
SIGTERM handler, a notebook interrupt hook, a spend-limit watchdog —
and every run holding the token ceases admission, cancels what can be
cancelled, keeps completed checkpoint rows, and reports
``RunStatus.CANCELLED``.

Honest asymmetry, stated once: the async engine cancels in-flight
tasks (asyncio can); the sync engine cannot kill running threads —
in-flight items finish on their own time in the background, exactly as
with ``timeout=``.
"""

from __future__ import annotations

import contextlib
import queue
import threading
from collections.abc import Callable


class StopToken:
    """Cooperative cancellation latch for collected and streaming runs.

    Pass the same token to one or more ``parallel_map``, ``parallel_starmap``,
    ``parallel_iter``, or their async twins via ``stop=``; call ``.stop()`` to
    cancel them. Thread-safe and idempotent — safe to call from signal
    handlers and watchdog threads. Every early stop on a run holding
    this token (``stop_on``, ``max_errors``, ``timeout``,
    ``interrupt="stop"``, or ``current_run().stop()``) also flips the
    token so in-flight work sees one unified stop state. A stopped token
    stays stopped: every subsequent run given it cancels immediately
    (use a fresh token per campaign).

    Example::

        token = StopToken()
        signal.signal(signal.SIGTERM, lambda *_: token.stop())

        result = parallel_map(fn, items, stop=token, checkpoint="run.ckpt")
        if result.status is RunStatus.CANCELLED:
            ...  # completed rows are already in the checkpoint
    """

    __slots__ = ("_stopped", "_lock", "_callbacks", "_waiters")

    def __init__(self) -> None:
        self._stopped = False
        # Never acquired blocking inside stop(): if a POSIX signal fires while
        # the current thread (or another thread) holds _lock, stop() sets
        # _stopped=True and returns without deadlocking or corrupting lists;
        # the lock holder always calls _flush() right after releasing _lock.
        self._lock = threading.Lock()
        self._callbacks: list[Callable[[], None]] = []
        self._waiters: list[queue.SimpleQueue[None]] = []

    def _flush(self) -> None:
        """Drain pending waiters and callbacks without blocking on ``_lock``."""
        while self._stopped and (self._callbacks or self._waiters):
            if not self._lock.acquire(blocking=False):
                return
            try:
                callbacks, self._callbacks = self._callbacks, []
                waiters, self._waiters = self._waiters, []
            finally:
                self._lock.release()
            for waiter in waiters:
                waiter.put(None)
            for cb in callbacks:
                # Best-effort fanout: a stale registration (a run that ended
                # between the copy above and this call — e.g. its event loop
                # already closed) must neither escape stop() nor block
                # delivery to the other runs holding this token.
                with contextlib.suppress(Exception):
                    cb()

    def stop(self) -> None:
        """Flip the latch. Idempotent; callable from any thread or signal handler."""
        self._stopped = True
        self._flush()

    @property
    def stopped(self) -> bool:
        """True once ``stop()`` has been called."""
        return self._stopped

    def _wait(self, timeout: float) -> bool:
        """Wait up to *timeout* seconds for stop; returns True if stopped."""
        if self._stopped:
            return True
        if timeout <= 0:
            return self._stopped
        waiter: queue.SimpleQueue[None] = queue.SimpleQueue()
        with self._lock:
            if self._stopped:
                return True
            self._waiters.append(waiter)
        if self._stopped:
            self._flush()
            return True
        try:
            try:
                waiter.get(timeout=timeout)
                return True
            except queue.Empty:
                return self._stopped
        finally:
            with self._lock, contextlib.suppress(ValueError):
                self._waiters.remove(waiter)
            if self._stopped:
                self._flush()

    def _register(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Engine hook: run *callback* on stop (immediately if already
        stopped). Returns an unregister function — engines must call it
        when their run ends, or a long-lived token accumulates dead
        callbacks."""
        registered = False
        with self._lock:
            if not self._stopped:
                self._callbacks.append(callback)
                registered = True
        if registered:
            if self._stopped:
                self._flush()

            def _unregister() -> None:
                with self._lock, contextlib.suppress(ValueError):
                    self._callbacks.remove(callback)
                if self._stopped:
                    self._flush()

            return _unregister
        # Already stopped: fire now, nothing to unregister.
        with contextlib.suppress(Exception):
            callback()
        return lambda: None
