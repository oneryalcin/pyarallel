<div align="center">
  <h1>Pyarallel</h1>
</div>
<div align="center">
  <h3>The fan-out layer for rate-limited APIs — parallel map with coordinated pacing, retry, circuit breaking, resume, and graceful stop.</h3>
</div>
<div align="center">
  <a href="https://github.com/oneryalcin/pyarallel/actions/workflows/ci.yml?query=branch%3Amain"><img src="https://github.com/oneryalcin/pyarallel/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
  <a href="https://pypi.org/project/pyarallel/"><img src="https://img.shields.io/pypi/v/pyarallel" alt="PyPI"></a>
  <a href="https://pepy.tech/project/pyarallel"><img src="https://static.pepy.tech/badge/pyarallel/month" alt="PyPI downloads"></a>
  <a href="https://pypi.org/project/pyarallel/"><img src="https://img.shields.io/pypi/pyversions/pyarallel" alt="Python versions"></a>
  <a href="LICENSE.md"><img src="https://img.shields.io/badge/license-MITNC--1.0-blue" alt="MITNC-1.0"></a>
</div>

---

**One function. Many inputs. One external service pushing back.**

Fanning out over an API — LLM calls, embeddings, web scraping, SaaS syncs — always ends up as the same fragile pile of glue: a semaphore, `tenacity`, a token bucket, per-worker 429 retries that stampede the server, and a `"TODO: resume"` you never finish. **Pyarallel is that stack, already built, coordinated, and tested.** Not a DAG engine, not a task queue, not a distributed cluster — just `concurrent.futures` and `asyncio` with production policies and honest result handling built in.

**Zero runtime dependencies. Python 3.12+** — free-threaded `3.13t`/`3.14t` tested, sub-interpreter executor on `3.14`.

```bash
pip install pyarallel
```

### Sharing a quota across hosts

