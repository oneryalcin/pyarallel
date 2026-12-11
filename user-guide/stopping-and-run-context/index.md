# Stopping, Timeouts & Run Context

Long-running API jobs need clean exits: fatal errors should stop immediately, wall-clock budgets should bound runtime, `Ctrl-C` / `SIGTERM` should land in-flight work instead of corrupting state, and tasks should be able to observe whether the run is stopping.

## Which Stop Control Should I Use?

| Goal                                                   | Parameter / API                     | Resulting `RunStatus`                                   |
| ------------------------------------------------------ | ----------------------------------- | ------------------------------------------------------- |
| Hard wall-clock budget for the whole run               | `timeout=60.0`                      | `RunStatus.TIMED_OUT`                                   |
| Per-item deadline (async only)                         | `task_timeout=5.0`                  | Item fails with `TimeoutError`; run continues           |
| Stop after *N* item failures (dead API)                | `max_errors=10`                     | `RunStatus.ABORTED`                                     |
| Stop immediately on a fatal error (no retry)           | `stop_on=(AuthError,)` or predicate | `RunStatus.ABORTED` (`result.stop_error` set)           |
| External cancellation (`SIGTERM`, watchdog, UI button) | `stop=StopToken()`                  | `RunStatus.CANCELLED`                                   |
| Graceful `Ctrl-C` in CLI scripts                       | `interrupt="stop"` (sync collected) | `RunStatus.CANCELLED` on 1st Ctrl-C; raises on 2nd      |
| Let already-running items finish on stop               | `drain=30.0`                        | Same stop status, with finished in-flight results saved |
| Stop from inside a task or check stop state            | `current_run().stop()` / `.stopped` | `RunStatus.CANCELLED`                                   |

## Unified Stop State

Every early stop — `stop_on`, `max_errors`, `timeout`, `StopToken.stop()`, `interrupt="stop"`, and `current_run().stop()` — flips the **same unified stop state**:

- `current_run().stopped` becomes `True` immediately for every running task.
- If you passed a caller-owned `stop=token`, `token.stopped` is flipped too, so external monitors and in-flight helpers observe one consistent signal.

## Fatal Errors (`stop_on=`)

When a credential is revoked (`401`) or a schema mismatch makes every remaining item doomed, `stop_on=` aborts the run on the very first match without spending retry attempts:

```
from pyarallel import RunStatus, parallel_map

class AuthError(Exception):
    pass

result = parallel_map(
    call_api,
    items,
    workers=8,
    stop_on=(AuthError,),  # or a predicate: stop_on=lambda e: getattr(e, "status", 0) == 401
)

if result.status is RunStatus.ABORTED and result.stop_error is not None:
    print(f"Stopped immediately due to: {result.stop_error}")
```

- Works on sync and async maps, starmaps, streaming (`parallel_iter` / `async_parallel_iter`), and decorators.
- On collected maps, the triggering exception is available on `result.stop_error`, and unstarted items are marked `Aborted`.

## Cooperative Stop (`StopToken`), `interrupt="stop"`, and Bounded `drain=`

### `StopToken` for `SIGTERM` / Watchdogs

```
import signal
from pyarallel import RunStatus, StopToken, parallel_map

token = StopToken()
signal.signal(signal.SIGTERM, lambda *_: token.stop())

result = parallel_map(
    call_api,
    items,
    workers=8,
    checkpoint="run.ckpt",
    stop=token,
    drain=30.0,
)

if result.status is RunStatus.CANCELLED:
    print(f"Saved {len(result.ok_values())} completed items; rerun to resume.")
```

### Graceful `Ctrl-C` (`interrupt="stop"`)

For interactive CLI tools, `interrupt="stop"` installs a scoped `SIGINT` handler on the main thread (and restores the previous handler on exit):

- **First `Ctrl-C`:** stops admission, drains in-flight work up to `drain=` seconds, commits checkpoint rows, and returns `RunStatus.CANCELLED`.
- **Second `Ctrl-C`:** raises `KeyboardInterrupt` immediately.
- **Scope:** sync collected maps/starmaps on the main thread (off the main thread it falls back safely to `"raise"`; for `asyncio`, wire `loop.add_signal_handler` to `StopToken.stop()`).

```
from pyarallel import parallel_map

result = parallel_map(
    call_api,
    items,
    workers=8,
    checkpoint="run.ckpt",
    interrupt="stop",
    drain=15.0,
)
```

### Why `drain=` Matters

Without `drain=`:

- In **sync** runs, stopping returns immediately while already-running worker threads finish in the background — their outcomes cannot be recorded in `result` or `checkpoint=`.
- In **async** runs, stopping cancels in-flight tasks immediately.

With `drain=30.0` (sync *and* async collected maps/starmaps):

- Queued (not-yet-started) items are cancelled immediately.
- Already-running items get up to `30.0` seconds to finish so their real results land in `result` and `checkpoint=`.
- Items still running past the drain window are abandoned (sync) or cancelled (async) and marked with the stop outcome (`Cancelled` / `Aborted` / `TimeoutError`).

## Run Context (`current_run()`)

Inside any running task (thread executor, `sequential=True`, or `async_parallel_*`), `current_run()` returns a `RunContext` backed by a `contextvar` (outside a run, or inside process/interpreter workers, it returns `None`):

```
from pyarallel import Limiter, RateLimit, current_run, parallel_map

limiter = Limiter(RateLimit(60, "minute", burst=1))

def fetch_all_pages(user_id):
    ctx = current_run()
    pages = [fetch_page(user_id, page=1)]  # 1st token already paid at admission
    for page in range(2, 5):
        if ctx is not None and not ctx.wait():
            break  # wakes immediately on stop, even during a long Retry-After pause
        pages.append(fetch_page(user_id, page=page))
    return pages

result = parallel_map(fetch_all_pages, user_ids, workers=4, rate_limit=limiter)
```

`RunContext` exposes:

- `ctx.wait(timeout=None)` / `await ctx.wait_async(timeout=None)` — take one token from the run's limiter while waking immediately if the run stops (returning `False` on stop or timeout). Prefer these over `ctx.limiter.wait()` so long `Retry-After` pauses unblock at once on `Ctrl-C`, `stop_on=`, or `StopToken.stop()`.
- `ctx.limiter` — the active `Limiter` for the run (or `None` when no `Limiter` is active, or when using `KeyedLimiter` / `Bulkhead`). If you call `ctx.limiter.wait()` directly, re-check `ctx.stopped` afterward.
- `ctx.stopped` — `True` once any stop condition has fired.
- `ctx.stop_reason` — optional string passed to `ctx.stop(reason)`.
- `ctx.stop(reason=None)` — cooperatively stops the current run (and flips any caller `StopToken`).

## Timeouts & `RunStatus`

- **`timeout=30.0`** bounds total wall-clock time on `parallel_map`, `parallel_starmap`, `async_parallel_map`, and `async_parallel_starmap`. Expired runs return `RunStatus.TIMED_OUT`.
- **`task_timeout=5.0`** (async only — Python threads cannot be forcefully cancelled) bounds each individual item; timed-out items fail with `TimeoutError` while the rest of the run continues.
- **Honest results:** `result.ok` is `True` **only** when `result.status is RunStatus.COMPLETED` and zero items failed. `result.values()` raises `TimeoutError`, `Aborted`, or `Cancelled` on truncated runs and `ExceptionGroup` on item failures; use `result.ok_values()` to opt into partial results explicitly.
