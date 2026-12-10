---
title: Bulk Secrets Rotation Requires Remote Idempotency
description: Coordinate thousands of credential rotations safely when the remote operation supports idempotency; a local checkpoint alone cannot promise exactly-once mutation.
---

# Bulk Secrets Rotation Requires Remote Idempotency

Secrets rotation is a useful boundary case because it is **not idempotent**.
Rotating the same credential twice can invalidate the value a service just
loaded.

A local checkpoint cannot by itself guarantee that this never happens. The
process can die in this gap:

```text
remote rotation succeeds
        ↓
process is SIGKILLed
        ↓
local checkpoint receipt is never committed
```

After restart, the caller cannot infer from SQLite whether that remote
mutation happened. For this workload, safety must come from a remote
idempotency key, compare-and-set protocol, or transactional workflow. The
checkpoint then avoids unnecessary calls; it is not the exactly-once
mechanism.

The following pattern assumes your rotation service or internal gateway
supports an `Idempotency-Key` and retains the result for the lifetime of the
campaign:

```python
from dataclasses import dataclass

import httpx
from pyarallel import Limiter, RateLimit, Retry, parallel_map

client = httpx.Client(
    base_url=ROTATION_API,
    headers={"Authorization": f"Bearer {TOKEN}"},
    timeout=30,
)


@dataclass(frozen=True)
class Rotation:
    path: str
    operation_id: str


def rotate(task: Rotation) -> dict:
    response = client.post(
        f"/rotate/{task.path}",
        headers={"Idempotency-Key": task.operation_id},
    )
    response.raise_for_status()
    return response.json()


campaign = "rotation-2026-q3"
tasks = [
    Rotation(path=path, operation_id=f"{campaign}:{path}")
    for path in secret_paths
]

result = parallel_map(
    rotate,
    tasks,
    workers=6,
    window_size=6,
    rate_limit=Limiter(RateLimit(100, "minute")),
    retry=Retry.for_http(
        attempts=4,
        backoff=2.0,
        on=(httpx.HTTPStatusError, httpx.TransportError),
        statuses={429, 500, 502, 503, 504},
    ),
    checkpoint="rotation.ckpt",
    checkpoint_key=lambda task: task.operation_id,
    checkpoint_version=campaign,
    max_errors=10,
)

for item in result.item_results():
    if not item.ok:
        alert_oncall(f"rotation {item.key} failed: {item.error}")
```

Why both mechanisms exist:

- **Remote idempotency key** — if the rotation succeeded but the caller died
  before recording it, the repeated request returns the original operation's
  result instead of rotating again. This is the correctness guarantee.
- **`checkpoint_key=operation_id`** — rows already committed locally never
  contact the service on rerun. This saves quota and time.
- **Stable campaign ID** — retries and restarts must reuse the same operation
  ID. Generating a fresh UUID inside `rotate()` would defeat idempotency.
- **`window_size=6`** — bounds the remote-success/local-commit ambiguity to a
  small admission window.
- **`max_errors=10`** — stops admitting new rotations when failures indicate a
  systemic outage.

If the target service has no idempotency key or safe compare-and-set
operation, do not present `checkpoint=` as exactly-once protection. Put an
idempotent gateway in front of the mutation or use a durable workflow system
that can reconcile operation state. Pyarallel can coordinate the fan-out, but
it cannot create a distributed transaction with an arbitrary remote API.
