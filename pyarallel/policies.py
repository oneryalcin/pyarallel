"""Policy specifications: what to allow (``RateLimit``) and how to recover
(``Retry``).

These are small, frozen, composable value objects. Execution machinery lives
elsewhere — a ``RateLimit`` is a spec; the runtime state that enforces it is
``pyarallel.limiter.Limiter``.
"""

from __future__ import annotations

import email.utils
import math
import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from .clock import Clock


def _default_response(exc: Exception) -> Any:
    """Duck-typed response extraction covering the big three clients:
    httpx and requests hang the response on ``exc.response``; aiohttp's
    ``ClientResponseError`` carries ``status``/``headers`` on the
    exception itself — so the exception *is* the response there."""
    return getattr(exc, "response", exc)


def _http_status(resp: Any) -> int | None:
    """``status_code`` (httpx/requests) or ``status`` (aiohttp), else None."""
    for attr in ("status_code", "status"):
        value = getattr(resp, attr, None)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _retry_after_seconds(resp: Any) -> float | None:
    """Parse ``Retry-After`` from *resp*'s headers — both dialects.

    Numeric (``Retry-After: 30``) and HTTP-date (``Retry-After: Fri, 10
    Jul 2026 08:00:00 GMT``) forms are handled; homemade parsers
    routinely choke on the date form and either crash or retry
    instantly — a stampede, the exact thing the server asked to avoid.
    Malformed or missing values return None (= exponential backoff),
    never an exception. Plain-dict headers (aiohttp) are
    case-sensitive, so both spellings are tried.
    """
    headers = getattr(resp, "headers", None)
    if headers is None:
        return None
    value = headers.get("Retry-After")
    if value is None:
        value = headers.get("retry-after")
    if value is None:
        return None
    text = str(value).strip()
    try:
        seconds = float(text)
    except ValueError:
        seconds = None
    if seconds is not None:
        # RFC 9110 delay-seconds is digits only: nan/inf/negative are
        # malformed → backoff, not instant retry (nan) or a sleep(inf)
        # OverflowError when max_server_wait=None trusts the server.
        if math.isfinite(seconds) and seconds >= 0:
            return seconds
        return None
    try:
        dt = email.utils.parsedate_to_datetime(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)  # RFC 9110: dates are GMT
    return max(0.0, (dt - datetime.now(UTC)).total_seconds())


class _HttpRetryIf:
    """``retry_if`` for ``Retry.for_http`` — a module-level callable
    class (not a closure) so the policy pickles into process workers."""

    __slots__ = ("statuses", "extract")

    def __init__(
        self, statuses: frozenset[int], extract: Callable[[Exception], Any]
    ) -> None:
        self.statuses = statuses
        self.extract = extract

    def __call__(self, exc: Exception) -> bool:
        status = _http_status(self.extract(exc))
        if status is None:
            # No status to judge (e.g. ConnectionError included in on=):
            # the type filter already admitted it — retry.
            return True
        return status in self.statuses


class _HttpThrottleIf:
    """``throttle_if`` for ``Retry.for_http`` — only explicit HTTP throttle statuses.

    Unlike ``_HttpRetryIf``, exceptions without a status (e.g. ``ConnectionError``)
    return ``False`` so network blips are retried without cutting an adaptive
    limiter's rate.
    """

    __slots__ = ("statuses", "extract")

    def __init__(
        self, statuses: frozenset[int], extract: Callable[[Exception], Any]
    ) -> None:
        self.statuses = statuses
        self.extract = extract

    def __call__(self, exc: Exception) -> bool:
        status = _http_status(self.extract(exc))
        return status is not None and status in self.statuses


class _HttpWaitFrom:
    """``wait_from`` for ``Retry.for_http`` — picklable, see above."""

    __slots__ = ("extract",)

    def __init__(self, extract: Callable[[Exception], Any]) -> None:
        self.extract = extract

    def __call__(self, exc: Exception) -> float | None:
        return _retry_after_seconds(self.extract(exc))


