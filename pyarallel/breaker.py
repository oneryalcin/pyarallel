"""Per-key circuit breaker: stop a refusing target without aborting the run.

A ``KeyedBreaker`` tracks refusal signals per target key (e.g. hostname or
tenant). Once *threshold* refusals occur within *within* seconds, the key
trips open for *cooldown* seconds (or for the rest of the run when
``cooldown=None``). Subsequent items for that key are not submitted to workers
and are either reported as ``Skipped`` (``on_open="skip"``, the default) or
deferred until cooldown/probe resolution (``on_open="defer"``) — other keys
continue unaffected, and refusals are never retried even when ``Retry`` is
configured.
"""

from __future__ import annotations

import math
import threading
from collections import OrderedDict, deque
from collections.abc import Callable
from typing import Any, Literal

from .clock import _SYSTEM_CLOCK, Clock

KeyType = str | int | bytes
BreakerOpenAction = Literal["skip", "defer"]
BreakerState = Literal["closed", "open", "half_open"]


def _validate_breaker_key(value: object) -> KeyType:
    if not isinstance(value, bool) and isinstance(value, (str, int, bytes)):
        return value
    raise TypeError(
        f"KeyedBreaker key must return str, int, or bytes, got {type(value).__name__}"
    )


def _format_breaker_reason(k: KeyType) -> str:
    label = k.decode("utf-8", errors="replace") if isinstance(k, bytes) else str(k)
    return f"breaker:{label}"


class _KeyState:
    __slots__ = ("refusals", "open_until", "probing")

    def __init__(self) -> None:
        self.refusals: deque[float] = deque()
        self.open_until: float | None = None
        self.probing: bool = False


