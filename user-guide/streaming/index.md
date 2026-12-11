# Streaming, Windowed Admission & Executors

Every pyarallel engine — collected or streaming, sync or async — pulls lazily from its input through a **bounded admission window**. Generators and database cursors are never materialized into memory.

## The Bounded Admission Window (`window_size=`)

`window_size` (default `2 × workers` or `2 × concurrency`) caps how many items are in flight (plus reorder-buffered for `ordered=True`) at once. Deferred items (`Defer`) use a separate bounded cap (`max(window_size * 16, 64)`) so waiting deferrals never stall runnable items:

- **No batch barriers:** as soon as one item finishes, the next item is admitted immediately. A single slow straggler never stalls the items behind it.
- **Per-key lookahead (`KeyedLimiter`):** when using `KeyedLimiter`, the scheduler maintains a separate bounded per-key lookahead queue (up to `max(window_size * 64, 4096)` waiting items) so it can look past a rate-limited key and admit ready work for other keys without head-of-line blocking.
- **Bounded blast radius:** when `max_errors=`, `stop_on=`, `timeout=`, or `StopToken` stops a run, the source is never touched again.
- **Backpressure on async sources:** `async_parallel_map` and `async_parallel_iter` accept `AsyncIterable` directly (async DB cursors, paginated API generators), pulling one window ahead without draining the stream into a list.

## Constant-Memory Streaming (`parallel_iter` / `async_parallel_iter`)

```
import contextlib
from pyarallel import parallel_iter

with contextlib.closing(
    parallel_iter(transform, ten_million_rows, workers=8, window_size=500)
) as stream:
    for item in stream:
        if item.ok:
            sink.write(item.value)
        else:
            log_error(item.index, item.error)
```

- **Completion order (default):** items yield as fast as they finish.
- **Input order (`ordered=True`):** completed items wait in a bounded reorder buffer (`in_flight + buffered <= window_size` without keyed lookahead; with `KeyedLimiter` or `Defer`, ready items from the separate bounded waiting queues may re-admit so head-of-line order cannot deadlock).
- **Early exit:** wrap sync `parallel_iter(...)` in `with contextlib.closing(...) as stream:` (and async `async_parallel_iter(...)` in `async with contextlib.aclosing(...) as stream:`) whenever your loop may `break` early. Closing the generator promptly stops admission and cancels unstarted work instead of waiting for garbage collection.

## Live Callbacks & Application Keys (`on_result=`, `on_progress=`, `item_key=`)

- **`on_result=`** (collected maps): runs on the **driver thread** for every completed item (success or failure) with its full `ItemResult` (`.index`, `.key`, `.value`, `.error`, `.attempts`, `.duration`). Ideal for [readable parallel logs](https://oneryalcin.github.io/pyarallel/cookbook/readable-parallel-logs/index.md) and live progress bars without locks.
- **`on_progress=`** (collected and streaming): receives `(completed, total)` as items finish (`total` grows dynamically for unsized generators).
- **`item_key=`** (all APIs): attaches a `str | int | bytes` application identity to `ItemResult.key` without changing index ordering.

```
from pyarallel import parallel_map

def on_done(item):
    status = "OK" if item.ok else f"ERR: {item.error}"
    print(f"[{item.key}] {status} ({item.attempts} attempts, {item.duration:.2f}s)")

result = parallel_map(
    fetch_user,
    users,
    workers=8,
    item_key=lambda u: u["id"],
    on_result=on_done,
)
```

## CPU Executors (`process` & `interpreter`)

Sync APIs default to `executor="thread"` (best for I/O and free-threaded Python `3.13t`/`3.14t`). For CPU-bound workloads on standard GIL builds:

```
from pyarallel import parallel_map

def init_worker():
    load_heavy_model_once()

result = parallel_map(
    score_document,
    documents,
    workers=4,
    executor="process",
    worker_init=init_worker,       # runs once per worker, not per item
    max_tasks_per_worker=500,      # recycle workers to cap native memory growth
)
```

- **`executor="process"`:** requires picklable module-level functions and items.
- **`executor="interpreter"` (Python 3.14+):** runs in isolated sub-interpreters (PEP 734) inside one OS process without process-spawn overhead; requires named module-level functions in an importable module (not `__main__`).
- **Contextvars & thread-only policies:** caller `contextvars` propagate automatically to thread workers. `KeyedLimiter`, `Bulkhead`, `KeyedBreaker`, and `current_run()` are not available in `process` or `interpreter` workers.

## Decorators & Class Methods (`@parallel` / `@async_parallel`)

`@parallel` and `@async_parallel` implement Python's descriptor protocol, so they work cleanly on standalone functions, instance methods, and static methods while keeping ordinary calls untouched:

```
from pyarallel import RateLimit, parallel

class ApiClient:
    def __init__(self, base_url: str):
        self.base_url = base_url

    @parallel(workers=8, rate_limit=RateLimit(100, "minute"))
    def fetch(self, path: str) -> dict:
        return http_get(f"{self.base_url}/{path}")

client = ApiClient("https://api.example.com")
one = client.fetch("/users/1")          # ordinary call
many = client.fetch.map(["/u/1", "/u/2"])
```