Install this checkout with `pip install '.[postgres]'`, provision the
[quota table](docs/user-guide/rate-limiting-and-concurrency.md#postgresql)
and set `QUOTA_DSN` in each process. This example admits one operation
per second across all participants using the same key.

```python
import os
import psycopg
from pyarallel import Limiter, PostgresLimiterBackend, RateLimit

def connect():
    return psycopg.connect(os.environ["QUOTA_DSN"], connect_timeout=5)

backend = PostgresLimiterBackend(connect, schema="quotas")
limiter = Limiter(RateLimit(1, "second"), backend=backend, key="api")
if limiter.wait(timeout=5):
    print("Slot granted")
```

For one active job at a time across machines, use
[`backend.hold` and fenced writes](docs/user-guide/rate-limiting-and-concurrency.md#exclusive-jobs-and-end-to-start-spacing).
Set `cooldown` for an additional delay after each operation. Keep network
pacing in the transport. The caller provisions and maintains the quota table.

## Start Simple, Add Policies When the API Pushes Back

Start with one copy-paste runnable call — a drop-in replacement for a thread pool:

```python
import time
from pyarallel import parallel_map

def fetch(item_id: int) -> str:
    time.sleep(0.05)
    return f"item-{item_id}"

result = parallel_map(fetch, range(10), workers=4)
print(result.values())  # ['item-0', ..., 'item-9'] in input order; raises ExceptionGroup if any failed
```

Need simple pacing? Pass a number (`rate_limit=10` for 10 calls/second). When calling a real HTTP API that pushes back with `429 Retry-After`, share one `Limiter` and pair it with `Retry.for_http()` so **one** 429 pauses the **whole pool**:

```python
import requests
from pyarallel import Limiter, RateLimit, Retry, parallel_map

def fetch_url(url: str) -> dict:
    r = requests.get(url, timeout=10)
    r.raise_for_status()
    return r.json()

limiter = Limiter(RateLimit(100, "minute"), adaptive=True)

result = parallel_map(
    fetch_url,
    urls,
    workers=10,
    rate_limit=limiter,
    retry=Retry.for_http(on=(requests.HTTPError,), attempts=4),
)
values = result.values()
```

Make it survive crashes, revoked credentials, dead APIs, and `Ctrl-C`:

```python
import requests
from pyarallel import Limiter, RateLimit, Retry, parallel_map

limiter = Limiter(RateLimit(100, "minute"), adaptive=True)

def is_auth_error(exc: Exception) -> bool:
    resp = getattr(exc, "response", None)
    return resp is not None and resp.status_code in (401, 403)

result = parallel_map(
    fetch_url,
    urls,
    workers=10,
    rate_limit=limiter,
    retry=Retry.for_http(on=(requests.HTTPError,), attempts=4),
    checkpoint="fetch.ckpt",            # committed rows skip on restart
    checkpoint_version="fetch-v1",      # refuses to mix old schema with new
    stop_on=is_auth_error,              # abort immediately on 401/403 (no retry)
    max_errors=20,                      # stop after 20 exhausted item failures (not 20,000)
    interrupt="stop",                   # 1st Ctrl-C drains cleanly; 2nd raises
    drain=30.0,                         # finish in-flight items up to 30s on stop
)

if result.ok:
    save_all(result.values())
else:
    save_partial(result.ok_values())    # explicit opt-in to partial results
```

Same contract for `asyncio` — swap `parallel_map` for `async_parallel_map` and `workers=` for `concurrency=`:

```python
import httpx
from pyarallel import Limiter, RateLimit, Retry, async_parallel_map

limiter = Limiter(RateLimit(100, "minute"), adaptive=True)

async with httpx.AsyncClient(timeout=10) as client:
    async def fetch_async(url):
        r = await client.get(url)
        r.raise_for_status()
        return r.json()

    result = await async_parallel_map(
        fetch_async, urls, concurrency=10, rate_limit=limiter,
        retry=Retry.for_http(on=(httpx.HTTPStatusError,)),
    )
```

## Why Not Just `ThreadPoolExecutor` / `asyncio.gather` + `tenacity`?

| What breaks in production | Hand-rolled pool + `tenacity` | Pyarallel |
|---|---|---|
| **429 `Retry-After`** | One worker sleeps; the other 9 keep hammering the API | One 429 pauses the shared `Limiter` for the entire pool |
| **Unknown or shared quota** | Hardcoded rate is either too slow or triggers 429 loops | `Limiter(..., adaptive=True)` cuts pace on throttle and ramps back up automatically; `SqliteLimiterBackend` shares quotas across processes |
| **Multi-host / per-key limits** | One slow domain stalls healthy domains (head-of-line blocking) | `KeyedLimiter` paces per key without blocking other keys; `KeyedBreaker` skips refusing targets without aborting the run |
| **Crash or `Ctrl-C` at 70%** | Work is lost or you restart from item 0 | SQLite `checkpoint=` skips durable rows on rerun; `interrupt="stop"` + `drain=` lands in-flight work cleanly |
| **Revoked key or dead API** | Retries burn quota for hours on 401s or 500s | `stop_on=` aborts immediately without retry; `max_errors=` stops new admission once the failure limit is reached |
| **Partial failures** | Easy to silently treat a truncated run as complete | `RunStatus` (`COMPLETED` / `TIMED_OUT` / `ABORTED` / `CANCELLED`); `.values()` refuses partials — `.ok_values()` is explicit |

## What's Inside

- **Rate & concurrency control** — shared token buckets, adaptive auto-backoff, cross-process SQLite/custom backends, per-key limiting, and reusable bulkheads → [Rate Limiting & Concurrency](https://oneryalcin.github.io/pyarallel/user-guide/rate-limiting-and-concurrency/)
- **Retries, circuit breakers & deferral** — HTTP `Retry-After` backoff, per-target circuit breaking, and non-failing task deferral → [Retries, Breakers & Deferral](https://oneryalcin.github.io/pyarallel/user-guide/retries-breakers-and-deferral/)
- **Crash resume, stop & run context** — SQLite checkpoints with version fences, fatal-error fast-abort, `Ctrl-C` draining, and in-task run context → [Stopping & Run Context](https://oneryalcin.github.io/pyarallel/user-guide/stopping-and-run-context/) · [Checkpointing](https://oneryalcin.github.io/pyarallel/user-guide/checkpointing/)
- **Streaming, async & CPU executors** — constant-memory lazy streaming, `AsyncIterable` sources, live callbacks, and process/sub-interpreter pools → [Streaming & Executors](https://oneryalcin.github.io/pyarallel/user-guide/streaming/)
- **Deterministic testing** — inline `sequential=True` debugging and millisecond virtual-time tests with `FakeClock` → [Testing](https://oneryalcin.github.io/pyarallel/user-guide/testing/)

## Other API Shapes

### Decorator

Keep normal calls normal; opt into fan-out with `.map()`, `.starmap()`, or `.stream()`:

```python
import requests
from pyarallel import RateLimit, parallel

@parallel(workers=8, rate_limit=RateLimit(100, "minute"))
def fetch(url):
    response = requests.get(url, timeout=10)
    response.raise_for_status()
    return response.json()

fetch("http://example.com")           # ordinary call — returns dict
fetch.map(urls)                       # parallel — returns ParallelResult
fetch.stream(urls, window_size=500)   # streaming — max 500 items in flight/buffered
```

`@async_parallel` mirrors the same interface for `async def` functions.

### Constant-Memory Streaming

For ETL, cursors, or datasets too large to hold in memory (`window_size` bounds lookahead memory independently of `workers`):

```python
from pyarallel import parallel_iter

def transform(row):
    return {"id": row["id"], "name": row["name"].strip().title()}

for item in parallel_iter(transform, ten_million_rows, workers=8, window_size=1000):
    if item.ok:
        db.save(item.value)
    else:
        log_error(item.index, item.error)
```

### Structured Error Handling

Failures are first-class data — inspect or log them before deciding whether to fail the job:

```python
from pyarallel import parallel_map

def send_email(msg):
    return smtp.send(msg["to"], msg["subject"], msg["body"])

result = parallel_map(send_email, messages)

if result.ok:
    values = result.values()           # all values in input order
else:
    for idx, exc in result.failures():
        log_error(idx, exc)            # log every failure first...
    result.raise_on_failure()          # ...then fail the job with an ExceptionGroup
```

## See It Prove Itself

Every core resilience claim — 429 handling, pool-wide pause vs. worker-local sleeps, rate-limit pacing, and `SIGKILL` resume — is verified locally in ~10 seconds with zero credentials and zero dependencies:

```bash
python examples/resilience_demo.py
```

A fake quota-enforcing API starts on localhost. First, a plain thread-pool control and a checkpointed pyarallel job are both **SIGKILLed at 40%**: the control restarts every item, while pyarallel skips every durable completion (and shows clearly that calls accepted remotely just before a hard kill may replay). Then worker-local `Retry-After` sleeps are compared with a shared pool pause, and a client-side `RateLimit` prevents throttling entirely.

## Documentation

- [**Quick Start**](https://oneryalcin.github.io/pyarallel/getting-started/quickstart/) — go from 1 line to a resilient production API job
- [**Which API & Policy Should I Use?**](https://oneryalcin.github.io/pyarallel/getting-started/choosing-an-api/) — decision tables for APIs, rate limiting, failure handling, and stopping
- [**User Guides**](https://oneryalcin.github.io/pyarallel/user-guide/rate-limiting-and-concurrency/) — focused guides for rate limiting, retries/breakers/deferral, stopping/draining/context, checkpointing, streaming, and testing
- [**Cookbook**](https://oneryalcin.github.io/pyarallel/cookbook/) — end-to-end recipes for LLMs, embeddings, web scraping, GitHub/Docker/secrets ops, readable logs, ETL, and CPU fan-out
- [**Production Template**](examples/07_production_api_job.py) — runnable single-file template with shared client, retry, resume, graceful stop, and explicit `RunStatus` handling
- [**API Reference**](https://oneryalcin.github.io/pyarallel/api-reference/core/) — complete signatures and parameter tables
- [**Comparison**](https://oneryalcin.github.io/pyarallel/getting-started/comparison/) — when to use pyarallel vs. stdlib, `tenacity`, Prefect, Celery, or Ray

## License

This version uses [MIT + NO CLAUDE (MITNC-1.0)](LICENSE.md).
The [original MIT notice](LICENSE-MIT.md) is retained for previously
published MIT material.
