# Checkpointing & Resume

Long-running API jobs fail — laptops sleep, pods get evicted, quotas exhaust, or you press [`Ctrl-C`](stopping-and-run-context.md#graceful-ctrl-c-interruptstop) at item 4,000 of 10,000. `checkpoint="run.ckpt"` commits each completed item to a local SQLite file (WAL mode) so rerunning the exact same command skips durably saved work.

*(Supported on collected maps — `parallel_map` and `async_parallel_map` — not on starmap or streaming iterators.)*

## Basic Resume

```python
from pyarallel import parallel_map

result = parallel_map(
    enrich_company,
    companies,
    workers=8,
    checkpoint="enrich.ckpt",
    checkpoint_key=lambda c: c["id"],
    checkpoint_version="enrich-v1",
)

if result.ok:
    save_all(result.values())
```

How resume works:
- **Completed items** are loaded straight from SQLite on rerun (`ItemResult.attempts == 0`) without calling your function again.
- **Failed, aborted, cancelled, timed-out, or [deferred](retries-breakers-and-deferral.md#deferring-items-without-failing-defer) items** are *never* marked done, so rerunning retries them automatically.
- **One run per checkpoint file:** do not share a single `.ckpt` file between two concurrent runs.
- **Function-identity fence:** the checkpoint binds to your function's identity. Resuming the same file with a different function raises `CheckpointError` instead of silently returning stale data.

!!! note "Any normal return counts as complete"
    Pyarallel treats every **normal return** (including `None`, `"partial"`, or a structured status object describing incomplete work) as a successful execution and commits it to the checkpoint. The library cannot infer the application meaning of a returned value, so `result.ok` only tells you that every item returned without raising — not that every item reached your domain's "fully complete" state.

### Terminal Gaps vs. Work That Must Resume

Distinguish between a **terminal result with acceptable gaps** (return it normally so it is committed and skipped on rerun) and **unfinished work that should run again** (raise an application exception so it stays uncommitted):

```python
from pyarallel import parallel_map


class IncompleteEnrichmentError(RuntimeError):
    """Raised when required upstream data is still missing."""


def enrich_company(company: dict) -> dict:
    profile = fetch_profile(company["id"])
    filings = fetch_filings(company["id"])

    if filings is None:
        # Optional: persist useful partial output separately before raising
        # so the next run can build on it instead of losing it.
        save_partial_profile(company["id"], profile)
        raise IncompleteEnrichmentError(f"filings missing for {company['id']}")

    # Terminal result (even if optional fields like `website` are None):
    # returning it commits the row so future runs skip this company.
    return {"id": company["id"], "profile": profile, "filings": filings}


# Run 1: companies that returned normally are committed; only those that
# raised IncompleteEnrichmentError remain uncommitted (result.ok is False).
result = parallel_map(
    enrich_company,
    companies,
    workers=8,
    checkpoint="enrich.ckpt",
    checkpoint_key=lambda c: c["id"],
)

# Run 2 (same command): committed companies load from SQLite with 0 calls;
# only the previously raised company runs again.
```

If an item is only blocked temporarily and should be retried *later within the same run* (rather than failing and waiting for a restart), raise [`Defer`](retries-breakers-and-deferral.md#deferring-items-without-failing-defer) instead — deferred items are never committed to the checkpoint if the run stops before they complete.

## Stable Keys (`checkpoint_key=`)

By default, checkpoint rows are keyed by input position (`0, 1, 2, ...`). If your input list can grow, reorder, or have items prepended between runs, pass `checkpoint_key=` returning a stable `str`, `int`, or `bytes`:

```python
from pyarallel import parallel_map

result = parallel_map(
    fetch_user,
    users,
    checkpoint="users.ckpt",
    checkpoint_key=lambda u: u["user_id"],
)
```

- Duplicate keys raise `CheckpointError`.
- Each row stores an item fingerprint: if the payload under the same key changes, pyarallel recomputes it automatically.
- When `item_key=` is omitted, `checkpoint_key=` also populates `ItemResult.key` automatically.

## Semantic Versioning (`checkpoint_version=`)

When you change a prompt, model, or output schema without renaming the function, bump `checkpoint_version=`:

```python
from pyarallel import parallel_map

result = parallel_map(
    classify_ticket,
    tickets,
    checkpoint="classify.ckpt",
    checkpoint_version=("gpt-4o-mini", "prompt-v3"),
)
```

Opening an older checkpoint with a mismatched `checkpoint_version` raises `CheckpointError` rather than mixing old and new outputs.

## Inspecting a Checkpoint Without Loading Values (`checkpoint_info`)

Use `checkpoint_info(path)` to inspect a checkpoint file read-only (for dashboards, CLI resume banners, or health checks) without unpickling stored values:

```python
from pyarallel import checkpoint_info

info = checkpoint_info("enrich.ckpt")
print(
    f"{info.completed} rows committed ({info.size_bytes} bytes), "
    f"version={info.checkpoint_version}"
)
```

`CheckpointInfo` exposes `path`, `schema_version`, `checkpoint_version`, `task_signature`, `completed`, and `size_bytes`.

## Honest Crash Boundaries & Security

!!! warning "Checkpoint files contain pickle — treat them like code"
    Checkpoints serialize item results with `pickle`. Never resume from a checkpoint file created by an untrusted source, and do not share checkpoint files across untrusted users.

!!! note "At-least-once at the crash boundary"
    A checkpoint guarantees that **durably committed** rows are skipped on restart. If the process is killed (`SIGKILL`) in the tiny window *after* a remote API accepted a call and *before* the local SQLite commit completes, that in-flight call will replay on rerun. For non-idempotent mutations (like rotating secrets or charging cards), pair checkpoints with remote idempotency keys — see the [Secrets Rotation cookbook](../cookbook/secrets-rotation.md).
