# Which API & Policy Should I Use?

Pyarallel's surface is small — one decision tree covers all of it.

```
Is your function async (async def)?
│
├─ NO (sync) ──► Do you need results incrementally / constant memory?
│               ├─ NO  ──► parallel_map(fn, items)          ← start here
│               └─ YES ──► parallel_iter(fn, items)
│
└─ YES ───────► Do you need results incrementally / constant memory?
                ├─ NO  ──► async_parallel_map(fn, items)
                └─ YES ──► async_parallel_iter(fn, items)
```

*(If each item is a tuple of arguments to unpack as `fn(*args)`, use `parallel_starmap` or `async_parallel_starmap`.)*

One caveat on the starmap branch: the starmaps cover the common "unpack these tuples" case but don't take `checkpoint=`. If you need checkpoint/resume, wrap the call into a single-argument function and use `parallel_map`:

```
def process(pair: tuple[str, int]) -> dict:
    name, count = pair
    return upload(name, count)

result = parallel_map(process, pairs, checkpoint="run.ckpt")
```

## Collected vs streaming

|                                            | Collected                   | Streaming                         |
| ------------------------------------------ | --------------------------- | --------------------------------- |
| Sync function                              | `parallel_map`              | `parallel_iter`                   |
| Async function                             | `async_parallel_map`        | `async_parallel_iter`             |
| Returns                                    | `ParallelResult` at the end | `ItemResult`s as they finish      |
| Memory                                     | holds all results           | constant (windowed)               |
| Rate limit, retry, `max_errors`, `stop_on` | yes                         | yes                               |
| Checkpoint/resume                          | yes                         | no                                |
| Wall-clock `timeout=`                      | yes                         | no (use `task_timeout=` in async) |

Rule of thumb: **collect** when the job fits in memory and you want `RunStatus`, checkpointing, and one honest verdict at the end. **Stream** when results should be written out as they arrive, inputs are huge or unsized, or you want to react to failures mid-run.

```
# Collected: one verdict at the end
result = parallel_map(fetch, urls, workers=8)
if result.ok:
    save_all(result.values())

# Streaming: constant memory, act per item
for item in parallel_iter(fetch, urls, workers=8):
    if item.ok:
        sink.write(item.value)
```

## Functions vs the decorator

Same engine, different ergonomics. Use the **functions** when you're parallelizing someone else's callable at a call site. Use the **decorator** when you own the function and want its parallel defaults declared once, next to its definition:

```
@parallel(workers=8, rate_limit=10, retry=Retry(attempts=3))  # 10 req/s
def fetch(url: str) -> dict:
    ...

fetch("https://api.example.com/1")   # normal call — unchanged
fetch.map(urls)                      # parallel, with the defaults above
fetch.stream(urls)                   # streaming, same defaults
fetch.map(urls, workers=2)           # any call can override
```

`@async_parallel` is the same idea for `async def` functions.

## Which executor?

Only sync calls take `executor=`; async concurrency is tasks on your event loop, no pool involved.

|                      | Use for                 | Notes                                                                                                                                                      |
| -------------------- | ----------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `"thread"` (default) | I/O: HTTP, DBs, files   | Right for ~90% of uses. On free-threaded Python (3.13t/3.14t) threads also parallelize CPU work                                                            |
| `"process"`          | CPU-bound work          | Function + items must pickle, module-scope functions only; ~70ms+ startup per worker                                                                       |
| `"interpreter"`      | CPU-bound, Python 3.14+ | One OS process, GIL-free parallelism; ~50ms startup per worker on a standard build (~100ms free-threaded; machine-dependent); same module-scope constraint |

Numbers and methodology: [`benchmarks/`](https://github.com/oneryalcin/pyarallel/tree/main/benchmarks).

## Which Policy Do I Need?

### Traffic Shaping ([Rate Limiting & Concurrency](https://oneryalcin.github.io/pyarallel/user-guide/rate-limiting-and-concurrency/index.md))

| Need                                                     | Use                                                                |
| -------------------------------------------------------- | ------------------------------------------------------------------ |
| Simple RPS cap on one call                               | `rate_limit=10` (10 req/s) or `RateLimit(100, "minute", burst=20)` |
| Multiple calls share one API key                         | `Limiter(RateLimit(100, "minute"))`                                |
| Unknown or shared server quota                           | `Limiter(..., adaptive=True)`                                      |
| Multiple OS processes share one quota                    | `Limiter(..., backend=SqliteLimiterBackend("rate.db"), key="api")` |
| Many hosts/tenants — don't let one slow key block others | `KeyedLimiter(key=..., rate=..., max_in_flight=...)`               |
| Shared concurrency cap across operations (e.g., DB pool) | `Bulkhead(8)`                                                      |

### Failures, Refusals & Deferral ([Retries, Breakers & Deferral](https://oneryalcin.github.io/pyarallel/user-guide/retries-breakers-and-deferral/index.md))

| Need                                                        | Use                                                                       |
| ----------------------------------------------------------- | ------------------------------------------------------------------------- |
| Transient 429/503/502/network errors                        | `Retry.for_http(on=(...,))` (also pauses shared `Limiter`)                |
| One target keeps refusing (403/WAF) while others are fine   | `KeyedBreaker(key=..., trip_on=..., threshold=3, within=60, cooldown=30)` |
| Item isn't ready yet — wait without burning retry attempts  | `raise Defer(until=..., reason=...)`                                      |
| Fatal error (401 revoked key) — abort immediately, no retry | `stop_on=(AuthError,)` or `stop_on=lambda exc: ...`                       |
| Dead API — bound blast radius to *N* failures               | `max_errors=10`                                                           |

### Stopping & Resuming ([Stopping & Run Context](https://oneryalcin.github.io/pyarallel/user-guide/stopping-and-run-context/index.md) · [Checkpointing](https://oneryalcin.github.io/pyarallel/user-guide/checkpointing/index.md))

| Need                                                              | Use                                                                                     |
| ----------------------------------------------------------------- | --------------------------------------------------------------------------------------- |
| Resume after crash or `Ctrl-C`                                    | `checkpoint="run.ckpt"` (optional: `checkpoint_key=...`, `checkpoint_version=...`)      |
| Graceful `Ctrl-C` in a CLI script                                 | `interrupt="stop"` + `drain=30.0`                                                       |
| External stop (`SIGTERM`, watchdog)                               | `stop=StopToken()` + `drain=30.0`                                                       |
| Paginated / multi-request items or cooperative exit inside a task | `current_run().limiter.wait()` (or `await ...wait_async()`) and `current_run().stopped` |

## When you don't need pyarallel at all

No rate limit, no retry, no resume, no partial-failure story — just "run this 20 times concurrently"? The standard library is enough:

```
from concurrent.futures import ThreadPoolExecutor

with ThreadPoolExecutor(max_workers=8) as pool:
    results = list(pool.map(fetch, urls))
```

Pyarallel earns its place when the service pushes back — quotas, 429s, flaky calls, jobs long enough to crash. The [comparison page](https://oneryalcin.github.io/pyarallel/getting-started/comparison/index.md) draws the full map, including when you want Prefect, Ray, or Celery instead.
