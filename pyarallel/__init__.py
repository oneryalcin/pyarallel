"""Pyarallel — simple, explicit parallel execution for Python."""

from .aio import (
    async_parallel_iter,
    async_parallel_map,
    async_parallel_starmap,
)
from .breaker import KeyedBreaker
from .checkpoint import (
    CheckpointBackend,
    CheckpointError,
    CheckpointInfo,
    checkpoint_info,
)
from .clock import Clock
from .context import RunContext, current_run
from .core import (
    parallel_iter,
    parallel_map,
    parallel_starmap,
)
from .decorators import async_parallel, parallel
from .limiter import (
    Bulkhead,
    KeyedLimiter,
    Limiter,
    LimiterBackend,
    PostgresBusy,
    PostgresLimiterBackend,
    SqliteLimiterBackend,
    StaleFence,
)
from .policies import RateLimit, Retry
from .result import (
    Aborted,
    Cancelled,
    Defer,
    Deferred,
    ItemResult,
    ParallelResult,
    RunStatus,
    Skipped,
    Starved,
)
from .stop import StopToken

__version__ = "0.16.0"
__all__ = [
    "ParallelResult",
    "ItemResult",
    "RateLimit",
    "Retry",
    "Limiter",
    "KeyedLimiter",
    "Bulkhead",
    "LimiterBackend",
    "PostgresBusy",
    "PostgresLimiterBackend",
    "StaleFence",
    "SqliteLimiterBackend",
    "Clock",
    "RunContext",
    "current_run",
    "KeyedBreaker",
    "Aborted",
    "Cancelled",
    "Skipped",
    "Defer",
    "Deferred",
    "Starved",
    "RunStatus",
    "StopToken",
    "CheckpointBackend",
    "CheckpointError",
    "CheckpointInfo",
    "checkpoint_info",
    "parallel",
    "parallel_iter",
    "parallel_map",
    "parallel_starmap",
    "async_parallel",
    "async_parallel_iter",
    "async_parallel_map",
    "async_parallel_starmap",
]
