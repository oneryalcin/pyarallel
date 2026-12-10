#!/usr/bin/env python3
"""The pyarallel resilience demo — claims tested against a control.

One file, zero credentials, zero dependencies beyond pyarallel (the fake
API is stdlib ``http.server``, the client is stdlib ``urllib``). Run it:

    python examples/resilience_demo.py

What happens, in order:

  ACT 1 — two jobs are SIGKILLed at roughly 40%. The plain thread-pool
          control restarts every item. The pyarallel job restarts only
          items without a durable checkpoint receipt. The server, not the
          client, counts repeated accepted calls.
  ACT 2 — worker-local Retry-After sleeps are compared with pyarallel's
          shared pause. Both finish, but the server counts the 429 storm
          produced when workers rediscover the same quota independently.
  ACT 3 — the same job uses a proactive client-side RateLimit and receives
          no 429s at all.

The crash experiment is deliberately honest about the commit boundary: an
API call can succeed after the last durable checkpoint write. Such an
in-flight call may replay after SIGKILL. Pyarallel prevents replay of
*checkpointed* completions; exactly-once remote side effects still require
provider-side idempotency.

The demo asserts its claims and exits non-zero if any fail. Port 8973 in
use? Set ``DEMO_PORT`` to any free port.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from pyarallel import (
    Limiter,
    RateLimit,
    Retry,
    checkpoint_info,
    parallel_map,
)

PORT = int(os.environ.get("DEMO_PORT", "8973"))
BASE = f"http://127.0.0.1:{PORT}"
WORKERS = 8


# ---------------------------------------------------------------------------
# The fake API: a quota plus request receipts kept outside either executor.
# ---------------------------------------------------------------------------


class _QuotaState:
    """Per-second quota and accepted-item receipts for control comparisons."""

    def __init__(self, per_second: int) -> None:
        self.per_second = per_second
        self.lock = threading.Lock()
        self.window = -1
        self.in_window = 0
        self.total_ok = 0
        self.total_429 = 0
        self.last_request_at = 0.0
        self.max_gap = 0.0
        self._accepted_ids: set[str] = set()

    def configure(self, per_second: int) -> None:
        with self.lock:
            self.per_second = per_second
            self._reset_locked()

    def admit(self, item_id: str) -> bool:
        with self.lock:
            now = time.monotonic()
            if self.last_request_at:
                self.max_gap = max(self.max_gap, now - self.last_request_at)
            self.last_request_at = now
            window = int(now)
            if window != self.window:
                self.window = window
                self.in_window = 0
            if self.in_window >= self.per_second:
                self.total_429 += 1
                return False
            self.in_window += 1
            self.total_ok += 1
            self._accepted_ids.add(item_id)
            return True

    def snapshot(self) -> dict[str, float]:
        with self.lock:
            return {
                "ok": self.total_ok,
                "throttled": self.total_429,
                "pool_silence": round(self.max_gap, 2),
            }

    def accepted_ids(self) -> set[str]:
        with self.lock:
            return set(self._accepted_ids)

    def reset(self) -> None:
        with self.lock:
            self._reset_locked()

    def _reset_locked(self) -> None:
        self.total_ok = 0
        self.total_429 = 0
        self.last_request_at = 0.0
        self.max_gap = 0.0
        self.window = -1
        self.in_window = 0
        self._accepted_ids.clear()


def _make_server(quota: _QuotaState) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/stats":
                body = json.dumps(quota.snapshot()).encode()
                self.send_response(200)
            elif self.path == "/reset":
                quota.reset()
                body = b"{}"
                self.send_response(200)
            else:
                item_id = self.path.rsplit("/", 1)[-1]
                if quota.admit(item_id):
                    time.sleep(0.03)  # a little latency, like a real API
                    body = json.dumps({"id": item_id}).encode()
                    self.send_response(200)
                else:
                    body = b'{"error": "quota exceeded"}'
                    self.send_response(429)
                    self.send_header("Retry-After", "1")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            # Expected when Act 1 kills a client after this server has
            # accepted its request but before the response is consumed.
            with suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    return ThreadingHTTPServer(("127.0.0.1", PORT), Handler)


def _get(path: str) -> dict[str, float]:
    with urllib.request.urlopen(f"{BASE}{path}", timeout=10) as resp:
        return json.loads(resp.read())


# ---------------------------------------------------------------------------
# Work and retry policies.
# ---------------------------------------------------------------------------


def fetch(i: int) -> dict[str, float]:
    with urllib.request.urlopen(f"{BASE}/item/{i}", timeout=10) as resp:
        return json.loads(resp.read())


HTTP_RETRY = Retry.for_http(on=(urllib.error.HTTPError,), attempts=8, backoff=0.5)


def fetch_with_worker_local_retry(i: int, limiter: Limiter) -> dict[str, float]:
    """A conventional per-worker Retry-After loop used as the control."""

    for attempt in range(8):
        assert limiter.wait()
        try:
            return fetch(i)
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt == 7:
                raise
            time.sleep(float(exc.headers.get("Retry-After", "1")))
    raise AssertionError("unreachable")


# ---------------------------------------------------------------------------
# Child modes: these are real processes so the parent can really SIGKILL them.
# ---------------------------------------------------------------------------


def _progress(done: int, total: int) -> None:
    print(f"progress {done}/{total}", flush=True)


def baseline_child_run(n_items: int) -> None:
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = [pool.submit(fetch, i) for i in range(n_items)]
        for done, future in enumerate(as_completed(futures), 1):
            future.result()
            _progress(done, n_items)
    print("baseline done ok=True", flush=True)


def pyarallel_child_run(n_items: int, checkpoint: str) -> None:
    result = parallel_map(
        fetch,
        range(n_items),
        workers=WORKERS,
        window_size=WORKERS,
        rate_limit=Limiter(RateLimit(40, "second", burst=10)),
        retry=HTTP_RETRY,
        checkpoint=checkpoint,
        on_progress=_progress,
    )
    print(f"pyarallel done ok={result.ok}", flush=True)


def _child_command(mode: str, n_items: int, checkpoint: str | None = None) -> list[str]:
    command = [sys.executable, os.path.abspath(__file__), mode, str(n_items)]
    if checkpoint is not None:
        command.append(checkpoint)
    return command


def _kill_at_progress(
    command: list[str],
    kill_at: int,
    *,
    expose_commit_boundary: _QuotaState | None = None,
) -> int:
    child = subprocess.Popen(command, stdout=subprocess.PIPE, text=True)
    assert child.stdout is not None
    observed = 0
    for line in child.stdout:
        if line.startswith("progress"):
            observed = int(line.split()[1].split("/")[0])
            if observed >= kill_at:
                if expose_commit_boundary is not None:
                    # Let exactly the race under discussion become visible:
                    # wait until the server accepts the next request, then
                    # kill before its delayed response can reach SQLite.
                    deadline = time.monotonic() + 2
                    while len(expose_commit_boundary.accepted_ids()) <= observed:
                        assert time.monotonic() < deadline
                        time.sleep(0.001)
                child.kill()  # real SIGKILL: no cleanup and no final flush
                break
    child.wait(timeout=10)
    assert observed >= kill_at, "child exited before the requested kill boundary"
    assert child.returncode != 0, "child was expected to be killed"
    return observed


# ---------------------------------------------------------------------------
# The three acts.
# ---------------------------------------------------------------------------


def act1_kill_and_restart(quota: _QuotaState, checkpoint: str) -> None:
    n_items = 120
    kill_at = 48
    quota.configure(per_second=1000)  # isolate crash semantics from throttling

    print("\nACT 1 — kill at 40%: plain thread pool vs durable receipts")
    print("-" * 68)

    baseline = _child_command("--baseline-child", n_items)
    observed = _kill_at_progress(baseline, kill_at)
    baseline_first_ids = quota.accepted_ids()
    print(f"  control run 1 : SIGKILL after progress reported {observed}/{n_items}")
    print(f"                  server had accepted {len(baseline_first_ids)} calls")

    quota.reset()
    subprocess.run(baseline, stdout=subprocess.PIPE, text=True, check=True, timeout=30)
    baseline_second_ids = quota.accepted_ids()
    baseline_repeats = len(baseline_first_ids & baseline_second_ids)
    print(
        f"  control run 2 : restarted from zero; sent {len(baseline_second_ids)} calls"
    )
    print(f"                  repeated {baseline_repeats} accepted calls from run 1")

    quota.reset()
    resilient = _child_command("--pyarallel-child", n_items, checkpoint)
    observed = _kill_at_progress(resilient, kill_at, expose_commit_boundary=quota)
    pyarallel_first_ids = quota.accepted_ids()
    durable = checkpoint_info(checkpoint).completed
    print(f"\n  pyarallel run 1: SIGKILL after progress reported {observed}/{n_items}")
    print(f"                   server had accepted {len(pyarallel_first_ids)} calls")
    print(f"                   checkpoint held {durable} durable receipts")

    quota.reset()
    rerun = subprocess.run(
        resilient, stdout=subprocess.PIPE, text=True, check=True, timeout=30
    )
    pyarallel_second_ids = quota.accepted_ids()
    boundary_replays = len(pyarallel_first_ids & pyarallel_second_ids)
    avoided = len(baseline_second_ids) - len(pyarallel_second_ids)
    print(f"  pyarallel run 2: sent {len(pyarallel_second_ids)} calls, not {n_items}")
    print(f"                   avoided replaying {avoided} checkpointed completions")
    print(f"                   replayed {boundary_replays} boundary call(s) that the")
    print("                   server accepted before a receipt reached SQLite")

    assert len(baseline_second_ids) == n_items
    assert baseline_repeats == len(baseline_first_ids)
    assert "pyarallel done ok=True" in rerun.stdout
    assert len(pyarallel_second_ids) == n_items - durable
    assert avoided == durable
    assert boundary_replays <= WORKERS


def act2_compare_retry_coordination(quota: _QuotaState) -> None:
    n_items = 80
    quota.configure(per_second=30)

    print("\nACT 2 — Retry-After: worker-local sleeps vs one shared pause")
    print("-" * 68)
    control_limiter = Limiter(RateLimit(200, "second"))
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = [
            pool.submit(fetch_with_worker_local_retry, i, control_limiter)
            for i in range(n_items)
        ]
        control_results = [future.result() for future in futures]
    control_stats = quota.snapshot()
    print(f"  worker-local retry: completed {len(control_results)}/{n_items}")
    print(
        "                      server returned 429 "
        f"{int(control_stats['throttled'])} times"
    )

    quota.reset()
    result = parallel_map(
        fetch,
        range(n_items),
        workers=WORKERS,
        rate_limit=Limiter(RateLimit(200, "second")),
        retry=HTTP_RETRY,
    )
    coordinated_stats = quota.snapshot()
    print(f"  shared pool pause : completed {len(result.ok_values())}/{n_items}")
    print(
        "                      server returned 429 "
        f"{int(coordinated_stats['throttled'])} times"
    )
    print(
        "                      server measured "
        f"{coordinated_stats['pool_silence']}s of total silence"
    )

    assert result.ok
    assert control_stats["throttled"] > coordinated_stats["throttled"]
    assert coordinated_stats["throttled"] >= 1
    assert coordinated_stats["pool_silence"] >= 0.8


def act3_stay_under_the_limit(quota: _QuotaState) -> None:
    quota.configure(per_second=30)

    print("\nACT 3 — proactive client-side RateLimit: zero 429s")
    print("-" * 68)
    result = parallel_map(
        fetch,
        range(40),
        workers=WORKERS,
        rate_limit=Limiter(RateLimit(20, "second", burst=5)),
        retry=HTTP_RETRY,
    )
    stats = quota.snapshot()
    print(f"  items completed : {len(result.ok_values())}/40")
    print(f"  server said 429 : {int(stats['throttled'])} times")

    assert result.ok
    assert stats["throttled"] == 0


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "--baseline-child":
        baseline_child_run(int(sys.argv[2]))
        return
    if len(sys.argv) > 1 and sys.argv[1] == "--pyarallel-child":
        pyarallel_child_run(int(sys.argv[2]), sys.argv[3])
        return

    import tempfile

    print("pyarallel resilience experiment — local, zero credentials")
    print(f"fake API and external request counter: {BASE}")

    quota = _QuotaState(per_second=30)
    try:
        server = _make_server(quota)
    except OSError as exc:
        sys.exit(
            f"cannot bind 127.0.0.1:{PORT} ({exc}) — something is already "
            "using it. Set DEMO_PORT to any free port and rerun."
        )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    started = time.monotonic()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            act1_kill_and_restart(quota, os.path.join(tmp, "demo.ckpt"))
            act2_compare_retry_coordination(quota)
            act3_stay_under_the_limit(quota)
        print("\n" + "=" * 68)
        print(f"all claims verified in {time.monotonic() - started:.1f}s:")
        print("  the plain restart repeated every accepted control call;")
        print("  the checkpoint restart skipped every durable completion;")
        print("  only the remote-success/local-commit boundary could replay;")
        print("  shared Retry-After coordination reduced the 429 storm; and")
        print("  proactive rate limiting prevented throttling entirely.")
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
