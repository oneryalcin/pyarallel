# Pyarallel

**One function. Many inputs. One external service pushing back.**

Pyarallel is the fan-out layer for Python API jobs that need more than a bare thread pool: shared rate limits (in-process or cross-process), coordinated `Retry-After` backoff, per-target circuit breaking, task deferral, crash-safe SQLite resume, graceful `Ctrl-C` draining, and an honest final status. Sync and async, **zero runtime dependencies**, Python 3.12+.

## Start in 1 Line, Graduate to Production

Begin with a drop-in parallel map:

```
from pyarallel import parallel_map

result = parallel_map(fetch, urls, workers=10)
values = result.values()  # input order; raises ExceptionGroup if any item failed
```

When the API starts pushing back, layer in the policies you need — **they coordinate automatically**:

```
import requests
from pyarallel import Limiter, RateLimit, Retry, parallel_map

limiter = Limiter(RateLimit(100, "minute"), adaptive=True)

def is_auth_error(exc: Exception) -> bool:
    resp = getattr(exc, "response", None)
    return resp is not None and resp.status_code in (401, 403)

result = parallel_map(
    fetch,
    urls,
    workers=10,
    rate_limit=limiter,                                    # shared budget across the pool
    retry=Retry.for_http(on=(requests.HTTPError,), attempts=5),  # 429 pauses the pool
    checkpoint="fetch.ckpt",                               # skip committed rows on restart
    checkpoint_version="fetch-v2",                         # fail closed if schema changes
    stop_on=is_auth_error,                                 # abort at once on 401/403
    max_errors=20,                                         # stop admitting after 20 failures
    interrupt="stop",                                      # 1st Ctrl-C stops cleanly
    drain=30.0,                                            # let in-flight calls finish
)

if result.ok:
    save_all(result.values())
else:
    save_partial(result.ok_values())  # explicit opt-in to partial results
```

## Why Pyarallel Instead of Hand-Rolled Glue?

| Production failure mode       | `ThreadPoolExecutor` / `asyncio.gather` + `tenacity`      | Pyarallel                                                                                                                                  |
| ----------------------------- | --------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| **429 `Retry-After`**         | One worker sleeps; the other 9 keep hammering the quota   | One 429 pauses the shared `Limiter` for the whole pool                                                                                     |
| **Unknown or shared quota**   | Fixed rate is too slow or causes 429 loops                | `Limiter(..., adaptive=True)` cuts pace on throttle and ramps back up automatically; `SqliteLimiterBackend` shares quotas across processes |
| **One bad host among 100**    | Slow/refusing host blocks healthy hosts or aborts the run | `KeyedLimiter` isolates per-key pacing; `KeyedBreaker` skips refusing targets (`Skipped`) without tripping `max_errors`                    |
| **Crash or `Ctrl-C` mid-run** | Progress lost or restarted from item 0                    | `checkpoint=` skips durable rows on rerun; `interrupt="stop"` + `drain=` lands in-flight work                                              |
| **Revoked credentials**       | Retries burn quota on every item                          | `stop_on=` aborts immediately without retry and records `result.stop_error`                                                                |
| **Partial failures**          | Truncated results silently look like complete results     | `RunStatus` distinguishes `COMPLETED`, `TIMED_OUT`, `ABORTED`, `CANCELLED`; `.values()` refuses partials                                   |

## How It Works at a Glance

```
flowchart LR
    In["Lazy Inputs"] --> Lim["Shared Rate Limiter"]
    Lim --> Run["Workers + Coordinated Retry"]
    Run -- "429 Retry-After" --> Lim
    Run --> Out["Checkpoint + ParallelResult"]
```

For the full item lifecycle (including `KeyedBreaker`, `KeyedLimiter`, `Defer`, and `current_run()`), see [Retries, Circuit Breakers & Deferral](https://oneryalcin.github.io/pyarallel/user-guide/retries-breakers-and-deferral/index.md).

## See the Claims Prove Themselves

Run the self-checking local resilience demo (~10s, zero credentials, zero external services):

```
python examples/resilience_demo.py
```

It spins up a local fake API, compares worker-local 429 sleeps against a coordinated pool pause, and `SIGKILL`s both a plain thread-pool control and a checkpointed child process to verify crash recovery. The same demo runs against the built wheel in CI.

Honest guarantees & boundaries

- **Checkpoints are at-least-once at the crash boundary:** durably committed rows are skipped on rerun, while calls accepted remotely but not yet committed locally when the process dies may replay. For non-idempotent mutations (like rotating secrets), pair checkpoints with remote idempotency keys.
- **Explicit scope:** pyarallel is deliberately *not* a task queue, DAG engine, or distributed cluster. It is for one common shape: apply one function to many inputs while an external service controls the pace.

## Choose Your Path

- **New here?** Start with the [Quick Start](https://oneryalcin.github.io/pyarallel/getting-started/quickstart/index.md) — paste-and-run in 5 seconds, then graduate to production policies.
- **Picking an API or policy?** Read [Which API & Policy Should I Use?](https://oneryalcin.github.io/pyarallel/getting-started/choosing-an-api/index.md) for side-by-side decision tables.
- **Deep dives by topic:**
- [Rate Limiting & Concurrency](https://oneryalcin.github.io/pyarallel/user-guide/rate-limiting-and-concurrency/index.md) — `RateLimit`, `Limiter`, adaptive pacing, `SqliteLimiterBackend`, `KeyedLimiter`, `Bulkhead`
- [Retries, Circuit Breakers & Deferral](https://oneryalcin.github.io/pyarallel/user-guide/retries-breakers-and-deferral/index.md) — `Retry.for_http`, `KeyedBreaker`, `Defer` / `Deferred` / `Starved`
- [Stopping, Timeouts & Run Context](https://oneryalcin.github.io/pyarallel/user-guide/stopping-and-run-context/index.md) — `max_errors`, `stop_on`, `StopToken`, `drain`, `interrupt="stop"`, `current_run()`
- [Checkpointing & Resume](https://oneryalcin.github.io/pyarallel/user-guide/checkpointing/index.md) — SQLite resume, `checkpoint_key`, `checkpoint_version`, `checkpoint_info`
- [Streaming & Executors](https://oneryalcin.github.io/pyarallel/user-guide/streaming/index.md) — `parallel_iter`, `async_parallel_iter`, `ordered=True`, `AsyncIterable`, process/interpreter pools
- [Testing](https://oneryalcin.github.io/pyarallel/user-guide/testing/index.md) — `sequential=True`, `FakeClock` & `Clock`
- **Building a real job?** Browse the [Cookbook](https://oneryalcin.github.io/pyarallel/cookbook/index.md) or copy [examples/07_production_api_job.py](https://github.com/oneryalcin/pyarallel/blob/main/examples/07_production_api_job.py).
- **Evaluating the fit?** Read the [honest comparison](https://oneryalcin.github.io/pyarallel/getting-started/comparison/index.md) (stdlib, `tenacity`, Prefect, Celery, Ray).
- **Looking up a signature?** Go to the [API Reference](https://oneryalcin.github.io/pyarallel/api-reference/core/index.md).

## License

[MIT + NO CLAUDE (MITNC-1.0)](https://github.com/oneryalcin/pyarallel/blob/main/LICENSE.md). The [original MIT notice](https://github.com/oneryalcin/pyarallel/blob/main/LICENSE-MIT.md) is retained for previously published MIT material.
