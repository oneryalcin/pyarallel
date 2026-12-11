# Testing Pyarallel Applications

Code built on pyarallel is testable without real HTTP, without sleeping
through backoff, and without flaky thread timing. Every snippet on this
page is API-checked in CI; the patterns below are the ones the library
itself is tested with.

## Run it inline: `sequential=True`

`sequential=True` runs every item in the calling thread — no pool,
deterministic order, real stack traces, working breakpoints and
`pdb`. Rate limits, retry, checkpointing, and `stop=` all still apply,
and `workers` is ignored rather than rejected, so the production call
site doesn't need to change shape:

```python
def test_enrichment():
    result = parallel_map(enrich, ROWS, sequential=True)
    assert result.values() == EXPECTED
```

Use it for every test that isn't specifically about concurrency.

## Kill the sleeps: `Retry(backoff=0, jitter=False)`

Exponential backoff is correct in production and agony in a test suite.
Zero it out — retries still happen, attempts are still counted in the
result metadata, and the test runs in microseconds:

```python
def test_transient_errors_are_retried():
    calls = {"n": 0}

    def flaky(x):
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionError("transient")
        return x

    result = parallel_map(
        flaky,
        [1],
        retry=Retry(attempts=3, backoff=0, jitter=False),
        sequential=True,
    )
    assert result.ok
    assert result.item_results()[0].attempts == 3
```

Keep the production `Retry` in one module-level constant and override
it in tests, rather than scattering retry policies through call sites.

## Assert outcomes, not internals

A run ends in exactly one of four states, and your error-handling code
should have a test per state it handles. Each state is cheap to
manufacture:

```python
def test_dead_api_aborts_early():
    def boom(x):
        raise RuntimeError("api down")

    result = parallel_map(boom, range(100), max_errors=1, sequential=True)
    assert result.status is RunStatus.ABORTED
    assert result.ok_values() == []          # partials, honestly
    with pytest.raises(Aborted):
        result.values()                       # the whole list refuses to lie
```

```python
def test_wall_clock_budget():
    def slow(x):
        time.sleep(0.05)
        return x

    result = parallel_map(slow, range(50), timeout=0.1, workers=2)
    assert result.status is RunStatus.TIMED_OUT
    with pytest.raises(TimeoutError):
        result.values()


def test_operator_cancellation():
    token = StopToken()
    token.stop()  # pre-stopped: the run cancels at the first admission gate

    result = parallel_map(str, range(5), stop=token, sequential=True)
    assert result.status is RunStatus.CANCELLED
    with pytest.raises(Cancelled):
        result.values()
```

The contract these tests lean on: `values()` raises on any truncated
run (`TimeoutError` / `Aborted` / `Cancelled`) and on item failures
(`ExceptionGroup`); `ok_values()` is the explicit opt-in to partial
results. Test both sides of it.

## Test `Retry-After` handling without sleeping

Server-driven backoff is the code path most worth testing and the one
nobody wants to wait for. Hand-build the throttled response with a
`Retry-After: 0` header — the full 429 path executes, the pause is
zero:

```python
import io
import urllib.error
from email.message import Message


def throttled_then_ok():
    headers = Message()
    headers["Retry-After"] = "0"
    calls = {"n": 0}

    def fetch(x):
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.HTTPError(
                "http://api", 429, "Too Many Requests", headers, io.BytesIO()
            )
        return x

    return fetch


def test_429_is_retried():
    result = parallel_map(
        throttled_then_ok(),
        [1],
        retry=Retry.for_http(on=(urllib.error.HTTPError,), backoff=0, jitter=False),
        sequential=True,
    )
    assert result.ok
    assert result.item_results()[0].attempts == 2
```

The same shape works for `httpx.HTTPStatusError` or any client whose
exception exposes the response — pass the appropriate `on=` tuple.

## Virtual time: `FakeClock` and the `Clock` protocol

When you want to assert *how long* a rate-limited run, backoff schedule, or
`Retry-After` pause waited — without sleeping in real time or monkeypatching
`time.sleep` — pass a `FakeClock` from `pyarallel.testing` (or any custom
object implementing the `Clock` protocol: `now()`, `sleep()`, `asleep()`):

