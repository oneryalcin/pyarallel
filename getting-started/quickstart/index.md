# Quick Start

Install pyarallel (Python 3.12+, zero runtime dependencies):

```
pip install pyarallel
```

This page starts with a 5-second runnable example, then adds the production policies you actually need when calling real APIs. For the full decision map, see [Which API & Policy Should I Use?](https://oneryalcin.github.io/pyarallel/getting-started/choosing-an-api/index.md).

## 1. Run Your First Parallel Map (Copy-Paste Runnable)

```
import time
from pyarallel import parallel_map

def fetch_item(item_id: int) -> str:
    time.sleep(0.05)  # simulate I/O latency
    return f"item-{item_id}"

result = parallel_map(fetch_item, range(10), workers=4)
print(result.values())  # ['item-0', 'item-1', ..., 'item-9'] in input order
```

`parallel_map` accepts **any iterable** — lists, generators, ranges, sets — and consumes it lazily without materializing it into memory first.

## 2. Add Pacing, Retry, and Resume (Step by Step)

For a quick pace cap, pass a plain number (`rate_limit=10` for 10 calls/second):

```
from pyarallel import parallel_map

result = parallel_map(fetch_item, range(50), workers=4, rate_limit=10)
```

When calling a real HTTP API (using whichever HTTP client you already have, such as `requests` or `httpx` — neither is required by pyarallel), share one `Limiter` per API key and pair it with `Retry.for_http()`. When any worker receives `429 Retry-After` (numeric seconds or HTTP-date), the shared limiter pauses the **entire pool** so workers don't stampede the quota:

```
import requests  # optional — bring your own HTTP client
from pyarallel import Limiter, RateLimit, Retry, parallel_map

def call_api(item_id: int) -> dict:
    r = requests.get(f"https://api.example.com/items/{item_id}", timeout=10)
    r.raise_for_status()
    return r.json()

limiter = Limiter(RateLimit(100, "minute"))

result = parallel_map(
    call_api,
    range(500),
    workers=10,
    rate_limit=limiter,
    retry=Retry.for_http(on=(requests.HTTPError,), attempts=4),
    checkpoint="api-job.ckpt",
    checkpoint_version="request-shape-v1",
    max_errors=20,
)
```

Rerun the same call after a crash: committed items load from the checkpoint. Bump `checkpoint_version` when the request, model, prompt, or output contract changes. See [Rate Limiting & Concurrency](https://oneryalcin.github.io/pyarallel/user-guide/rate-limiting-and-concurrency/index.md) and [Checkpointing & Resume](https://oneryalcin.github.io/pyarallel/user-guide/checkpointing/index.md).

## 3. Handle Results & Partial Failures Honestly

`ParallelResult` never hides failures or truncated runs:

- `result.status` is a `RunStatus`: `COMPLETED`, `TIMED_OUT`, `ABORTED`, or `CANCELLED`.
- `result.values()` returns all values in input order when `result.ok` is `True`, and raises `TimeoutError` / `Aborted` / `Cancelled` on truncated runs or `ExceptionGroup` on item failures.
- `result.ok_values()` is your explicit opt-in to partial results.

```
from pyarallel import parallel_map

def process(x: int) -> int:
    if x == 3:
        raise ValueError("bad input")
    return x * 10

result = parallel_map(process, range(5), workers=4)

if result.ok:
    values = result.values()
else:
    print(f"status={result.status.value}, ok={len(result.ok_values())}, failed={len(result.failures())}")
    for idx, exc in result.failures():
        print(f"  Item {idx}: {exc}")
    # Or fail loudly with all errors at once:
    # result.raise_on_failure()  # ExceptionGroup
```

## 4. Optional: The `@parallel` Decorator

When you own a function and want its parallel defaults declared next to it, use `@parallel`. Ordinary calls stay untouched — `.map()` and `.stream()` opt into parallelism:

```
import requests
from pyarallel import parallel

@parallel(workers=4)
def fetch(url: str) -> dict:
    response = requests.get(url, timeout=30)
    response.raise_for_status()
    return response.json()

# Ordinary call — returns dict
one = fetch("https://api.example.com/1")

# Parallel call — returns ParallelResult
results = fetch.map(["https://api.example.com/1", "https://api.example.com/2"])

# Override defaults per call (rate_limit=100 means 100 req/s)
fast = fetch.map(["https://api.example.com/1"], workers=16, rate_limit=100)
```

Works on instance and static methods too, and `@async_parallel` mirrors the same pattern for `async def` functions.

## 5. Async Uses the Exact Same Policies

```
import httpx
from pyarallel import Retry, async_parallel_map

async def run(urls: list[str]) -> list[dict]:
    async with httpx.AsyncClient(timeout=30) as client:
        async def fetch(url: str) -> dict:
            response = await client.get(url)
            response.raise_for_status()
            return response.json()

        result = await async_parallel_map(
            fetch,
            urls,
            concurrency=10,
            retry=Retry.for_http(on=(httpx.HTTPStatusError,)),
        )
        return result.values()
```

Create one client outside the item function so tasks reuse its connection pool.

## Next Steps

- [Which API & Policy Should I Use?](https://oneryalcin.github.io/pyarallel/getting-started/choosing-an-api/index.md) — decision tables for APIs, limiters, retries, breakers, and stop controls
- [Production API Job](https://github.com/oneryalcin/pyarallel/blob/main/examples/07_production_api_job.py) — runnable end-to-end template
- [Rate Limiting & Concurrency](https://oneryalcin.github.io/pyarallel/user-guide/rate-limiting-and-concurrency/index.md) — shared quotas, adaptive pacing, SQLite backend, `KeyedLimiter`, `Bulkhead`
- [Retries, Circuit Breakers & Deferral](https://oneryalcin.github.io/pyarallel/user-guide/retries-breakers-and-deferral/index.md) — `Retry.for_http`, `KeyedBreaker`, `Defer`
- [Stopping, Timeouts & Run Context](https://oneryalcin.github.io/pyarallel/user-guide/stopping-and-run-context/index.md) — `stop_on`, `StopToken`, `drain`, `interrupt="stop"`, `current_run()`
- [Checkpointing & Resume](https://oneryalcin.github.io/pyarallel/user-guide/checkpointing/index.md) — SQLite resume, keys, versioning, and crash boundaries
- [Testing](https://oneryalcin.github.io/pyarallel/user-guide/testing/index.md) — `sequential=True` and deterministic `FakeClock` tests
- [API Reference](https://oneryalcin.github.io/pyarallel/api-reference/core/index.md) — full parameter docs