@dataclass(frozen=True, slots=True)
class RateLimit:
    """Rate limit specification.

    ``per`` accepts ``"second"``, ``"minute"``, ``"hour"``, a positive finite
    number of seconds (e.g. ``300``), or a positive :class:`datetime.timedelta`
    (e.g. ``timedelta(minutes=5)``).

    ``burst`` is the token-bucket capacity: how many calls may fire
    immediately before the sustained rate applies. The default of 1 gives
    smooth, evenly-spaced pacing — the safest choice against secondary
    per-second limits. Raise it when the quota genuinely allows bursts
    (e.g. ``RateLimit(600, timedelta(minutes=5), burst=600)``).

    Examples::

        RateLimit(10)                                      # 10/s, evenly spaced
        RateLimit(100, "minute")                           # 100/min, evenly spaced
        RateLimit(100, "minute", burst=20)                 # burst of 20, then refill
        RateLimit(600, timedelta(minutes=5))               # 600 per 5 min, steady
        RateLimit(600, 300)                                # 600 per 300s, steady
    """

    count: float
    per: Literal["second", "minute", "hour"] | float | timedelta = "second"
    burst: int = 1

    _VALID_INTERVALS = {"second": 1.0, "minute": 60.0, "hour": 3600.0}

    def _resolve_period_seconds(self) -> float:
        if isinstance(self.per, str):
            secs = self._VALID_INTERVALS.get(self.per)
            if secs is None:
                raise ValueError(
                    'RateLimit per must be "second", "minute", "hour", '
                    f"a positive number of seconds, or a timedelta, got {self.per!r}"
                )
            return secs
        if isinstance(self.per, timedelta):
            secs = self.per.total_seconds()
            if not math.isfinite(secs) or secs <= 0:
                raise ValueError(
                    f"RateLimit per timedelta must be positive, got {self.per!r}"
                )
            return secs
        if isinstance(self.per, (int, float)) and not isinstance(self.per, bool):
            try:
                secs = float(self.per)
            except OverflowError as exc:
                raise ValueError(
                    f"RateLimit per seconds must be positive and finite, "
                    f"got {self.per!r}"
                ) from exc
            if not math.isfinite(secs) or secs <= 0:
                raise ValueError(
                    f"RateLimit per seconds must be positive and finite, "
                    f"got {self.per!r}"
                )
            return secs
        raise ValueError(
            'RateLimit per must be "second", "minute", "hour", '
            f"a positive number of seconds, or a timedelta, got {self.per!r}"
        )

    def __post_init__(self) -> None:
        # isfinite first: NaN compares False to everything, so `<= 0`
        # alone waves it through and it poisons the bucket math silently.
        try:
            count_f = float(self.count)
        except (OverflowError, TypeError, ValueError) as exc:
            raise ValueError(
                f"RateLimit count must be positive and finite, got {self.count!r}"
            ) from exc
        if (
            isinstance(self.count, bool)
            or not isinstance(self.count, (int, float))
            or not math.isfinite(count_f)
            or count_f <= 0
        ):
            raise ValueError(
                f"RateLimit count must be positive and finite, got {self.count}"
            )
        secs = self._resolve_period_seconds()
        if (
            isinstance(self.burst, bool)
            or not isinstance(self.burst, int)
            or self.burst < 1
        ):
            raise ValueError(f"RateLimit burst must be >= 1, got {self.burst}")
        rate = self.count / secs
        if not math.isfinite(rate) or rate <= 0:
            raise ValueError(
                f"RateLimit rate (count / period) must be positive and finite, "
                f"got {self.count!r} / {self.per!r}"
            )
        interval = 1.0 / rate
        if not math.isfinite(interval) or not math.isfinite(
            (self.burst - 1) * interval
        ):
            raise ValueError(
                f"RateLimit interval / burst window must be finite, "
                f"got count={self.count!r}, per={self.per!r}, burst={self.burst!r}"
            )

    @property
    def period_seconds(self) -> float:
        """Window duration in seconds."""
        return self._resolve_period_seconds()

    @property
    def per_second(self) -> float:
        return self.count / self._resolve_period_seconds()


