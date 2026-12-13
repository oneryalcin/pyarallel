# Retries, Circuit Breakers & Deferral

External services push back in three distinct ways: **transient glitches** (retry with backoff), **sustained refusal from one target** (trip a circuit breaker), and **not ready yet** (defer until a later time without failing). Pyarallel gives each its own clean primitive.

## Which Mechanism Should I Use?

| Symptom                                                                                                   | Primitive                                                                                                      | What happens                                                                                    |
| --------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------- |
| Transient `429`, `503`, `502`, timeout, or connection reset                                               | `Retry` / `Retry.for_http()`                                                                                   | Retries with capped exponential backoff + jitter; `Retry-After` pauses the shared `Limiter`     |
| One target/host keeps returning `403`/WAF/refusals while other targets are healthy                        | `KeyedBreaker`                                                                                                 | Opens circuit for that key only; remaining items become `Skipped` without tripping `max_errors` |
| Item cannot proceed right now (e.g., lease busy, quota window opens at `t`), shouldn't count as a failure | `raise Defer(until=..., reason=...)`                                                                           | Requeues item without spending a retry attempt or holding a worker slot                         |
| Credential revoked (`401`), billing exhausted, or unrecoverable bug                                       | [`stop_on=`](https://oneryalcin.github.io/pyarallel/user-guide/stopping-and-run-context/#fatal-errors-stop_on) | Bypasses retry and immediately aborts the whole run (`RunStatus.ABORTED`)                       |

## Per-Item Retry & Server-Driven Backoff (`Retry`)

```
from pyarallel import Limiter, RateLimit, Retry, parallel_map

limiter = Limiter(RateLimit(100, "minute"))

# HTTP-aware preset: retries 429 and 503 by default (pass statuses= to add 5xx);
# honors Retry-After (numeric seconds and HTTP-date) and pauses the shared limiter.
retry = Retry.for_http(
    on=(httpx.HTTPStatusError, httpx.TransportError),
    statuses={429, 500, 502, 503, 504},
    attempts=5,
    backoff=0.5,
    max_delay=30.0,
)

result = parallel_map(fetch, urls, workers=10, rate_limit=limiter, retry=retry)
```

For non-HTTP errors, build `Retry` directly:

```
from pyarallel import Retry, parallel_map

retry = Retry(
    attempts=4,
    backoff=0.2,
    max_delay=10.0,
    jitter=True,
    on=(ConnectionError, TimeoutError),
    retry_if=lambda exc: getattr(exc, "transient", True),
    wait_from=lambda exc: getattr(exc, "retry_after", None),
    throttle_if=lambda exc: getattr(exc, "throttled", False),
)

result = parallel_map(call_service, items, retry=retry)
```

- **Coordinated backoff:** whenever `wait_from(exc)` returns a positive wait (or `Retry.for_http()` parses `Retry-After`), pyarallel pauses the shared `Limiter` (or that key in `KeyedLimiter`) so other workers don't keep triggering `429`s. `Retry-After: 0` retries immediately per RFC 9110 (supply a custom `wait_from=` if your upstream needs a minimum floor).
- **Receipt metadata:** `ItemResult.attempts` records how many attempts each item actually took (`0` for checkpoint hits or skipped items).

## Per-Target Circuit Breaker (`KeyedBreaker`)

When scraping or syncing across many targets, one host may start returning `403`s or WAF challenges. Retrying every remaining URL for that host wastes time, and `max_errors` would abort healthy hosts too. `KeyedBreaker` trips **only the refusing key**:

```
from urllib.parse import urlparse
from pyarallel import KeyedBreaker, Skipped, parallel_map

breaker = KeyedBreaker(
    key=lambda url: urlparse(url).netloc,
    # For httpx/requests errors, read exc.response.status_code:
    trip_on=lambda exc: getattr(getattr(exc, "response", None), "status_code", None) == 403,
    threshold=3,       # trip after 3 refusals...
    within=60.0,       # ...within 60 seconds
    cooldown=30.0,     # allow 1 half-open probe after 30 seconds
)

result = parallel_map(fetch, urls, workers=16, breaker=breaker, max_errors=20)

skipped = [r for r in result.item_results() if isinstance(r.error, Skipped)]
```

How `KeyedBreaker` behaves:

- **Bypasses `Retry`:** exceptions matching `trip_on` fail immediately and record a refusal for that key.
- **Skip or defer on open (`on_open=`):** by default (`on_open="skip"`), items hitting an open circuit are marked with `Skipped(reason, key=...)` and do **not** count toward `max_errors`. Pass `on_open="defer"` (requires a finite `cooldown=`) to park open-key items in the deferred heap until cooldown elapses instead of skipping them — if the target recovers on the half-open probe, parked items run automatically; if the run times out or stops first, they surface in `result.deferred()`.
- **Half-open probing:** after `cooldown` seconds, one item for that key is admitted as a probe. If it succeeds, the circuit closes; if it fails with `trip_on`, the circuit re-opens.
- **Inspect & reset:** `breaker.state(key)` returns `"closed"`, `"open"`, or `"half_open"`; `breaker.is_open(key)` returns `True` only while `state(key) == "open"`; `breaker.reset(key)` resets one key (or `breaker.reset()` resets all keys).
- **Supported engines:** collected sync (`executor="thread"`, `sequential=True`) and async maps/starmaps (`parallel_iter` / `async_parallel_iter` do not accept `breaker=`).

## Deferring Items Without Failing (`Defer`)

Sometimes a task discovers mid-flight that an item shouldn't run *right now* — for example, a downstream resource is locked until a timestamp or a per-tenant budget opens in 5 seconds — and you don't want to hold a worker thread or burn a retry attempt.

Raise `Defer(until=..., reason=...)` from anywhere inside the task (or a helper called by it):

```
import time
from pyarallel import Defer, Deferred, Starved, parallel_map

def process(job):
    ready_at = next_available_window(job)
    if ready_at > time.monotonic():
        raise Defer(until=ready_at, reason="window not open yet")
    return execute(job)

result = parallel_map(process, jobs, workers=8, max_deferrals=12, timeout=60.0)

# Persist items still waiting when timeout/stop hit for a later run:
for idx, err in result.deferred():
    requeue_for_later(jobs[idx], until=err.until, reason=err.reason)
```

Key semantics:

- **Zero attempts spent:** `Retry` never catches `Defer`, and worker slots are released immediately while the item waits in the engine's deferred heap. Prior retry attempts before a deferral are preserved in `ItemResult.attempts`, and each re-admission draws a fresh `Limiter` token when pacing is active.
- **Clock domain & `Defer.after()`:** `Defer(until=...)` expects an **absolute** timestamp in the run's clock domain (`time.monotonic() + delay`, or `clock.now() + delay` under [`FakeClock`](https://oneryalcin.github.io/pyarallel/user-guide/testing/#virtual-time-fakeclock-and-the-clock-protocol)). Use `Defer.after(delay, reason=..., clock=...)` when you have a relative duration so you cannot accidentally pass relative seconds to `until=`.
- **Bounded without stalling runnable work:** Deferred items do not consume `window_size` slots (so runnable items keep flowing), and are capped separately (`max(window_size * 16, 64)`) so unbounded generators stay bounded in memory.
- **Bounded retries of deferral (`max_deferrals=12`):** if an item defers more than `max_deferrals` times, it fails with `Starved(deferrals, reason)`.
- **Run stops while deferred:** on collected maps, if `timeout=`, `StopToken`, `max_errors`, or `stop_on` ends the run while items are still waiting, those items are recorded as `Deferred(until, reason)` (accessible via `result.deferred()`) and are **never** committed to a checkpoint.
- **Async & streaming:** `Defer` works in both sync and async collected maps and streams (`parallel_iter` / `async_parallel_iter`). In streaming mode, waiting deferred items are dropped on early stop (`max_errors`, `stop_on`, or breaking out of the loop), and with `ordered=True` a deferred item holds its place in the reorder buffer until it finishes or starves.

## Full Item Lifecycle

```
flowchart LR
    Src["Lazy Source"] --> Win["Admission Window"]
    Win --> Ckpt{"Checkpoint<br/>hit?"}
    Ckpt -- "Yes" --> Res["ParallelResult /<br/>on_result"]
    Ckpt -- "No" --> Brk{"KeyedBreaker<br/>open?"}
    Brk -- "Yes" --> Skip["Skipped"] --> Res
    Brk -- "No" --> Lim["Limiter /<br/>KeyedLimiter /<br/>Bulkhead"]
    Lim --> Run["Task(item)<br/>current_run()"]
    Run -- "raise Defer" --> Wait["Deferred Heap<br/>(0 attempts)"] --> Win
    Run -- "stop_on match" --> Abort["RunStatus.ABORTED"]
    Run -- "retryable error" --> Ret["Retry<br/>(429 pauses Limiter)"] --> Run
    Run -- "ok / final err" --> Commit["Checkpoint Commit"] --> Res
```