class KeyedBreaker:
    """Per-key circuit breaker for multi-target fan-out jobs.

    Tracks refusal exceptions per key (selected by *key*). Refusals are
    classified strictly by the caller's *trip_on* predicate — never inferred —
    and bypass ``Retry`` so refusing targets are not hammered.

    After *cooldown* seconds, the next item for a tripped key runs as a
    single half-open probe: success closes the breaker; another refusal
    re-opens it for another *cooldown*. Set ``on_open="defer"`` (requires a
    finite *cooldown*) to park open-key items until cooldown elapses instead
    of marking them ``Skipped``. Use :meth:`state` to inspect whether a key is
    ``"closed"``, ``"open"``, or ``"half_open"``.

    Example::

        from urllib.parse import urlsplit
        from pyarallel import KeyedBreaker, Retry, parallel_map

        breaker = KeyedBreaker(
            key=lambda url: urlsplit(url).hostname or "",
            trip_on=lambda exc: getattr(exc, "status", None) == 403,
            threshold=2,
            within=600.0,
            cooldown=3600.0,
        )
        result = parallel_map(
            fetch, urls, workers=50, breaker=breaker, retry=Retry.for_http(...)
        )
    """

    __slots__ = (
        "_key_fn",
        "_trip_on",
        "_threshold",
        "_within",
        "_cooldown",
        "_on_open",
        "_max_keys",
        "_clock",
        "_lock",
        "_states",
    )

    def __init__(
        self,
        *,
        key: Callable[[Any], KeyType],
        trip_on: Callable[[Exception], bool],
        threshold: int = 2,
        within: float = 600.0,
        cooldown: float | None = 3600.0,
        on_open: BreakerOpenAction = "skip",
        max_keys: int = 10_000,
        clock: Clock | None = None,
    ) -> None:
        if (
            isinstance(threshold, bool)
            or not isinstance(threshold, int)
            or threshold < 1
        ):
            raise ValueError(
                f"KeyedBreaker threshold must be an int >= 1, got {threshold!r}"
            )
        if (
            isinstance(within, bool)
            or not isinstance(within, (int, float))
            or not math.isfinite(within)
            or within <= 0
        ):
            raise ValueError(
                f"KeyedBreaker within must be > 0 and finite, got {within!r}"
            )
        if cooldown is not None and (
            isinstance(cooldown, bool)
            or not isinstance(cooldown, (int, float))
            or not math.isfinite(cooldown)
            or cooldown <= 0
        ):
            raise ValueError(
                f"KeyedBreaker cooldown must be > 0 and finite (or None), "
                f"got {cooldown!r}"
            )
        if on_open not in ("skip", "defer"):
            raise ValueError(
                f'KeyedBreaker on_open must be "skip" or "defer", got {on_open!r}'
            )
        if on_open == "defer" and cooldown is None:
            raise ValueError(
                "KeyedBreaker on_open='defer' requires a finite cooldown= "
                "(cannot defer indefinitely)"
            )
        if isinstance(max_keys, bool) or not isinstance(max_keys, int) or max_keys < 1:
            raise ValueError(
                f"KeyedBreaker max_keys must be an int >= 1, got {max_keys!r}"
            )
        if clock is not None and not isinstance(clock, Clock):
            raise TypeError(
                f"KeyedBreaker clock must satisfy the Clock protocol, "
                f"got {type(clock).__name__}"
            )
        self._key_fn = key
        self._trip_on = trip_on
        self._threshold = threshold
        self._within = float(within)
        self._cooldown = float(cooldown) if cooldown is not None else None
        self._on_open: BreakerOpenAction = on_open
        self._max_keys = max_keys
        self._clock: Clock = clock if clock is not None else _SYSTEM_CLOCK
        self._lock = threading.Lock()
        self._states: OrderedDict[KeyType, _KeyState] = OrderedDict()

    def _evict_if_full_locked(self, now: float) -> None:
        """Evict oldest closed/expired keys first so active open circuits survive."""
        while len(self._states) > self._max_keys:
            victim: KeyType | None = None
            for candidate, st in self._states.items():
                is_active_open = st.probing or (
                    st.open_until is not None and now < st.open_until
                )
                if not is_active_open:
                    victim = candidate
                    break
            if victim is not None:
                del self._states[victim]
            else:
                self._states.popitem(last=False)

    def _get_or_create_locked(self, k: KeyType, now: float) -> _KeyState:
        state = self._states.get(k)
        if state is not None:
            self._states.move_to_end(k)
            return state
        state = _KeyState()
        self._states[k] = state
        self._evict_if_full_locked(now)
        return state

    def _extract_key(self, item: Any) -> KeyType:
        return _validate_breaker_key(self._key_fn(item))

    def _matches_refusal(self, exc: Exception) -> bool:
        return bool(self._trip_on(exc))

    def _admit_checked(self, k: KeyType) -> tuple[bool, bool, float | None]:
        """Atomically return ``(allowed, is_probe, defer_until)`` for key *k*.

        Closed keys are allowed immediately. Tripped keys reject until
        *cooldown* elapses, then admit one half-open probe at a time. When
        ``on_open="defer"``, open keys return their ``open_until`` timestamp,
        and keys with a half-open probe already in flight return ``math.inf``
        so the driver can park waiters until the probe resolves.
        """
        with self._lock:
            state = self._states.get(k)
            if state is None:
                return True, False, None
            self._states.move_to_end(k)
            if state.open_until is None:
                return True, False, None
            now = self._clock.now()
            if now < state.open_until:
                if self._on_open == "defer":
                    return False, False, state.open_until
                return False, False, None
            if state.probing:
                if self._on_open == "defer":
                    return False, False, math.inf
                return False, False, None
            state.probing = True
            return True, True, None

    def _probe_poll_until(self) -> float:
        """Fallback wake timestamp when another run owns the active probe."""
        assert self._cooldown is not None
        now = self._clock.now()
        probe_wait = min(self._cooldown * 0.1, 0.25)
        return max(now + probe_wait, math.nextafter(now, math.inf))

    def _admit(self, k: KeyType) -> tuple[bool, bool]:
        """Return ``(allowed, is_probe)`` for key *k*."""
        allowed, is_probe, _defer_until = self._admit_checked(k)
        return allowed, is_probe

    def _on_success(self, k: KeyType, *, is_probe: bool) -> None:
        if not is_probe:
            return
        with self._lock:
            state = self._states.get(k)
            if state is not None:
                state.open_until = None
                state.probing = False
                state.refusals.clear()

    def _on_exception(
        self,
        k: KeyType,
        exc: Exception,
        *,
        is_probe: bool,
        refused: bool | None = None,
    ) -> bool:
        """Record *exc* for key *k*. Returns True if *trip_on* matched."""
        try:
            is_refused = self._matches_refusal(exc) if refused is None else refused
        except BaseException:
            if is_probe:
                self._on_probe_aborted(k)
            raise
        with self._lock:
            now = self._clock.now()
            if is_refused:
                state = self._get_or_create_locked(k, now)
                if is_probe:
                    state.probing = False
                    state.open_until = (
                        math.inf if self._cooldown is None else now + self._cooldown
                    )
                    state.refusals.clear()
                    return True
                cutoff = now - self._within
                while state.refusals and state.refusals[0] < cutoff:
                    state.refusals.popleft()
                state.refusals.append(now)
                if len(state.refusals) >= self._threshold:
                    state.open_until = (
                        math.inf if self._cooldown is None else now + self._cooldown
                    )
                    state.refusals.clear()
                return True
            if is_probe:
                existing = self._states.get(k)
                if existing is not None:
                    existing.probing = False
            return False

    def _on_probe_aborted(self, k: KeyType) -> None:
        """Release the half-open probe slot if cancelled before completion."""
        with self._lock:
            state = self._states.get(k)
            if state is not None:
                state.probing = False

    def state(self, key: KeyType) -> BreakerState:
        """Current circuit state for *key*: closed, open, or half_open."""
        k = _validate_breaker_key(key)
        with self._lock:
            st = self._states.get(k)
            if st is None or st.open_until is None:
                return "closed"
            if self._clock.now() < st.open_until:
                return "open"
            return "half_open"

    def is_open(self, key: KeyType) -> bool:
        """True if *key* is currently open (cooldown has not elapsed).

        Returns ``False`` once cooldown elapses and the key enters
        ``"half_open"``; use :meth:`state` to distinguish ``"open"`` from
        ``"half_open"``.
        """
        return self.state(key) == "open"

    def reset(self, key: KeyType | None = None) -> None:
        """Close the breaker for *key*, or for all keys when *key* is ``None``."""
        with self._lock:
            if key is None:
                self._states.clear()
            else:
                self._states.pop(key, None)
