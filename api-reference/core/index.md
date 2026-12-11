# Core API (Sync)

All sync entry points share the same bounded-window engine, policy primitives, and structured result contract.

______________________________________________________________________

## `parallel_map`

```
def parallel_map[T, R](
    fn: Callable[[T], R],
    items: Iterable[T],
    *,
    workers: int | None = None,
    executor: Literal["thread", "process", "interpreter"] | Executor = "thread",
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None = None,
    timeout: float | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    on_result: Callable[[ItemResult[R]], None] | None = None,
    window_size: int | None = None,
    retry: Retry | None = None,
    item_key: Callable[[T], str | int | bytes] | None = None,
    checkpoint: str | Path | CheckpointBackend | None = None,
    checkpoint_key: Callable[[T], str | int | bytes] | None = None,
    checkpoint_version: str | int | bytes | tuple[str | int | bytes, ...] | None = None,
    max_errors: int | None = None,
    stop_on: tuple[type[Exception], ...] | Callable[[Exception], bool] | None = None,
    stop: StopToken | None = None,
    drain: float | None = None,
    interrupt: Literal["raise", "stop"] = "raise",
    breaker: KeyedBreaker | None = None,
    clock: Clock | None = None,
    max_deferrals: int = 12,
    sequential: bool = False,
    worker_init: Callable[[], None] | None = None,
    max_tasks_per_worker: int | None = None,
) -> ParallelResult[R]
```

Apply `fn` to each element of `items` in parallel and return a `ParallelResult[R]` preserving input order.

### Parameters

