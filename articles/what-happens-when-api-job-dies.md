# The Server Accepted 50 Calls. Only 48 Were Durable.

*A controlled crash experiment, a public embedding loop, and the difference between remote acceptance and durable job progress.*

The job had 120 items. Eight Python workers were calling a local API.
At 40%, I killed the process—not with an exception or a graceful shutdown,
but with `SIGKILL`.

The three counters disagreed:

```text
progress reported : 48
server accepted   : 50
checkpoint stored : 48
```

Now make a prediction. When the same command starts again, how many API calls
will it send?

- **70**, because the server already accepted 50?
- **72**, because only 48 have durable receipts?
- **120**, because a restarted Python process remembers nothing?

The answer depends on who owns the job.

In the plain `ThreadPoolExecutor` control, the restart sent all **120** calls.
In the checkpointed run, it sent **72**. The 48 durable completions were
skipped. The two calls accepted remotely but not yet committed locally were
allowed to replay.

That last sentence matters. A local Python library cannot atomically commit a
remote API side effect and a local SQLite row. Checkpointing does not create
exactly-once delivery. It changes the failure from “repeat everything” to
“repeat only work at the remote-success/local-commit boundary.”

That is a much more useful—and more honest—contract.

## Watch the assumption fail

The complete experiment is in
[`examples/resilience_demo.py`](https://github.com/oneryalcin/pyarallel/blob/main/examples/resilience_demo.py):

```bash
git clone https://github.com/oneryalcin/pyarallel
cd pyarallel
python -m pip install .
python examples/resilience_demo.py
```

It uses a standard-library HTTP server and client. There are no credentials,
paid calls, mocks, or hidden services. The server keeps the receipts outside
either executor, and the script exits non-zero if a claim fails.

One recorded run produced:

```text
ACT 1 — kill at 40%: plain thread pool vs durable receipts

  control run 1 : SIGKILL after progress reported 48/120
                  server had accepted 55 calls
  control run 2 : restarted from zero; sent 120 calls
                  repeated 55 accepted calls from run 1

  pyarallel run 1: SIGKILL after progress reported 48/120
                   server had accepted 50 calls
                   checkpoint held 48 durable receipts
  pyarallel run 2: sent 72 calls, not 120
                   avoided replaying 48 checkpointed completions
                   replayed 2 boundary calls
```

Exact boundary counts vary with scheduling. The invariant does not:
checkpointed completions are skipped, while accepted-but-uncommitted work may
replay. The demo sets `window_size=8`, so that ambiguous boundary is bounded
rather than proportional to the entire input.

## This workload shape exists in public code

Why test this particular failure?

At the pinned revision used for this case study, OpenAI's open-source
[Knowledge Retrieval starter](https://github.com/openai/openai-knowledge-retrieval)
contains an
[`embed_texts_concurrent()`](https://github.com/openai/openai-knowledge-retrieval/blob/f62c5dd49955d2bc793e0a55989863dca61f1ead/ingestion/pipeline.py#L145-L209)
implementation with the same job shape:

- split text into embedding batches;
- share an API client;
- submit batches to `ThreadPoolExecutor`;
- retry failures with backoff and `Retry-After`;
- report progress as futures complete;
- restore input order at the end.

It is competent application code. It is also evidence that one API call often
grows a small execution runtime around itself.

The orchestration is roughly:

```python
batches = make_batches(texts, batch_size)
completed = []

with ThreadPoolExecutor(max_workers=workers) as pool:
    futures = [pool.submit(embed_with_retry, batch) for batch in batches]
    for future in as_completed(futures):
        completed.append(future.result())
        report_progress()

embeddings = restore_input_order(completed)
```

If the process disappears, the in-memory `completed` list disappears with it.
A progress message is an observation, not a durable receipt.

This is a failure-injection case study, not a claim that OpenAI's project
suffered a production incident. The public implementation establishes that
the workload is real; the local experiment introduces failures deliberately
so the behavior can be measured.

## The second assumption: “the SDK retries”

A crash is only half the experiment. The fake API also enforces a request
quota and returns:

```http
HTTP/1.1 429 Too Many Requests
Retry-After: 1
```

A conventional worker-local retry loop honors that header correctly. But each
worker owns only its request. While one sleeps, the others can independently
cross the quota and discover the same 429.

The experiment compares that control with a shared admission gate:

```text
ACT 2 — Retry-After: worker-local sleeps vs one shared pause

  worker-local retry: completed 80/80
                      server returned 429 16 times

  shared pool pause : completed 80/80
                      server returned 429 2 times
                      server measured 1.01s of total silence
```

Both versions eventually succeeded. Looking only at final results would call
them equivalent. The server receipts show that they were not.

Then the same workload runs below the known quota:

```text
ACT 3 — proactive client-side RateLimit: zero 429s

  items completed : 40/40
  server said 429 : 0 times
```

The progression is deliberate:

1. worker-local retries recover after pressure;
2. a shared pause coordinates the pool after pressure;
3. a client-side rate limit prevents avoidable pressure.

## Give the whole job one owner

Here is the corresponding embedding shape with pyarallel. Assume `batches`
contains stable batch objects and the API client is created once:

```python
import openai
from pyarallel import Limiter, RateLimit, Retry, RunStatus, parallel_map

client = openai.OpenAI(max_retries=0, timeout=30)
limiter = Limiter(RateLimit(450, "minute", burst=8))
retry = Retry.for_http(
    on=(openai.APIConnectionError, openai.APIStatusError),
    attempts=5,
)

result = parallel_map(
    embed_batch,
    batches,
    workers=8,
    window_size=8,
    rate_limit=limiter,
    retry=retry,
    checkpoint="embeddings.ckpt",
    checkpoint_key=lambda batch: batch.offset,
    checkpoint_version=(MODEL, BATCH_SIZE, DATASET_FINGERPRINT),
    max_errors=10,
)

if result.status is not RunStatus.COMPLETED:
    raise RuntimeError(f"embedding run ended as {result.status.value}")

embeddings = [vector for batch in result.values() for vector in batch]
```

Let one layer own retries. The OpenAI client retries requests by default, so
this example disables those retries and lets the job layer coordinate them
with the shared limiter.

Each policy answers a job-level question:

- **`Limiter`** — may another request enter while the service is pushing back?
- **`Retry`** — which failures are transient, and does `Retry-After` pause all
  new admissions?
- **`checkpoint`** — which results crossed the durable commit boundary?
- **`checkpoint_key`** — is this the same logical item after inputs reorder?
- **`checkpoint_version`** — did the model, prompt, or dataset meaning change?
- **`max_errors`** — when does a broken service stop costing more attempts?
- **`RunStatus`** — did the whole input complete, or did the run end early?

A thread pool answers none of those questions. It executes functions, which is
exactly what it should do.

## The exact durability contract

For read-only or safely repeatable calls—embeddings, classification, fetching,
scraping—the boundary replay normally costs time, quota, or money but does not
corrupt the remote system.

For non-idempotent mutations—charging a card, rotating a credential, sending a
message—checkpointing alone is not enough. A process can die after the remote
mutation succeeds and before its receipt commits locally. Use a provider-side
idempotency key or a transactional system designed for that operation.

Pyarallel guarantees that it will not rerun rows already present in a valid
checkpoint. It does not claim exactly-once execution across a remote service
and local SQLite.

## Where this applies—and where it does not

This pattern fits when:

- one function is applied to many independent inputs;
- the work runs in one Python process on one machine;
- the service has a request-based quota or sends useful backoff signals;
- replaying a small in-flight boundary is safe;
- the checkpoint lives on storage that survives the process restart.

Important limits:

- An ephemeral Kubernetes pod or destroyed VM takes a local checkpoint with
  it. Put the checkpoint on durable storage if the compute can disappear.
- A `Limiter` coordinates calls inside one process, not across several pods or
  machines.
- Some providers enforce token-weighted and model-specific quotas in addition
  to request quotas. Pyarallel does not currently provide weighted composite
  admission.
- Pyarallel requires Python 3.12+. The pinned OpenAI starter supports 3.10+,
  so this is a case study rather than a drop-in upstream proposal.
- DAGs, distributed workers, and durable task queues belong to Prefect,
  Dagster, Ray, Celery, or similar systems.

## The real abstraction

“Call this function eight times at once” is easy.

The production job is:

- coordinate every worker against one service budget;
- let server backoff close the shared admission gate;
- bound the damage when failures become systemic;
- preserve durable completions across process death;
- expose the ambiguous in-flight boundary honestly;
- report whether the complete input actually ran.

The server accepted 50 calls. The checkpoint contained 48. That discrepancy
is not an edge case to hide—it is the boundary a reliable API job must own.

```bash
pip install pyarallel
python examples/resilience_demo.py
```

Further reading: [documentation](https://oneryalcin.github.io/pyarallel/) ·
[comparison and non-goals](https://oneryalcin.github.io/pyarallel/getting-started/comparison/) ·
[production API-job template](https://github.com/oneryalcin/pyarallel/blob/main/examples/07_production_api_job.py)
