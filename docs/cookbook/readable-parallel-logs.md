---
title: Keep Logs from Parallel Tasks Readable
description: Buffer per-item logs in the task and emit whole blocks from on_result on the driver thread — no locks, no global stdout/stderr redirection.
---

# Keep Logs from Parallel Tasks Readable

When `workers > 1`, calling `print()` or `logging` from inside your task
interleaves lines from every worker into one unreadable stream.

Tools often work around this by swapping `sys.stdout` or `sys.stderr` for a
thread-local router. That mutates process-global state, breaks logging handlers
created before the swap, and fails silently under third-party libraries that
cached the original stream.

`pyarallel` gives you a simpler, lock-free pattern: **return the log alongside
the value, and print the whole block in `on_result=`**. Because `on_result=`
always runs on the driver thread, item blocks print sequentially and never
interleave with each other — no locks and no stream replacement.

## The Pattern

```python
import io
import sys

from pyarallel import ItemResult, parallel_map


def task(item: str) -> tuple[list[str], str]:
    log = io.StringIO()
    print(f"fetching {item}", file=log)
    value = fetch(item)
    print(f"got {len(value)} rows", file=log)
    return value, log.getvalue()


def show(r: ItemResult[tuple[list[str], str]]) -> None:
    label = r.key if isinstance(r.key, str) else str(r.index)
    if r.ok and r.value is not None:
        _, log = r.value
        print(f"{log}[{label}] done ({r.attempts} attempt(s))", file=sys.stderr)
    else:
        print(f"[{label}] failed: {r.error}", file=sys.stderr)


result = parallel_map(
    task,
    items,
    workers=8,
    item_key=lambda item: item,
    on_result=show,
)
```

Passing `item_key=` lets `show()` print a real identifier (`"order-42"`)
instead of a positional index (`r.index`).

## Trade-offs and Variations

- **Logs emitted before an unhandled exception are lost.** If `fetch(item)`
  raises mid-task, the local `io.StringIO()` never returns to `on_result=`.
  If you need failure-path logs too, catch inside the task and attach the
  buffered text to your exception (or return a small result object carrying both
  the error and the log).
- **Streaming `parallel_iter` / `async_parallel_iter`.** Streaming APIs yield
  `ItemResult` directly instead of taking `on_result=` — print each block in
  your `for r in parallel_iter(...)` loop on the consumer thread/loop for the
  exact same non-interleaving guarantee.

## Why Pyarallel Does Not Capture `stdout`/`stderr`

Capturing output automatically requires replacing process-global streams
(`sys.stdout`/`sys.stderr`) or OS file descriptors. That breaks interactive
debuggers, `pytest` capture, pre-configured `logging.StreamHandler`s, and
multi-run concurrency in the same process. Keeping logging explicit — buffered
by the task, emitted on the driver — stays zero-magic and thread-safe.