| Parameter              | Type                                                                 | Default                | Description                                                                                                                                                                                                                                                                                                                               |
| ---------------------- | -------------------------------------------------------------------- | ---------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `fn`                   | `Callable[[T], R]`                                                   | —                      | Function to apply to each item                                                                                                                                                                                                                                                                                                            |
| `items`                | `Iterable[T]`                                                        | —                      | Input iterable (consumed lazily through the admission window)                                                                                                                                                                                                                                                                             |
| `workers`              | `int \| None`                                                        | `None`                 | Pool size (`min(32, cpu_count + 4)` for `"thread"` and `"interpreter"`; `cpu_count` for `"process"`)                                                                                                                                                                                                                                      |
| `executor`             | `"thread" \| "process" \| "interpreter" \| Executor`                 | `"thread"`             | Execution backend (`"interpreter"` requires Python 3.14+), or a caller-owned `concurrent.futures.Executor` (borrowed — not shut down by Pyarallel; incompatible with `workers=`, `worker_init=`, `max_tasks_per_worker=`)                                                                                                                 |
| `rate_limit`           | `Limiter \| KeyedLimiter \| RateLimit \| float \| None`              | `None`                 | Requests/second, `RateLimit`, shared `Limiter`, per-key `KeyedLimiter`, or `Bulkhead`                                                                                                                                                                                                                                                     |
| `timeout`              | `float \| None`                                                      | `None`                 | Total wall-clock budget in seconds; sets `RunStatus.TIMED_OUT` on expiry                                                                                                                                                                                                                                                                  |
| `on_progress`          | `Callable[[int, int], None] \| None`                                 | `None`                 | Called on the driver thread with `(completed, total)`                                                                                                                                                                                                                                                                                     |
| `on_result`            | `Callable[[ItemResult[R]], None] \| None`                            | `None`                 | Called on the driver thread with each `ItemResult` as it completes (see [readable logs](https://oneryalcin.github.io/pyarallel/cookbook/readable-parallel-logs/index.md))                                                                                                                                                                 |
| `window_size`          | `int \| None`                                                        | `None` (`2 * workers`) | Maximum unresolved items admitted from `items` at once                                                                                                                                                                                                                                                                                    |
| `retry`                | `Retry \| None`                                                      | `None`                 | Per-item retry policy (see [`Retry`](#retry))                                                                                                                                                                                                                                                                                             |
| `item_key`             | `Callable[[T], str \| int \| bytes] \| None`                         | `None`                 | Application identity attached to `ItemResult.key` (defaults to `checkpoint_key` when omitted)                                                                                                                                                                                                                                             |
| `checkpoint`           | `str \| Path \| CheckpointBackend \| None`                           | `None`                 | SQLite checkpoint path or custom [`CheckpointBackend`](https://oneryalcin.github.io/pyarallel/api-reference/control-and-testing/#checkpointbackend-checkpoint_info-checkpointinfo) for resumable runs (**SQLite contains pickle — treat like code**; [details](https://oneryalcin.github.io/pyarallel/user-guide/checkpointing/index.md)) |
| `checkpoint_key`       | `Callable[[T], str \| int \| bytes] \| None`                         | `None`                 | Stable item identity for checkpoint rows (requires `checkpoint=`)                                                                                                                                                                                                                                                                         |
| `checkpoint_version`   | `str \| int \| bytes \| tuple[...] \| None`                          | `None`                 | Semantic version fence; mismatches raise `CheckpointError` (requires `checkpoint=`)                                                                                                                                                                                                                                                       |
| `max_errors`           | `int \| None`                                                        | `None`                 | Abort run as `RunStatus.ABORTED` after this many exhausted item failures                                                                                                                                                                                                                                                                  |
| `stop_on`              | `tuple[type[Exception], ...] \| Callable[[Exception], bool] \| None` | `None`                 | Fatal-error filter; bypasses `Retry`, aborts as `RunStatus.ABORTED`, sets `result.stop_error`                                                                                                                                                                                                                                             |
| `stop`                 | `StopToken \| None`                                                  | `None`                 | Cooperative cancel token; flipped by external `.stop()` *and* by any early stop of this run                                                                                                                                                                                                                                               |
| `drain`                | `float \| None`                                                      | `None`                 | Bounded seconds to let already-running items finish and commit when stopping                                                                                                                                                                                                                                                              |
| `interrupt`            | `"raise" \| "stop"`                                                  | `"raise"`              | `"stop"` installs a scoped main-thread `SIGINT` handler (1st Ctrl-C stops/drains; 2nd raises)                                                                                                                                                                                                                                             |
| `breaker`              | `KeyedBreaker \| None`                                               | `None`                 | Per-target circuit breaker (`executor="thread"` or `sequential=True` only)                                                                                                                                                                                                                                                                |
| `clock`                | `Clock \| None`                                                      | `None`                 | Custom clock (e.g. `FakeClock`) for deterministic virtual-time tests                                                                                                                                                                                                                                                                      |
| `max_deferrals`        | `int`                                                                | `12`                   | Max times an item may `raise Defer(...)` before failing with `Starved`                                                                                                                                                                                                                                                                    |
| `sequential`           | `bool`                                                               | `False`                | Run inline in the calling thread for debugging (no pool, real tracebacks, working breakpoints)                                                                                                                                                                                                                                            |
| `worker_init`          | `Callable[[], None] \| None`                                         | `None`                 | Initializer called once per worker before taking tasks                                                                                                                                                                                                                                                                                    |
| `max_tasks_per_worker` | `int \| None`                                                        | `None`                 | Recycle process workers after this many tasks (`executor="process"` only)                                                                                                                                                                                                                                                                 |

______________________________________________________________________

## `parallel_starmap`

```
def parallel_starmap[R](
    fn: Callable[..., R],
    items: Iterable[tuple[Any, ...]],
    *,
    workers: int | None = None,
    executor: Literal["thread", "process", "interpreter"] | Executor = "thread",
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None = None,
    timeout: float | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    on_result: Callable[[ItemResult[R]], None] | None = None,
    window_size: int | None = None,
    retry: Retry | None = None,
    item_key: Callable[[tuple[Any, ...]], str | int | bytes] | None = None,
    max_errors: int | None = None,
    stop_on: tuple[type[Exception], ...] | Callable[[Exception], bool] | None = None,
    stop: StopToken | None = None,
    drain: float | None = None,
    interrupt: Literal["raise", "stop"] = "raise",
    breaker: KeyedBreaker | None = None,
    clock: Clock | None = None,
    max_deferrals: int = 12,
    sequential: bool = False,
    worker_init: Callable[[], None] | None = None,
    max_tasks_per_worker: int | None = None,
) -> ParallelResult[R]
```

Like `parallel_map`, unpacking each tuple in `items` as `fn(*args)`. Does not accept `checkpoint*` (for resumable runs, wrap `fn` to accept a single argument and call `parallel_map`).

______________________________________________________________________

## `parallel_iter`

```
def parallel_iter[T, R](
    fn: Callable[[T], R],
    items: Iterable[T],
    *,
    workers: int | None = None,
    executor: Literal["thread", "process", "interpreter"] | Executor = "thread",
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None = None,
    window_size: int | None = None,
    retry: Retry | None = None,
    item_key: Callable[[T], str | int | bytes] | None = None,
    ordered: bool = False,
    on_progress: Callable[[int, int], None] | None = None,
    max_errors: int | None = None,
    stop_on: tuple[type[Exception], ...] | Callable[[Exception], bool] | None = None,
    stop: StopToken | None = None,
    clock: Clock | None = None,
    max_deferrals: int = 12,
    sequential: bool = False,
    worker_init: Callable[[], None] | None = None,
    max_tasks_per_worker: int | None = None,
) -> Iterator[ItemResult[R]]
```

Stream `ItemResult[R]` values in completion order (or input order with `ordered=True`) at constant memory.

______________________________________________________________________

## `@parallel`

```
def parallel(
    fn: Callable[..., Any] | None = None,
    *,
    workers: int | None = None,
    executor: Literal["thread", "process", "interpreter"] | Executor = "thread",
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None = None,
    retry: Retry | None = None,
    timeout: float | None = None,
    drain: float | None = None,
    interrupt: Literal["raise", "stop"] = "raise",
    breaker: KeyedBreaker | None = None,
    clock: Clock | None = None,
    max_deferrals: int = 12,
    window_size: int | None = None,
    max_errors: int | None = None,
    stop_on: tuple[type[Exception], ...] | Callable[[Exception], bool] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    on_result: Callable[[ItemResult[Any]], None] | None = None,
)
```

Decorate a function or method to attach `.map(items, **overrides)`, `.starmap(items, **overrides)`, and `.stream(items, **overrides)` while leaving ordinary calls (`fn(x)`) unchanged.

______________________________________________________________________

## `ParallelResult`

Returned by `parallel_map`, `parallel_starmap`, `async_parallel_map`, and `async_parallel_starmap`.

| Member                | Type                          | Description                                                                                                                                                          |
| --------------------- | ----------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `.ok`                 | `bool`                        | `True` only when `status is RunStatus.COMPLETED` and zero items failed                                                                                               |
| `.status`             | `RunStatus`                   | Terminal run status: `COMPLETED`, `TIMED_OUT`, `ABORTED`, or `CANCELLED`                                                                                             |
| `.complete`           | `bool`                        | `True` iff `status is RunStatus.COMPLETED` (even if some items failed)                                                                                               |
| `.timed_out`          | `bool`                        | `True` iff `status is RunStatus.TIMED_OUT`                                                                                                                           |
| `.aborted`            | `bool`                        | `True` iff `status is RunStatus.ABORTED`                                                                                                                             |
| `.stop_error`         | `Exception \| None`           | Triggering exception when aborted by `stop_on=`; otherwise `None`                                                                                                    |
| `.values()`           | `list[R]`                     | All values in input order; raises `TimeoutError` / `Aborted` / `Cancelled` on truncation, or `ExceptionGroup` if any item failed                                     |
| `.ok_values()`        | `list[R]`                     | Explicit opt-in to partial results: values of succeeded items in input order                                                                                         |
| `.successes()`        | `list[tuple[int, R]]`         | `(index, value)` pairs for succeeded items                                                                                                                           |
| `.failures()`         | `list[tuple[int, Exception]]` | `(index, error)` pairs for all non-ok items                                                                                                                          |
| `.deferred()`         | `list[tuple[int, Deferred]]`  | `(index, Deferred)` pairs for items still deferred when the run ended                                                                                                |
| `.skipped()`          | `list[tuple[int, Skipped]]`   | `(index, Skipped)` pairs for items skipped by an open `KeyedBreaker`                                                                                                 |
| `.item_results()`     | `list[ItemResult[R]]`         | Full `ItemResult` receipts (including `key`, `attempts`, `duration`)                                                                                                 |
| `.raise_on_failure()` | `None`                        | Raises `ExceptionGroup` if `.failures()` is non-empty (does not raise on a truncated unsized run with zero failed items — use `.values()` to fail on any truncation) |

______________________________________________________________________

## `ItemResult`

| Attribute   | Type                          | Description                                                                                                                                      |
| ----------- | ----------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| `.index`    | `int`                         | 0-based position in the input iterable                                                                                                           |
| `.ok`       | `bool`                        | `True` if the item succeeded                                                                                                                     |
| `.value`    | `R \| None`                   | Result value (`None` if not `.ok`; check `.ok` or `.error` first)                                                                                |
| `.error`    | `Exception \| None`           | Exception if failed, else `None`                                                                                                                 |
| `.attempts` | `int`                         | Number of attempts executed (`0` for checkpoint hits, skipped, or never-retried deferred/starved items; cumulative across `Defer` re-admissions) |
| `.duration` | `float`                       | Wall/clock seconds spent executing the item                                                                                                      |
| `.key`      | `str \| int \| bytes \| None` | Application key from `item_key=` (or `checkpoint_key=`)                                                                                          |

______________________________________________________________________

## `RunStatus` & Outcome Exceptions

- **`RunStatus`** (`Enum`): `COMPLETED`, `TIMED_OUT`, `ABORTED`, `CANCELLED`.
- **`Aborted(RuntimeError)`**: marks unstarted items when a run stops via `max_errors=` or `stop_on=`.
- **`Cancelled(RuntimeError)`**: marks unstarted items when a run stops via `StopToken`, `interrupt="stop"`, or `current_run().stop()`.
- **`Skipped(RuntimeError)`**: marks items skipped because their key's `KeyedBreaker` circuit is open (`.key` attribute).
- **`CheckpointError(RuntimeError)`**: raised on checkpoint identity/version mismatch, duplicate `checkpoint_key`, or unpicklable values.
- **`Defer` / `Deferred` / `Starved`**: see [Control, Context & Testing](https://oneryalcin.github.io/pyarallel/api-reference/control-and-testing/#defer-deferred-starved).

______________________________________________________________________

## `Retry`

```
@dataclass(frozen=True)
class Retry:
    attempts: int = 3
    backoff: float = 1.0
    max_delay: float = 60.0
    jitter: bool = True
    on: tuple[type[Exception], ...] | None = None
    retry_if: Callable[[Exception], bool] | None = None
    wait_from: Callable[[Exception], float | None] | None = None
    throttle_if: Callable[[Exception], bool] | None = None
    max_server_wait: float | None = 600.0
    clock: Clock | None = None
```

| Parameter         | Default | Description                                                                                                                                                                            |
| ----------------- | ------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `attempts`        | `3`     | Total attempts including the initial try (`>= 1`)                                                                                                                                      |
| `backoff`         | `1.0`   | Base exponential delay in seconds (`backoff * 2**(attempt-1)`)                                                                                                                         |
| `max_delay`       | `60.0`  | Upper bound on exponential backoff delay                                                                                                                                               |
| `jitter`          | `True`  | ±50% multiplicative jitter (`0.5×` to `1.5×`) on computed backoff delays                                                                                                               |
| `on`              | `None`  | Tuple of exception types to retry (`None` retries any `Exception`)                                                                                                                     |
| `retry_if`        | `None`  | Additional predicate `fn(exc) -> bool`                                                                                                                                                 |
| `wait_from`       | `None`  | Extract server-requested wait in seconds; pauses the shared `Limiter` / `KeyedLimiter`                                                                                                 |
| `throttle_if`     | `None`  | Predicate marking an error as a throttle signal for `Limiter(..., adaptive=True)`                                                                                                      |
| `max_server_wait` | `600.0` | Maximum server-mandated wait a worker will block for (`None` for uncapped); longer waits still pause the shared limiter for the full duration and fail the item without retrying early |
| `clock`           | `None`  | Custom `Clock` (e.g. `FakeClock`) for virtual-time backoff                                                                                                                             |

### `Retry.for_http`

```
Retry.for_http(
    *,
    on: tuple[type[Exception], ...],
    statuses: set[int] | frozenset[int] = frozenset({429, 503}),
    response: Callable[[Exception], Any] | None = None,
    attempts: int = 3,
    backoff: float = 1.0,
    max_delay: float = 60.0,
    jitter: bool = True,
    max_server_wait: float | None = 600.0,
    clock: Clock | None = None,
) -> Retry
```

Prewired HTTP retry preset: retries `statuses` (default `{429, 503}`), parses numeric and HTTP-date `Retry-After` headers (pausing the shared limiter), and marks `429`/`503` as throttle signals for `adaptive=True` limiters without importing any HTTP client library.
