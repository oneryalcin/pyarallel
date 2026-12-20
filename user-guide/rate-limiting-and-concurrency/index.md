# Rate Limiting & Concurrency

Pyarallel separates **rate specs** (`RateLimit`) from **runtime pacing state** (`Limiter`, `KeyedLimiter`, `Bulkhead`). Start with a plain number when one call owns its quota, and reach for a stateful limiter when multiple calls, processes, or target hosts share limits.

## Which Limiter Should I Use?

| Scenario                                      | Primitive                                                          | Why                                                                    |
| --------------------------------------------- | ------------------------------------------------------------------ | ---------------------------------------------------------------------- |
| One call, simple RPS limit                    | `rate_limit=10` or `RateLimit(100, "minute", burst=20)`            | Zero boilerplate; token bucket created for that run                    |
| Multiple calls/functions share one API key    | `Limiter(RateLimit(100, "minute"))`                                | One shared token bucket + shared `Retry-After` pause                   |
| Quota is unknown or shared with other clients | `Limiter(RateLimit(100, "minute"), adaptive=True)`                 | Cuts rate on 429/503 and recovers smoothly (AIMD)                      |
| Multiple OS processes share one quota         | `Limiter(..., backend=SqliteLimiterBackend("rate.db"), key="api")` | Single-row SQLite GCRA coordinates spacing and pauses across processes |
| Across machines                               | [PostgresLimiterBackend](#postgresql)                              | Shared rate budgets, pauses and optional exclusive job ownership       |
| Fan-out across many hosts/tenants/keys        | `KeyedLimiter(key=..., rate=..., max_in_flight=...)`               | Per-key rate & concurrency caps without head-of-line blocking          |
| Shared concurrency cap (no rate limit)        | `Bulkhead(8)`                                                      | Reusable cross-operation in-flight cap (e.g., DB pool limit)           |

## Token Bucket & Burst (`RateLimit`)

```
from pyarallel import RateLimit, parallel_map

# 10 requests/second, burst of 1
result = parallel_map(fetch, urls, rate_limit=10)

# 100 requests/minute, allow an initial burst of 20
result = parallel_map(
    fetch,
    urls,
    rate_limit=RateLimit(100, "minute", burst=20),
)
```

Supported periods: `"second"`, `"minute"`, `"hour"`, a positive number of seconds (e.g. `RateLimit(600, 300)`), or a `datetime.timedelta` (e.g. `RateLimit(600, timedelta(minutes=5))`). When `burst` is omitted, it defaults to `1` (steady admission spacing, strictly `<= count` per period). Raising `burst` allows an initial burst up to `burst` followed by steady refill (`count / period_seconds`). Tokens are acquired at **admission** (when an item is submitted to a worker), so if workers queue briefly or an item makes multiple downstream requests, arrivals at the server can show small bursts bounded by `window_size`.

## Sharing a Quota Across Calls (`Limiter`)

When the quota belongs to an **API key** rather than a single loop, construct one `Limiter` and pass it to every job that spends that key:

```
from pyarallel import Limiter, RateLimit, Retry, parallel_map

api_budget = Limiter(RateLimit(100, "minute", burst=10))
retry = Retry.for_http(on=(HttpError,), attempts=4)

users = parallel_map(fetch_user, user_ids, rate_limit=api_budget, retry=retry)
orders = parallel_map(fetch_order, order_ids, rate_limit=api_budget, retry=retry)
```

Both runs draw from the same bucket. When **any** task receives a `429 Retry-After`, `Retry.for_http()` pauses `api_budget` so **every** worker in the pool waits out the window together instead of stampeding the API.

Multi-request items

If a single item makes more than one API call (for example, paginated fetches) under a `Limiter`, grab extra tokens inside the task via [`current_run().wait()`](https://oneryalcin.github.io/pyarallel/user-guide/stopping-and-run-context/#run-context-current_run) (or `await current_run().wait_async()` in async tasks — never call sync `.wait()` inside an `async def`) so waits wake immediately if the run stops. Note that `current_run().limiter` is `None` when using `KeyedLimiter` or `Bulkhead`.

## Adaptive Rate Limiting (`adaptive=True`)

When you don't know the real server limit — or other services share the same API key — enable AIMD (Additive Increase, Multiplicative Decrease) adaptation:

```
from pyarallel import Limiter, RateLimit, Retry, parallel_map

limiter = Limiter(
    RateLimit(100, "second"),
    adaptive=True,   # cuts rate on throttle signals; climbs back smoothly on success
)

result = parallel_map(
    fetch,
    urls,
    workers=16,
    rate_limit=limiter,
    retry=Retry.for_http(on=(HttpError,), attempts=5),
)

print(f"Final effective rate: {limiter.rate:.1f} req/s")
```

- `Retry.for_http()` automatically marks HTTP `429` and `503` as throttle signals while ignoring `500`/`502` or connection resets.
- For non-HTTP services, pass a custom `throttle_if=lambda exc: ...` predicate on `Retry(...)`.
- Read the current effective pace at any time via `limiter.rate` (requests/second).

## Sharing Quotas Across Processes (`LimiterBackend`)

An in-process `Limiter` coordinates threads and async tasks inside one Python process. To share a quota and `Retry-After` pauses across separate worker processes on the same machine, pass `SqliteLimiterBackend`:

```
from pyarallel import Limiter, RateLimit, SqliteLimiterBackend, parallel_map

backend = SqliteLimiterBackend("api-quota.db", busy_timeout=10.0)
limiter = Limiter(RateLimit(60, "minute"), backend=backend, key="openai-prod")

try:
    result = parallel_map(call_api, prompts, workers=8, rate_limit=limiter)
finally:
    backend.close()
```

- Uses single-row GCRA under SQLite `BEGIN IMMEDIATE` transactions with SQLite's own `unixepoch('subsec')` clock.
- Database files are created with `0o600` permissions and fail closed on backend errors.
- Other stores can implement the two-method `LimiterBackend` protocol.

### PostgreSQL

Install `pyarallel[postgres]` for Psycopg 3. Provision a dedicated schema once on a single writable PostgreSQL primary. Every participating machine uses the same database, schema, logical key, rate and burst.

```
CREATE SCHEMA quotas;
CREATE TABLE quotas.pyarallel_quota (
    key text PRIMARY KEY,
    next_allowed double precision NOT NULL,
    not_before double precision NOT NULL,
    fence bigint NOT NULL DEFAULT 0,
    pending_cooldown double precision
);
```

To migrate the original three-column table, drain workers, run the following once, then restart. Existing admission deadlines and pauses are preserved. Keep rows used for ownership permanently. Deleting or resetting a row can reissue an old fencing token.

```
ALTER TABLE quotas.pyarallel_quota
    ADD COLUMN fence bigint NOT NULL DEFAULT 0,
    ADD COLUMN pending_cooldown double precision;
```

Pass a zero-argument factory for an idle synchronous Psycopg connection context with tuple rows. A process-local pool's `pool.connection` also works. The role needs schema usage and SELECT, INSERT and UPDATE on the table. Set connection, statement and lock timeouts on the driver or server. A database call can outlast a limiter timeout. Database errors propagate. A lost commit acknowledgement can cost a slot.

#### Example on two machines

Set `QUOTA_DSN` to the same writable database on both machines. Run the same code on each. A burst of one at 100 requests per minute admits one request every 0.6 seconds across both machines. A pause on either machine extends the shared deadline, including after the worker exits.

```
import os
import psycopg
from pyarallel import Limiter, PostgresBusy, PostgresLimiterBackend, RateLimit

def connect():
    return psycopg.connect(os.environ["QUOTA_DSN"], connect_timeout=5)

quota = PostgresLimiterBackend(connect, schema="quotas")
rate = RateLimit(100, "minute", burst=1)
limiter = Limiter(rate, backend=quota, key="account-42")
if limiter.wait(timeout=5):
    print("One admission on either machine")
    # If the response asks for a 60-second pause, call limiter.pause(60).
```

Each admission locks one row, reads the database clock and commits before returning. Denials reserve nothing. Use `quota.pause(key, seconds)` for a relative delay or `quota.pause_until(key, epoch_seconds)` for a Unix deadline. Neither shortens an existing pause. Pacing resumes with one slot at expiry.

#### Exclusive jobs and end-to-start spacing

For a key that allows a single active operation, use `hold` on **every** participant. It takes a PostgreSQL session advisory lock, then checks the rate and pause in the same admission transaction. A denied call raises `PostgresBusy` without consuming a rate slot. Its `retry_after` is a delay in seconds, or `None` when another session holds the key and its finish time is unknown. Retry outside the context. Keep a consistent rate for each key.

Pass `cooldown=2` to wait at least two seconds **after the context exits**, including on exceptions. A five-second operation starting at time zero allows the next operation at seven seconds or later. The admission rate and any longer server pause still apply. The default cooldown is zero. If the holder dies, the next contender starts the pending cooldown from the time it detects the lost session. Later attempts keep this deadline.

This example uses a separate key from the plain limiter above. Supply a `send` callable that observes the existing network and origin limits and returns an object with a `retry_after_seconds` field and a string `value`. The application owns the `results` table.

```
def update(send):
    key = "exclusive-42"
    try:
        with quota.hold(key, rate, cooldown=2) as token:
            # Check again if any work was queued after admission.
            delay = quota.remaining_pause(key, token)
            if delay:
                return "retry", delay
            result = send()
            if result.retry_after_seconds is not None:
                quota.pause(key, result.retry_after_seconds)
                return "retry", result.retry_after_seconds
            with quota.fenced(key, token) as db:
                db.execute(
                    "INSERT INTO results (source, value) VALUES (%s, %s)",
                    (key, result.value),
                )
            return "saved", token
    except PostgresBusy as busy:
        return "retry", busy.retry_after
```

For whole-job ownership without consuming an admission slot, omit `rate`. In that case keep a per-request limiter inside the job. A pause still blocks ownership. Ordinary `acquire` and `Limiter.wait` calls only coordinate admission. They do not compete for the exclusive lock. Avoid acquiring two rate slots for one request. Keep transport-level pacing for every outgoing request and retry, including when a job produces several network calls. A new pause can arrive after the final check. An already sent request cannot be recalled.

#### Fencing and failure boundaries

Each grant increments a durable per-key token. Use the exact key and token for every protected write. A fenced transaction locks the quota row, checks the token and verifies the owner session is still present. If the owner has exited or a successor has taken over, it raises `StaleFence` before entering the body. A successor waits for an already admitted write transaction to finish. Let the context commit or roll back the writes. Keep transactions short and do not nest quota operations on the same key inside them. This fence covers writes made in the transaction. Other databases and external side effects need their own enforcement.

`hold` requires an exclusively checked-out, session-pinned connection through exit, including during idle periods. Transaction pooling cannot provide that guarantee. A second checkout serves `fenced`, `remaining_pause` or `pause`. Size the pool for all concurrent holders plus independent progress on these calls. Session loss releases the lock when PostgreSQL detects the disconnect. A stalled but connected process keeps its lock. A process that loses its session must stop work. A replacement must obtain a fresh token.

## Per-Key Limiting Without Head-of-Line Blocking (`KeyedLimiter`)

When fanning out across many hosts, tenants, or networks, one slow or rate-limited target should **never** stall healthy targets. `KeyedLimiter` maintains per-key pacing and concurrency caps with non-FIFO admission across keys (while preserving FIFO order *within* each key):

```
from urllib.parse import urlparse
from pyarallel import KeyedLimiter, RateLimit, Retry, parallel_map

per_host = KeyedLimiter(
    key=lambda url: urlparse(url).netloc,
    rate=RateLimit(2, "second", burst=2),
    max_in_flight=4,
    max_keys=10_000,   # LRU eviction of idle keys
)

result = parallel_map(
    fetch,
    urls,
    workers=20,
    rate_limit=per_host,
    retry=Retry.for_http(on=(HttpError,), attempts=4),
)
```

Key behaviors:

- **Per-key `Retry-After` isolation:** a `429` from `host-a` pauses only `host-a`; `host-b` keeps running at full speed.
- **Live mid-run tuning:** call `per_host.set_rate("slow.example.com", RateLimit(1, "second"))` while a run is active to slow down a struggling target.
- **Cross-process spacing:** pass `backend=SqliteLimiterBackend(...)` to `KeyedLimiter` to share per-key spacing across processes while keeping `max_in_flight` in-process.
- **Inspect state:** `per_host.in_flight(key)` returns current in-flight count for a key.
- **Supported engines:** `executor="thread"`, `sequential=True`, and all `async_parallel_*` APIs (`executor="process"` and `"interpreter"` raise `ValueError`). `current_run().limiter` is `None` when using `KeyedLimiter` or `Bulkhead`.

## Cross-Operation Concurrency Cap (`Bulkhead`)

`Bulkhead(max_in_flight)` is a thin wrapper over `KeyedLimiter` for capping total concurrent calls across multiple operations without rate limiting (for example, protecting a database pool):

```
from pyarallel import Bulkhead, parallel_map

db_pool = Bulkhead(8)

# Even if both run concurrently from different threads, at most 8 total
# tasks enter the DB at once.
r1 = parallel_map(query_a, items_a, workers=16, rate_limit=db_pool)
r2 = parallel_map(query_b, items_b, workers=16, rate_limit=db_pool)
```
