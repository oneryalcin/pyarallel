# Control, Context & Testing API

______________________________________________________________________

## `StopToken`

```
class StopToken:
    def __init__(self) -> None: ...
    def stop(self) -> None: ...
    @property
    def stopped(self) -> bool: ...
```

Thread-safe, idempotent cooperative cancellation latch. Pass via `stop=token` to collected sync/async maps. Calling `token.stop()` from a signal handler, watchdog thread, or another task stops admission and sets `RunStatus.CANCELLED`. Every early stop on a run holding `token` (`stop_on`, `max_errors`, `timeout`, `interrupt="stop"`, `current_run().stop()`) also flips `token.stopped` to `True`.

______________________________________________________________________

## `current_run` & `RunContext`

```
def current_run() -> RunContext | None: ...

class RunContext:
    @property
    def limiter(self) -> Limiter | None: ...
    @property
    def stopped(self) -> bool: ...
    @property
    def stop_reason(self) -> str | None: ...
    @property
    def attempt(self) -> int: ...
    @property
    def attempts_left(self) -> int: ...
    def stop(self, reason: str | None = None) -> None: ...
    def wait(self, timeout: float | None = None) -> bool: ...
    async def wait_async(self, timeout: float | None = None) -> bool: ...
    def wait_for(self, key: str | int | bytes, timeout: float | None = None) -> bool: ...
    async def wait_for_async(
        self, key: str | int | bytes, timeout: float | None = None
    ) -> bool: ...
```

Returns the active `RunContext` via a `contextvar` inside thread-executor, `sequential=True`, and `async_parallel_*` tasks (returns `None` outside a run or inside `process` / `interpreter` workers).

- **`ctx.limiter`**: active `Limiter` for taking additional per-request tokens (`ctx.limiter.wait()` in sync; `await ctx.limiter.wait_async()` in async); `None` when no `Limiter` is active or when using `KeyedLimiter` / `Bulkhead`.
- **`ctx.stopped`**: `True` once any stop condition has fired.
- **`ctx.stop_reason`**: optional reason string passed to `ctx.stop(reason)`.
- **`ctx.attempt`**: 1-based attempt number for the current item, cumulative across `Defer` re-admissions (`0` outside a task invocation on this run). Note that a deferring call does not spend a retry attempt, so re-admission repeats that attempt number with a fresh retry budget (e.g. `(1, 2) → (2, 1) → Defer → (2, 2)`).
- **`ctx.attempts_left`**: remaining retry attempts after the current call (`0` on the final allowed attempt of the current pass).
- **`ctx.stop(reason=None)`**: cooperatively stops the current run (and flips any caller `StopToken`).
- **`ctx.wait(timeout=None)` / `await ctx.wait_async(timeout=None)`**: take one token from `ctx.limiter` while waking immediately and returning `False` if the enclosing run stops (prefer these over calling `ctx.limiter.wait()` directly inside tasks when long `Retry-After` pauses can occur). On unthrottled runs (`ctx.limiter is None`), returns `not ctx.stopped`.
- **`ctx.wait_for(key, timeout=None)` / `await ctx.wait_for_async(key, timeout=None)`**: take one per-key pacing token for `key` under `KeyedLimiter` (without acquiring an extra `max_in_flight` slot), waking immediately on stop. Falls back to `ctx.limiter` on plain `Limiter` runs, and returns `not ctx.stopped` when unthrottled or under `Bulkhead`.

______________________________________________________________________

## `Defer`, `Deferred`, `Starved`

```
class Defer(Exception):
    def __init__(self, *, until: float, reason: str = "") -> None: ...
    @classmethod
    def after(
        cls,
        seconds: float,
        *,
        reason: str = "",
        clock: Clock | None = None,
    ) -> Defer: ...
    until: float
    reason: str

class Deferred(RuntimeError):
    until: float
    reason: str

class Starved(RuntimeError):
    deferrals: int
    reason: str
```

- **`raise Defer(until=..., reason=...)` / `raise Defer.after(seconds, reason=..., clock=...)`**: raised inside a task (or helper) to return the item to the engine's deferred heap until `until` (in the run's clock domain, `time.monotonic()` by default or `clock.now()`). Use `Defer.after(seconds, ...)` when you have a relative duration. `Retry` never catches `Defer`, zero extra attempts are spent on deferral itself (prior retry attempts are preserved cumulatively in `ItemResult.attempts`), and worker slots are freed immediately.
- **`Deferred`**: marks items still waiting in the deferred heap when the run ends early (`timeout=`, `StopToken`, `max_errors`, `stop_on`). Accessible via `result.deferred() -> list[tuple[int, Deferred]]` and never committed to a checkpoint.
- **`Starved`**: marks an item that exceeded `max_deferrals` (default `12`).

______________________________________________________________________

## `CheckpointBackend`, `checkpoint_info`, & `CheckpointInfo`

```
class CheckpointBackend(Protocol):
    def open(self, task_signature: str, checkpoint_version: str | None) -> None: ...
    def get(self, key: str, fingerprint: bytes) -> tuple[Any] | None: ...
    def put(self, key: str, fingerprint: bytes, value: Any) -> None: ...
    def close(self) -> None: ...
```

Pass any `CheckpointBackend` implementation to `checkpoint=` on `parallel_map` or `async_parallel_map` to store checkpoints in Postgres, Redis, S3, or an in-memory store instead of a local SQLite file. Pyarallel still computes `task_signature`, `checkpoint_version`, encoded keys, duplicate-key checks, and item fingerprints; your backend must fail closed by raising `CheckpointError` on metadata mismatch or persistence failure.

```
def checkpoint_info(path: str | Path) -> CheckpointInfo: ...

@dataclass(frozen=True)
class CheckpointInfo:
    path: Path
    schema_version: str
    checkpoint_version: str | int | bytes | tuple[str | int | bytes, ...] | None
    task_signature: str
    completed: int
    size_bytes: int
```

Inspect a SQLite checkpoint file read-only without unpickling stored result values. Raises `FileNotFoundError` if the path does not exist, and `CheckpointError` for non-regular files (symlinks/directories), corrupt/unreadable SQLite files, or schema/metadata errors.

______________________________________________________________________

## `Clock` & `pyarallel.testing.FakeClock`

```
class Clock(Protocol):
    def now(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...
    async def asleep(self, seconds: float) -> None: ...
```

Injectable time/sleep protocol accepted via `clock=` on `Limiter`, `KeyedLimiter`, `KeyedBreaker`, `Retry`, `Retry.for_http`, `parallel_map`, `parallel_starmap`, `parallel_iter`, `async_parallel_map`, `async_parallel_starmap`, `async_parallel_iter`, `@parallel`, and `@async_parallel`.

```
from pyarallel.testing import FakeClock

class FakeClock:
    def __init__(self, start: float = 0.0) -> None: ...
    def now(self) -> float: ...
    def advance(self, seconds: float) -> None: ...
    def sleep(self, seconds: float) -> None: ...
    async def asleep(self, seconds: float) -> None: ...
```

Thread-safe virtual clock that advances virtual time immediately on `sleep()` / `asleep()` without blocking. See [Testing Guide](https://oneryalcin.github.io/pyarallel/user-guide/testing/#virtual-time-fakeclock-and-the-clock-protocol) for full test patterns.