@dataclass(frozen=True, slots=True)
class Retry:
    """Per-item retry with exponential backoff, jitter, and server-driven waits.

    ``on`` filters by exception type; ``retry_if`` is a predicate on the
    exception *instance* — both must pass for a retry to happen.
    ``wait_from`` extracts a server-mandated wait in seconds from the
    exception (e.g. an HTTP 429 ``Retry-After`` header); when it returns a
    number, that wait replaces the backoff delay — no jitter, no
    ``max_delay`` cap. It is clamped only by ``max_server_wait`` (default
    10 minutes), a guard against a hostile or misconfigured server pinning
    worker threads for hours; set it to ``None`` to trust the server
    unconditionally. When a shared ``Limiter`` is in play, a server-mandated
    wait also pauses the limiter, so one task's throttle signal slows the
    whole pool.

    Examples::

        Retry()                          # 3 attempts, 1s base, exponential + jitter
        Retry(attempts=5, backoff=2.0)   # 5 attempts, 2s base
        Retry(on=(ConnectionError, TimeoutError))  # only retry these
        Retry(jitter=False)              # deterministic delays (testing)

        Retry(                           # honor HTTP 429 + Retry-After
            attempts=5,
            on=(httpx.HTTPStatusError,),
            retry_if=lambda exc: exc.response.status_code in (429, 503),
            wait_from=lambda exc: parse_retry_after(exc.response),  # float | None
        )

    Backoff formula: ``min(backoff * 2^attempt, max_delay) * jitter``
    """

    attempts: int = 3
    backoff: float = 1.0
    max_delay: float = 60.0
    jitter: bool = True
    on: tuple[type[Exception], ...] | None = None
    retry_if: Callable[[Exception], bool] | None = None
    wait_from: Callable[[Exception], float | None] | None = None
    throttle_if: Callable[[Exception], bool] | None = None
    max_server_wait: float | None = 600.0
    clock: Clock | None = None

    def __post_init__(self) -> None:
        if self.attempts < 1:
            raise ValueError(f"Retry attempts must be >= 1, got {self.attempts}")
        # NaN/inf/negative all poison the delay math downstream (NaN wins
        # every min(), a negative backoff yields negative sleeps) — reject
        # at construction, where the mistake is visible.
        if not math.isfinite(self.backoff) or self.backoff < 0:
            raise ValueError(
                f"Retry backoff must be >= 0 and finite, got {self.backoff}"
            )
        if not math.isfinite(self.max_delay) or self.max_delay < 0:
            raise ValueError(
                f"Retry max_delay must be >= 0 and finite, got {self.max_delay}"
            )
        if self.max_server_wait is not None and (
            not math.isfinite(self.max_server_wait) or self.max_server_wait < 0
        ):
            raise ValueError(
                f"Retry max_server_wait must be >= 0 and finite (or None), got "
                f"{self.max_server_wait}"
            )
        if self.clock is not None and not isinstance(self.clock, Clock):
            raise TypeError(
                f"Retry clock must satisfy the Clock protocol, "
                f"got {type(self.clock).__name__}"
            )

    @classmethod
    def for_http(
        cls,
        *,
        on: tuple[type[Exception], ...],
        statuses: set[int] | frozenset[int] = frozenset({429, 503}),
        response: Callable[[Exception], Any] | None = None,
        attempts: int = 3,
        backoff: float = 1.0,
        max_delay: float = 60.0,
        jitter: bool = True,
        max_server_wait: float | None = 600.0,
        clock: Clock | None = None,
    ) -> Retry:
        """A ``Retry`` prewired for the HTTP throttling dance.

        Retries the exception types in *on* when their response status
        is in *statuses* (default 429/503), honoring ``Retry-After`` in
        both its dialects — numeric seconds and HTTP-date — with
        malformed values falling back to exponential backoff. When a
        shared ``Limiter`` is in play, the server-mandated wait pauses
        the whole pool, as with any ``wait_from``.

        No HTTP client is imported. The response is found by duck
        typing: ``exc.response`` when present (httpx, requests),
        otherwise the exception itself (aiohttp puts ``status`` and
        ``headers`` right on it). Pass ``response=`` to override — but a
        custom extractor must tolerate *every* type in *on*: one that
        raises (e.g. ``lambda e: e.response`` meeting a
        ``ConnectionError``) replaces the real exception in the failure
        report and skips the retry. The default is getattr-based and
        safe for any exception.
        Exceptions in *on* that carry no status at all (connection
        errors) are retried — the type filter is the whole decision
        for them.

        Examples::

            Retry.for_http(on=(httpx.HTTPStatusError,))
            Retry.for_http(on=(requests.HTTPError,), statuses={429})
            Retry.for_http(on=(aiohttp.ClientResponseError, ConnectionError))

        Returns a plain frozen ``Retry`` — everything composes.
        """
        extract = response if response is not None else _default_response
        return cls(
            attempts=attempts,
            backoff=backoff,
            max_delay=max_delay,
            jitter=jitter,
            max_server_wait=max_server_wait,
            clock=clock,
            on=on,
            retry_if=_HttpRetryIf(frozenset(statuses), extract),
            wait_from=_HttpWaitFrom(extract),
            throttle_if=_HttpThrottleIf(
                frozenset(statuses) & frozenset({429, 503}), extract
            ),
        )

    def _delay(self, attempt: int) -> float:
        """Compute backoff delay before retry *attempt* (0-indexed)."""
        delay: float = min(self.backoff * (2**attempt), self.max_delay)
        if self.jitter:
            delay *= random.uniform(0.5, 1.5)
        return delay

    def _should_retry(self, exc: Exception) -> bool:
        """True if this exception is retryable (type filter and predicate)."""
        if self.on is not None and not isinstance(exc, self.on):
            return False
        return self.retry_if is None or self.retry_if(exc)

    def _is_throttle(self, exc: Exception) -> bool:
        """True if *exc* signals upstream rate throttling for adaptive limiters."""
        if self.throttle_if is None:
            return False
        if self.on is not None and not isinstance(exc, self.on):
            return False
        return self.throttle_if(exc)

    def _raw_server_wait(self, exc: Exception) -> float | None:
        """Unclamped server-mandated wait extracted from *exc*, or None.

        Returns ``None`` if ``wait_from`` is unset, returns ``None``, or
        returns a non-finite value (NaN/inf). Negative values clamp to ``0.0``.
        """
        if self.wait_from is None:
            return None
        wait = self.wait_from(exc)
        if wait is None:
            return None
        val = float(wait)
        if not math.isfinite(val):
            return None
        return max(0.0, val)

    def _exceeds_max_server_wait(self, wait: float | None) -> bool:
        """True when *wait* exceeds ``max_server_wait`` (must not retry early)."""
        return (
            wait is not None
            and self.max_server_wait is not None
            and wait > self.max_server_wait
        )

    def _server_wait(self, exc: Exception) -> float | None:
        """Server-mandated wait extracted from *exc*, clamped to ``max_server_wait``."""
        wait = self._raw_server_wait(exc)
        if wait is None:
            return None
        if self.max_server_wait is not None:
            wait = min(wait, self.max_server_wait)
        return wait
