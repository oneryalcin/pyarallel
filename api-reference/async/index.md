# Async API

The async API mirrors the sync API with `concurrency=` in place of `workers=`, `task_timeout=` for per-item cancellation, and native `AsyncIterable` source support with backpressure.

______________________________________________________________________

## `async_parallel_map`

```
async def async_parallel_map[T, R](
    fn: Callable[[T], Awaitable[R]],
    items: Iterable[T] | AsyncIterable[T],
    *,
    concurrency: int = 4,
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None = None,
    timeout: float | None = None,
    task_timeout: float | None = None,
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
    breaker: KeyedBreaker | None = None,
    clock: Clock | None = None,
    max_deferrals: int = 12,
) -> ParallelResult[R]
```

### Parameters

| Parameter            | Type                                                                 | Default                    | Description                                                                                                                                                                                                                                                                                                                      |
| -------------------- | -------------------------------------------------------------------- | -------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `fn`                 | `Callable[[T], Awaitable[R]]`                                        | —                          | Async function to apply to each item                                                                                                                                                                                                                                                                                             |
| `items`              | `Iterable[T] \| AsyncIterable[T]`                                    | —                          | Sync or async input iterable (consumed lazily with backpressure)                                                                                                                                                                                                                                                                 |
| `concurrency`        | `int`                                                                | `4`                        | Maximum concurrent coroutines inside the admission window                                                                                                                                                                                                                                                                        |
| `rate_limit`         | `Limiter \| KeyedLimiter \| RateLimit \| float \| None`              | `None`                     | Requests/second, `RateLimit`, shared `Limiter`, `KeyedLimiter`, or `Bulkhead`                                                                                                                                                                                                                                                    |
| `timeout`            | `float \| None`                                                      | `None`                     | Total wall-clock budget in seconds; sets `RunStatus.TIMED_OUT` on expiry                                                                                                                                                                                                                                                         |
| `task_timeout`       | `float \| None`                                                      | `None`                     | Per-task timeout in seconds; timed-out tasks cancel and fail with `TimeoutError`                                                                                                                                                                                                                                                 |
| `on_progress`        | `Callable[[int, int], None] \| None`                                 | `None`                     | Sync callback invoked on the event-loop thread with `(completed, total)`                                                                                                                                                                                                                                                         |
| `on_result`          | `Callable[[ItemResult[R]], None] \| None`                            | `None`                     | Sync callback invoked on the event-loop thread for each completed `ItemResult`                                                                                                                                                                                                                                                   |
| `window_size`        | `int \| None`                                                        | `None` (`2 * concurrency`) | Maximum unresolved items admitted from `items` at once                                                                                                                                                                                                                                                                           |
| `retry`              | `Retry \| None`                                                      | `None`                     | Per-item retry policy (see [`Retry`](https://oneryalcin.github.io/pyarallel/api-reference/core/#retry))                                                                                                                                                                                                                          |
| `item_key`           | `Callable[[T], str \| int \| bytes] \| None`                         | `None`                     | Application identity attached to `ItemResult.key`                                                                                                                                                                                                                                                                                |
| `checkpoint`         | `str \| Path \| CheckpointBackend \| None`                           | `None`                     | SQLite checkpoint path or custom [`CheckpointBackend`](https://oneryalcin.github.io/pyarallel/api-reference/control-and-testing/#checkpointbackend-checkpoint_info-checkpointinfo) (**SQLite contains pickle — treat like code**; see [Checkpointing](https://oneryalcin.github.io/pyarallel/user-guide/checkpointing/index.md)) |
| `checkpoint_key`     | `Callable[[T], str \| int \| bytes] \| None`                         | `None`                     | Stable item identity for checkpoint rows (requires `checkpoint=`)                                                                                                                                                                                                                                                                |
| `checkpoint_version` | `str \| int \| bytes \| tuple[...] \| None`                          | `None`                     | Semantic version fence (requires `checkpoint=`)                                                                                                                                                                                                                                                                                  |
| `max_errors`         | `int \| None`                                                        | `None`                     | Abort run as `RunStatus.ABORTED` after this many exhausted item failures                                                                                                                                                                                                                                                         |
| `stop_on`            | `tuple[type[Exception], ...] \| Callable[[Exception], bool] \| None` | `None`                     | Fatal-error filter; bypasses `Retry`, aborts as `RunStatus.ABORTED`, sets `result.stop_error`                                                                                                                                                                                                                                    |
| `stop`               | `StopToken \| None`                                                  | `None`                     | Cooperative cancel token (wakes the event loop immediately from any thread)                                                                                                                                                                                                                                                      |
| `drain`              | `float \| None`                                                      | `None`                     | Bounded seconds to let already-running tasks finish on stop before cancelling                                                                                                                                                                                                                                                    |
| `breaker`            | `KeyedBreaker \| None`                                               | `None`                     | Per-target circuit breaker                                                                                                                                                                                                                                                                                                       |
| `clock`              | `Clock \| None`                                                      | `None`                     | Custom clock (e.g. `FakeClock`) for virtual-time tests                                                                                                                                                                                                                                                                           |
| `max_deferrals`      | `int`                                                                | `12`                       | Max times an item may `raise Defer(...)` before failing with `Starved`                                                                                                                                                                                                                                                           |

______________________________________________________________________

## `async_parallel_starmap`

```
async def async_parallel_starmap[R](
    fn: Callable[..., Awaitable[R]],
    items: Iterable[tuple[Any, ...]] | AsyncIterable[tuple[Any, ...]],
    *,
    concurrency: int = 4,
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None = None,
    timeout: float | None = None,
    task_timeout: float | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    on_result: Callable[[ItemResult[R]], None] | None = None,
    window_size: int | None = None,
    retry: Retry | None = None,
    item_key: Callable[[tuple[Any, ...]], str | int | bytes] | None = None,
    max_errors: int | None = None,
    stop_on: tuple[type[Exception], ...] | Callable[[Exception], bool] | None = None,
    stop: StopToken | None = None,
    drain: float | None = None,
    breaker: KeyedBreaker | None = None,
    clock: Clock | None = None,
    max_deferrals: int = 12,
) -> ParallelResult[R]
```

Unpacks each tuple in `items` as `await fn(*args)`.

______________________________________________________________________

## `async_parallel_iter`

```
async def async_parallel_iter[T, R](
    fn: Callable[[T], Awaitable[R]],
    items: Iterable[T] | AsyncIterable[T],
    *,
    concurrency: int = 4,
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None = None,
    task_timeout: float | None = None,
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
) -> AsyncIterator[ItemResult[R]]
```

Stream `ItemResult[R]` values as tasks complete (or in input order with `ordered=True`) at constant memory.

______________________________________________________________________

## `@async_parallel`

```
def async_parallel(
    fn: Callable[..., Any] | None = None,
    *,
    concurrency: int = 4,
    rate_limit: Limiter | KeyedLimiter | RateLimit | float | None = None,
    retry: Retry | None = None,
    timeout: float | None = None,
    task_timeout: float | None = None,
    drain: float | None = None,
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

Decorate an `async def` function or method to attach `.map(items, **overrides)`, `.starmap(items, **overrides)`, and `.stream(items, **overrides)` while keeping `await fn(x)` unchanged.
