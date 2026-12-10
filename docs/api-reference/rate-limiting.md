# Rate Limiting

Pyarallel separates rate limiting into a **spec** and a **runtime**:

- `RateLimit(count, per, burst)` — the immutable spec. Passing it (or a plain
  number) to an entry point creates a private limiter for that call.
- `Limiter(rate_limit)` — the shareable runtime. Pass the same instance to
  multiple calls and functions to draw from **one budget** — the right model
  when a quota belongs to an API key rather than to a single operation.

## Basic Usage

```python
from pyarallel import parallel_map, RateLimit

results = parallel_map(call_api, ids, rate_limit=RateLimit(100, "minute"))
results = parallel_map(fn, items, rate_limit=10)  # shorthand: 10/second

# burst: how many calls may fire immediately before the sustained rate
# applies. Default 1 = smooth, even pacing (safest against secondary
# per-second limits); raise it when the quota genuinely allows bursts.
results = parallel_map(call_api, ids,
                       rate_limit=RateLimit(100, "minute", burst=20))
```

The `RateLimit` parameter table lives in the
[core reference](core.md#ratelimit).

## Sharing One Budget: `Limiter`

Real quotas are per API key, not per call. A `RateLimit` passed directly
creates a fresh limiter each call — two concurrent maps would each think
they own the full quota. Share a `Limiter` instead:

```python
from pyarallel import Limiter, RateLimit, parallel_map

limiter = Limiter(RateLimit(100, "minute"))

users  = parallel_map(fetch_user,  user_ids,  rate_limit=limiter)
orders = parallel_map(fetch_order, order_ids, rate_limit=limiter)  # same quota
```

One `Limiter` instance may be used from many threads **and** event loops at
once — the same object works across `parallel_map` and `async_parallel_map`
concurrently.

### Server-Mandated Holds: `pause()`

`Limiter.pause(seconds)` holds all slots until the deadline passes — including
callers already sleeping toward a slot, who re-check on wake and honor the
hold. You rarely call it yourself — `Retry(wait_from=...)` calls it
automatically when a task hits a 429 (see [Retry](core.md)), so one task's
throttle signal slows the whole pool. Concurrent pauses don't stack; the
furthest deadline wins. The pause also empties the bucket: traffic resumes
with one call at the deadline and the rest at the refill pace, never a burst
into a server that just said stop.

## How It Works

Rate limiting uses a **token bucket** with commit-at-grant acquisition:

1. The bucket holds up to `burst` tokens and refills at the spec's rate
2. A caller consumes a token only at the moment it is granted; a caller
   that gives up while waiting (timeout, cancellation) consumes nothing —
   abandoned waits never leak capacity
3. Sleeping callers re-check shared state when they wake, so a `pause()`
   issued mid-sleep is honored, never bypassed
4. Refill is capped at `burst` — idle time never accumulates more than one
   burst of credit
5. Thread-safe and event-loop-safe — the lock is held only for bookkeeping,
   never while sleeping. Waiters are not queued FIFO; under heavy contention
   grant order is not guaranteed, only the aggregate rate
6. With `retry=`, every retry attempt draws a fresh token — retries are API
   calls too and never bypass the limiter (exception: `executor="process"`
   workers can't share the parent's limiter, so their retries pace only by
   backoff)

Two implementation notes worth knowing: rate limiting applies at
**submission time** for sync (items enter the pool at the controlled
rate) and at **execution time** for async (tasks acquire the token
inside the semaphore). Decorated functions take `rate_limit=` as a
default and per-call override like every other option.

For guidance — headroom below the documented limit, when to share a
`Limiter`, burst discipline — see
[Best Practices](../user-guide/best-practices.md#rate-limiting).

## Adaptive Rate Limiting (AIMD)

When the real server quota is lower than your configured `RateLimit` (a shared
API key, a mid-run tier change, or an API that throttles without `Retry-After`),
opt into adaptive pacing with `adaptive=True`:

```python
import httpx
from pyarallel import Limiter, RateLimit, Retry, parallel_map

limiter = Limiter(RateLimit(100, "second"), adaptive=True)
retry = Retry.for_http(on=(httpx.HTTPStatusError, httpx.TransportError))

result = parallel_map(call_api, items, rate_limit=limiter, retry=retry)
print(f"settled at {limiter.rate:.1f} req/s")
```

With `adaptive=True`, the configured `RateLimit` is the **ceiling**:

- On any throttle signal (`Retry.for_http` 429/503 statuses, positive
  `Retry.wait_from` waits, or a custom `Retry(throttle_if=...)`), the limiter
  halves its rate (at most once per overload window, down to 2% of the ceiling)
  alongside any `Retry-After` pause.
- Connection errors (no HTTP status) and non-throttle retry statuses (e.g.
  `500`/`502` when added to `statuses=`) are retried without cutting the rate.
- On each successful call, the rate climbs additively back toward the ceiling.
- Like `Limiter.pause()`, adaptive rate feedback applies to in-process engines
  (`executor="thread"`, `sequential=True`, and async); `executor="process"` and
  `"interpreter"` workers do not share the parent `Limiter`.

## Sharing a Quota Across Processes (`LimiterBackend`)

By default, `Limiter` holds its bucket in memory (one process). When several
processes or containers share one API key — e.g. a cron job and a backfill —
pass a `LimiterBackend` and a `key=`:

```python
from pyarallel import Limiter, RateLimit, SqliteLimiterBackend, parallel_map

with SqliteLimiterBackend("quota.db") as backend:
    limiter = Limiter(
        RateLimit(600, "minute"),
        backend=backend,
        key="companies-house",
    )
    result = parallel_map(call_api, items, workers=8, rate_limit=limiter)
```

`SqliteLimiterBackend` uses a single-row GCRA reservation model under
`BEGIN IMMEDIATE` and SQLite's `unixepoch('subsec')` clock, so multiple
processes on one host share one rate budget and cross-process `Retry-After`
pauses without read-modify-write races. If the backend is unavailable, it fails
closed (raises) rather than falling back to unlimited throughput.

For multi-host quotas, implement the two-method `LimiterBackend` protocol
(`acquire(key, rate) -> float` and `pause(key, seconds) -> None`):

- **Postgres:** keep one row per `key` (`next_allowed DOUBLE PRECISION`,
  `not_before DOUBLE PRECISION`), run `SELECT ... FOR UPDATE` with
  `EXTRACT(EPOCH FROM clock_timestamp())` as the clock, and update
  `next_allowed = GREATEST(next_allowed, now) + interval` when granted.
- **Redis:** run an atomic Lua GCRA script using `redis.call('TIME')` so all
  hosts share Redis's clock and `pause()` updates the same key's `not_before`.


## Per-Key Rate & Concurrency Limiting: `KeyedLimiter` and `Bulkhead`

When fanning out over many hosts or tenants, a single global `Limiter` forces
every host down to the slowest host's pace. `KeyedLimiter` tracks per-key
pacing and per-key in-flight concurrency without head-of-line blocking:

```python
from urllib.parse import urlsplit
from pyarallel import KeyedLimiter, RateLimit, parallel_map

limiter = KeyedLimiter(
    key=lambda url: urlsplit(url).hostname or "",
    rate=RateLimit(1, "second"),
    max_in_flight=1,
    max_keys=10_000,
)
# Slow down a specific host live (even mid-run)
limiter.set_rate("slow.example", RateLimit(0.5, "second"))

result = parallel_map(fetch, urls, workers=50, rate_limit=limiter)
```

- **No head-of-line blocking**: while one key is at `max_in_flight` or waiting
  for its next token, items for other keys are admitted immediately while
  strict per-key FIFO order is preserved.
- **Per-key `Retry-After`**: a 429 on key A calls `limiter.pause("A", wait)`,
  pausing only key A while key B continues at full speed.
- **Cross-process spacing**: pass `backend=SqliteLimiterBackend(...)` to share
  per-key spacing across processes (in-flight counts stay in-process).
- **`Bulkhead(max_in_flight)`**: a thin wrapper around `KeyedLimiter` with one
  fixed key for capping concurrent in-flight work across multiple runs sharing
  one downstream pool.

## Deferring Items Without Failing: `Defer`, `Deferred`, and `Starved`

When an item cannot run right now (cooldown, long pacing window, unready
dependency) but has not failed, raise `Defer(until=..., reason=...)`:

```python
import time
from pyarallel import Defer, parallel_map


def fetch(url):
    wait = check_cooldown(url)
    if wait > 5.0:
        raise Defer(until=time.monotonic() + wait, reason="cooldown")
    return do_fetch(url)


result = parallel_map(fetch, urls, workers=20, max_deferrals=12)
for idx, deferred in result.deferred():
    reschedule(urls[idx], deferred.until, deferred.reason)
```

- `Retry` never catches `Defer` (zero attempts spent on deferral).
- Items exceeding `max_deferrals` (default `12`) become `Starved(deferrals, reason)`.
- On `timeout=` or `StopToken`, still-deferred items are reported as
  `Deferred(until, reason)` via `result.deferred()` and are never checkpointed
  as done.