```python
from pyarallel import Limiter, RateLimit, Retry, parallel_map
from pyarallel.testing import FakeClock


def test_retry_after_pauses_in_virtual_time():
    clock = FakeClock()
    limiter = Limiter(RateLimit(10, "second"), clock=clock)
    retry = Retry.for_http(
        on=(urllib.error.HTTPError,),
        attempts=3,
        jitter=False,
        clock=clock,
    )
    headers = Message()
    headers["Retry-After"] = "7"
    calls = {"n": 0}

    def fetch(x):
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.HTTPError(
                "http://api", 429, "Too Many Requests", headers, io.BytesIO()
            )
        return x

    result = parallel_map(
        fetch,
        [1, 2],
        rate_limit=limiter,
        retry=retry,
        clock=clock,
        sequential=True,
    )
    assert result.ok
    assert clock.now() >= 7.0
```

`FakeClock.sleep()` and `FakeClock.asleep()` advance virtual time immediately
without blocking, so a 7-second `Retry-After` pause or a 60-second rate-limit
window finishes in milliseconds. Virtual sleeps are additive across concurrent
workers: elapsed time is exact under `sequential=True` or `concurrency=1`, and
lower-bounded (`>=`) under higher concurrency.

!!! note "Boundaries of `FakeClock`"
    - **Cross-process backends (`backend=`):** `clock=` and `adaptive=True` are rejected when `backend=` is set (cross-process stores such as `SqliteLimiterBackend` coordinate on real wall-clock time across processes). Use an in-memory `Limiter(..., clock=FakeClock())` for virtual-time unit tests.
    - **Wall-clock holes:** `drain=` always measures real wall-clock time (it is an OS thread/task shutdown grace period), and HTTP-date `Retry-After` headers (RFC 9110 timestamps) are computed against `datetime.now(UTC)` — use integer-seconds `Retry-After: 7` headers in virtual-time tests.
    - **Don't spy on `Limiter.wait()`:** internal admission uses interruptible wait hooks so cancellation wakes promptly; assert pacing using `FakeClock.now()` timestamps or fake-server counters rather than subclassing `Limiter.wait()`.

## Checkpoint tests: count the calls

The checkpoint contract is "a rerun skips every committed checkpoint row."
Assert exactly that, with a call counter and `tmp_path`:

```python
def test_rerun_skips_completed_work(tmp_path):
    ckpt = tmp_path / "run.ckpt"
    calls = {"n": 0}

    def work(x):
        calls["n"] += 1
        return x * 2

    parallel_map(work, range(5), checkpoint=ckpt, sequential=True)
    assert calls["n"] == 5

    result = parallel_map(work, range(5), checkpoint=ckpt, sequential=True)
    assert calls["n"] == 5                    # zero new calls
    assert result.values() == [0, 2, 4, 6, 8]
```

And the invalidation side — bumping `checkpoint_version` must refuse to
mix old rows into a new run:

```python
def test_version_bump_invalidates_old_rows(tmp_path):
    ckpt = tmp_path / "run.ckpt"
    parallel_map(str, range(5), checkpoint=ckpt, checkpoint_version="v1", sequential=True)

    with pytest.raises(CheckpointError):
        parallel_map(str, range(5), checkpoint=ckpt, checkpoint_version="v2", sequential=True)
```

That unit test covers committed rows. In a hard-kill integration test, a
remote call may succeed before its local checkpoint write; such boundary work
can replay. Count at the fake server, and require remote idempotency when a
repeated mutation would be unsafe.

## When you do test real concurrency

- **Process/interpreter executors** need module-level functions —
  a lambda or closure defined inside a test will fail to pickle.
  Define workers at test-module scope.
- **Don't assert completion order** on streaming calls unless you
  passed `ordered=True`; completion order is nondeterministic by
  design. Sort, or assert on the set.
- **Assert cost, not just correctness, for pacing.** A rate-limit test
  that only checks results can pass while pacing is broken; assert on
  elapsed time bounds (generously) or on a server-side counter, the way
  [`examples/resilience_demo.py`](https://github.com/oneryalcin/pyarallel/blob/main/examples/resilience_demo.py)
  has the fake server measure the pool's silence.

## Imports used above

```python
import time
import pytest
from pyarallel import (
    Aborted, Cancelled, CheckpointError, Retry, RunStatus, StopToken, parallel_map,
)
```
