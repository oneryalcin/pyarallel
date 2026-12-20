# Rate Limiting & Policies API

For conceptual guidance and "which limiter should I use?" decision tables, see [Rate Limiting & Concurrency](https://oneryalcin.github.io/pyarallel/user-guide/rate-limiting-and-concurrency/index.md) and [Retries, Circuit Breakers & Deferral](https://oneryalcin.github.io/pyarallel/user-guide/retries-breakers-and-deferral/index.md).

______________________________________________________________________

## `RateLimit`

```
@dataclass(frozen=True)
class RateLimit:
    count: float
    per: Literal["second", "minute", "hour"] | float | timedelta = "second"
    burst: int = 1
```

Immutable rate specification (no runtime state).

| Member            | Type                                                   | Description                                          |
| ----------------- | ------------------------------------------------------ | ---------------------------------------------------- |
| `count`           | `float`                                                | Requests allowed per `per` interval (`> 0`)          |
| `per`             | `"second" \| "minute" \| "hour" \| float \| timedelta` | Time unit, positive seconds, or positive `timedelta` |
| `burst`           | `int`                                                  | Maximum token bucket capacity (`>= 1`)               |
| `.period_seconds` | `float` (property)                                     | Window duration in seconds                           |
| `.per_second`     | `float` (property)                                     | Normalized rate in requests/second                   |

______________________________________________________________________

## `Limiter`

```
class Limiter:
    def __init__(
        self,
        rate_limit: RateLimit,
        *,
        adaptive: bool = False,
        backend: LimiterBackend | None = None,
        key: str = "default",
        clock: Clock | None = None,
    ) -> None: ...
```

Thread-safe and asyncio-safe runtime pacing state shareable across multiple runs.

| Member                | Signature / Type                | Description                                                                          |
| --------------------- | ------------------------------- | ------------------------------------------------------------------------------------ |
| `adaptive`            | `bool = False`                  | Enable AIMD multiplicative decrease on throttle signals and smooth additive recovery |
| `backend`             | `LimiterBackend \| None = None` | Optional cross-process pacing backend (e.g. `SqliteLimiterBackend`)                  |
| `key`                 | `str = "default"`               | Logical quota key passed to `backend`                                                |
| `clock`               | `Clock \| None = None`          | Optional virtual clock (`FakeClock`) for deterministic tests                         |
| `.rate`               | `float` (property)              | Current effective pace in requests/second                                            |
| `.wait(timeout=None)` | `(float \| None) -> bool`       | Block until a token is granted (`False` if `timeout` would be exceeded)              |
| `.wait_async()`       | `async () -> None`              | Await until a token is granted                                                       |
| `.pause(seconds)`     | `(float) -> None`               | Pause all grants for `seconds` (called automatically on `Retry-After`)               |

______________________________________________________________________

## `LimiterBackend` & `SqliteLimiterBackend`

```
class LimiterBackend(Protocol):
    def acquire(self, key: str, rate: RateLimit) -> float: ...
    def pause(self, key: str, seconds: float) -> None: ...
```

- **`acquire(key, rate) -> float`**: atomically reserve a slot for `key` at `rate`; return `0.0` if immediately granted, or the number of seconds the caller must wait before retrying.
- **`pause(key, seconds) -> None`**: push the next-available timestamp for `key` forward by at least `seconds`.

```
class SqliteLimiterBackend:
    def __init__(self, path: str | Path, *, busy_timeout: float = 10.0) -> None: ...
    def acquire(self, key: str, rate: RateLimit) -> float: ...
    def pause(self, key: str, seconds: float) -> None: ...
    def close(self) -> None: ...
```

Zero-dependency SQLite GCRA backend (`BEGIN IMMEDIATE`, SQLite `unixepoch('subsec')` clock, `0o600` file permissions, fail-closed).

______________________________________________________________________

## `PostgresLimiterBackend`

`PostgresLimiterBackend(connect, *, schema)` implements `LimiterBackend` with one PostgreSQL transaction per attempt or positive pause. Pass an idle Psycopg 3 connection context factory and a lowercase ASCII schema identifier of up to 63 characters. The caller owns any pool. See [PostgreSQL setup and migration](https://oneryalcin.github.io/pyarallel/user-guide/rate-limiting-and-concurrency/#postgresql).

| Method                                  | Contract                                                                                                                                                                               |
| --------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `acquire(key, rate)`                    | Return 0 on admission or the remaining delay in seconds on denial.                                                                                                                     |
| `pause(key, seconds)`                   | Extend the shared pause relative to the database clock.                                                                                                                                |
| `pause_until(key, epoch_seconds)`       | Extend the pause to an absolute Unix timestamp in seconds.                                                                                                                             |
| `hold(key, rate=None, *, cooldown=0.0)` | Context manager for one exclusive owner. Yields an increasing per-key integer token. The optional rate is charged once at entry. The cooldown starts at exit, including on exceptions. |
| `remaining_pause(key, token)`           | Verify ownership and return nonnegative seconds of shared pause without consuming a second slot.                                                                                       |
| `fenced(key, token)`                    | Open a transaction on a separate connection for guarded writes. Keep all writes inside the context.                                                                                    |

`PostgresBusy` extends `BlockingIOError`. Its `retry_after` is a positive delay in seconds for pacing or a pause, or `None` for contention. `StaleFence` extends `RuntimeError` and signals lost ownership. Use a dedicated session for each holder. A pool must also have space for an independent transaction. All contenders must use `hold` for a key to have exclusive ownership.

## `KeyedLimiter`

```
class KeyedLimiter:
    def __init__(
        self,
        *,
        key: Callable[[Any], str | int | bytes],
        rate: RateLimit | float | None = None,
        max_in_flight: int | None = None,
        max_keys: int = 10_000,
        backend: LimiterBackend | None = None,
        clock: Clock | None = None,
    ) -> None: ...
```

Per-key rate and/or in-flight concurrency limiter with non-FIFO admission across keys and FIFO order within each key. At least one of `rate` or `max_in_flight` must be provided.

| Member                 | Signature / Type                        | Description                                                               |
| ---------------------- | --------------------------------------- | ------------------------------------------------------------------------- |
| `key`                  | `Callable[[Any], str \| int \| bytes]`  | Extract the rate-limit key from each item                                 |
| `rate`                 | `RateLimit \| float \| None`            | Default per-key rate spec (requests/second or `RateLimit`)                |
| `max_in_flight`        | `int \| None`                           | Maximum concurrent in-flight items per key (in-process)                   |
| `max_keys`             | `int = 10_000`                          | LRU cap on tracked idle keys                                              |
| `backend`              | `LimiterBackend \| None`                | Optional cross-process spacing backend (in-flight count stays in-process) |
| `clock`                | `Clock \| None`                         | Optional virtual clock (`FakeClock`)                                      |
| `.set_rate(key, rate)` | `(KeyType, RateLimit \| float) -> None` | Update a single key's rate live while a run is active                     |
| `.pause(key, seconds)` | `(KeyType, float) -> None`              | Pause admission for a single key                                          |
| `.in_flight(key)`      | `(KeyType) -> int`                      | Current in-flight item count for `key`                                    |

______________________________________________________________________

## `Bulkhead`

```
class Bulkhead(KeyedLimiter):
    def __init__(self, max_in_flight: int) -> None: ...
```

Thin single-key wrapper over `KeyedLimiter` capping concurrent in-flight items across one or more `parallel_map` / `async_parallel_map` calls (passed via `rate_limit=bulkhead`).

```
from pyarallel import Bulkhead, parallel_map

db_pool = Bulkhead(8)
result = parallel_map(run_query, queries, workers=16, rate_limit=db_pool)
```

______________________________________________________________________

## `KeyedBreaker`

```
class KeyedBreaker:
    def __init__(
        self,
        *,
        key: Callable[[Any], str | int | bytes],
        trip_on: Callable[[Exception], bool],
        threshold: int = 2,
        within: float = 600.0,
        cooldown: float | None = 3600.0,
        on_open: Literal["skip", "defer"] = "skip",
        max_keys: int = 10_000,
        clock: Clock | None = None,
    ) -> None: ...
```

Per-target refusal circuit breaker for `parallel_map`, `parallel_starmap`, `async_parallel_map`, `async_parallel_starmap`, and decorators (`executor="thread"` or `sequential=True` for sync).

| Member             | Signature / Type                                 | Description                                                                                                                                    |
| ------------------ | ------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| `key`              | `Callable[[Any], str \| int \| bytes]`           | Extract the target key from each item                                                                                                          |
| `trip_on`          | `Callable[[Exception], bool]`                    | Predicate matching refusal errors (bypasses `Retry`)                                                                                           |
| `threshold`        | `int = 2`                                        | Refusals required within `within` seconds to trip the key                                                                                      |
| `within`           | `float = 600.0`                                  | Sliding window in seconds for counting refusals                                                                                                |
| `cooldown`         | `float \| None = 3600.0`                         | Seconds before admitting 1 half-open probe (`None` stays open until `.reset()`)                                                                |
| `on_open`          | `"skip" \| "defer" = "skip"`                     | `"skip"` marks open-key items `Skipped`; `"defer"` parks them in the deferred heap until cooldown/probe resolves (requires finite `cooldown=`) |
| `max_keys`         | `int = 10_000`                                   | LRU cap on tracked keys                                                                                                                        |
| `clock`            | `Clock \| None`                                  | Optional virtual clock (`FakeClock`)                                                                                                           |
| `.state(key)`      | `(KeyType) -> "closed" \| "open" \| "half_open"` | Exact circuit state for `key`                                                                                                                  |
| `.is_open(key)`    | `(KeyType) -> bool`                              | `True` only while `state(key) == "open"` (cooldown has not elapsed)                                                                            |
| `.reset(key=None)` | `(KeyType \| None = None) -> None`               | Close circuit for `key` (or all keys when `key is None`)                                                                                       |
