"""Unit tests for pure Sans-I/O helpers in ``_run.py`` and PR 2 regressions."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from pyarallel import (
    Aborted,
    Cancelled,
    CheckpointError,
    Deferred,
    Limiter,
    RateLimit,
    RunStatus,
    StopToken,
    parallel_map,
)
from pyarallel._run import (
    _AdmissionQueue,
    _fill_collected_aftermath,
    _RunStop,
    _stop_outcome_error,
)
from pyarallel.result import _PENDING, _Failure
from pyarallel.testing import FakeClock


def test_fill_collected_aftermath_marks_deferred_before_cancelled_and_pads_sized() -> (
    None
):
    results: list[object] = ["ok", _PENDING, _PENDING]
    meta = [(1, 0.1), (0, 0.0), (0, 0.0)]
    keys: list[str | int | bytes | None] = ["a", "b", "c"]
    halt = _RunStop()
    halt.stop(RunStatus.CANCELLED)

    _fill_collected_aftermath(
        results,
        meta,
        keys,
        halt=halt,
        timeout=None,
        total=5,
        failures=0,
        max_errors=None,
        unresolved=[2],
        deferred_heap=[(10.0, 1, "item1", 1, "waiting")],
        key_queues=[],
    )

    assert results[0] == "ok"
    assert isinstance(results[1], _Failure) and isinstance(
        results[1].exception, Deferred
    )
    assert isinstance(results[2], _Failure) and isinstance(
        results[2].exception, Cancelled
    )
    assert len(results) == 5
    assert all(
        isinstance(r, _Failure) and isinstance(r.exception, Cancelled)
        for r in results[3:]
    )
    assert len(meta) == 5 and len(keys) == 5


def test_stop_outcome_error_matches_halt_status() -> None:
    h_abort = _RunStop()
    h_abort.stop(RunStatus.ABORTED)
    assert isinstance(_stop_outcome_error(h_abort, "msg"), Aborted)

    h_to = _RunStop()
    h_to.stop(RunStatus.TIMED_OUT)
    assert isinstance(_stop_outcome_error(h_to, "msg"), TimeoutError)

    h_cancel = _RunStop()
    h_cancel.stop(RunStatus.CANCELLED)
    assert isinstance(_stop_outcome_error(h_cancel, "msg"), Cancelled)


def test_adaptive_limiter_set_rate_preserves_aimd_invariants() -> None:
    clock = FakeClock()
    lim = Limiter(RateLimit(100, "second"), adaptive=True, clock=clock)
    lim._set_rate(RateLimit(5, "second"))
    assert lim.rate == pytest.approx(5.0)
    # Lowering rate below old floor must still allow AIMD multiplicative decrease.
    lim._on_throttle(sent_at=clock.now())
    assert lim.rate < 5.0


def test_stop_token_fired_inside_mid_fill_on_result_does_not_hang() -> None:
    """Regression: StopToken.stop() inside on_result during sweep_mid_fill
    must not lose its wakeup and block completions.get(timeout=None)."""
    token = StopToken()
    gate = threading.Event()

    def work(x: int) -> int:
        if x == 1:
            gate.wait(timeout=5.0)
        return x

    def on_res(item: object) -> None:
        token.stop()

    t0 = time.monotonic()
    res = parallel_map(
        work,
        range(10),
        workers=2,
        window_size=4,
        max_errors=5,  # enables sweep_mid_fill
        stop=token,
        on_result=on_res,
    )
    elapsed = time.monotonic() - t0
    gate.set()
    assert res.status is RunStatus.CANCELLED
    assert elapsed < 1.5


def test_stop_token_does_not_leak_callback_on_checkpoint_open_error(
    tmp_path: Path,
) -> None:
    bad_ckpt = tmp_path / "not_a_file"
    bad_ckpt.mkdir()
    token = StopToken()
    with pytest.raises(CheckpointError):
        parallel_map(lambda x: x, [1, 2], checkpoint=bad_ckpt, stop=token)
    assert token._callbacks == []


def test_admission_queue_defer_starve_key_fifo_and_wake() -> None:
    aq = _AdmissionQueue()
    assert not aq.has_waiting

    # Deferral within cap enqueues onto deferred_heap; exceeding cap returns Starved.
    assert aq.record_defer(0, "a", 10.0, "wait", max_deferrals=1) is None
    assert aq.has_waiting
    assert aq.deferred_heap.pop()[0] == 10.0
    starved = aq.record_defer(0, "a", 12.0, "still busy", max_deferrals=1)
    assert starved is not None and starved.deferrals == 2

    # Per-key FIFO + round-robin rotation.
    aq.enqueue_key("k1", 1, "x1")
    aq.enqueue_key("k1", 2, "x2")
    aq.enqueue_key("k2", 3, "y1")
    assert aq.buffered_count == 3
    assert aq.dequeue_key("k1") == (1, "x1")
    assert list(aq.key_queues.keys()) == ["k2", "k1"]
    assert aq.dequeue_key("k2") == (3, "y1")
    assert list(aq.key_queues.keys()) == ["k1"]
    assert aq.buffered_count == 1

    # Next-wake picks minimum of deferred_heap and earliest_delay.
    assert aq.record_defer(4, "z", 50.0, "later", max_deferrals=5) is None
    assert aq.update_next_wake(now=40.0, earliest_delay=5.0) == 45.0
    assert aq.update_next_wake(now=40.0, earliest_delay=20.0) == 50.0
