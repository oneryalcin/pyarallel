"""The production template's interrupt/resume contract, as a subprocess test.

Production bug this prevents — and it already shipped once: the
template's graceful-shutdown path (SIGINT/SIGTERM → drain → signal exit
code → rerun resumes) crashed with an ``AssertionError`` when actually
used, and its "rerun to resume" message pointed at a checkpoint in a
``TemporaryDirectory`` that was deleted on exit. A clean-run CI check
can never see either regression — only sending a real signal to a real
process and rerunning it can.
"""

from __future__ import annotations

import os
import re
import selectors
import signal
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass
from pathlib import Path

import pytest

EXAMPLE = Path(__file__).parent.parent / "examples" / "07_production_api_job.py"


@dataclass(frozen=True)
class _InterruptRunResult:
    returncode: int
    stdout: str
    stderr: str
    interrupted: bool
    pid: int


class _SubprocessStallError(TimeoutError):
    """Diagnostic timeout raised when a child stalls before marker or exit."""

    def __init__(
        self,
        message: str,
        *,
        pid: int,
        phase: str,
        stdout: str,
        stderr: str,
        parent_stack: str,
    ) -> None:
        super().__init__(message)
        self.pid = pid
        self.phase = phase
        self.stdout = stdout
        self.stderr = stderr
        self.parent_stack = parent_stack


def _drain_nonblocking(stream: object, buf: bytearray) -> None:
    """Drain currently buffered bytes from *stream* without ever blocking."""
    if stream is None or getattr(stream, "closed", True):
        return
    try:
        fd = stream.fileno()  # type: ignore[attr-defined]
        os.set_blocking(fd, False)
        while True:
            try:
                chunk = os.read(fd, 4096)
            except BlockingIOError:
                break
            if not chunk:
                break
            buf.extend(chunk)
    except (OSError, ValueError):
        pass


def _terminate_and_reap(child: subprocess.Popen[bytes]) -> tuple[bytes, bytes]:
    """Terminate/kill *child* (and its process group), reap, and drain non-blocking."""
    extra_out = bytearray()
    extra_err = bytearray()
    if child.poll() is None:
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except OSError:
            child.terminate()
        try:
            child.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except OSError:
                child.kill()
            child.wait(timeout=5.0)
    else:
        child.wait(timeout=1.0)
    for stream, buf in ((child.stdout, extra_out), (child.stderr, extra_err)):
        _drain_nonblocking(stream, buf)
        if stream is not None and not stream.closed:
            stream.close()
    return bytes(extra_out), bytes(extra_err)


def _run_and_interrupt(
    cmd: list[str],
    *,
    env: dict[str, str],
    marker: str,
    timeout: float,
    dump_signal: int | None = None,
) -> _InterruptRunResult:
    """Run *cmd*, send SIGINT upon *marker*, and bound the entire child lifetime.

    Reads raw bytes via ``selectors`` (never buffered ``TextIOWrapper``) so
    the wall-clock deadline covers startup, waiting for *marker*, draining
    after SIGINT, and process exit. On timeout, optionally triggers a
    non-crashing diagnostic signal (*dump_signal*, e.g. ``SIGUSR1``), drains
    stderr briefly, captures the parent stack, terminates/kills and reaps the
    child process group non-blocking so no orphan or pipe hang survives, and
    raises ``_SubprocessStallError``.
    """
    run_env = {**env, "PYTHONUNBUFFERED": "1", "PYTHONFAULTHANDLER": "1"}
    child = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=run_env,
        start_new_session=True,
    )
    sel: selectors.BaseSelector | None = None
    reaped = False
    try:
        assert child.stdout is not None and child.stderr is not None
        stdout_buf = bytearray()
        stderr_buf = bytearray()
        line_buf = bytearray()
        interrupted = False
        started = time.monotonic()
        deadline = started + timeout

        sel = selectors.DefaultSelector()
        sel.register(child.stdout, selectors.EVENT_READ, data="stdout")
        sel.register(child.stderr, selectors.EVENT_READ, data="stderr")

        while sel.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            events = sel.select(timeout=remaining)
            if not events:
                break
            for key, _mask in events:
                fd = key.fileobj.fileno()  # type: ignore[union-attr]
                chunk = os.read(fd, 4096)
                if not chunk:
                    sel.unregister(key.fileobj)
                    continue
                if key.data == "stdout":
                    stdout_buf.extend(chunk)
                    line_buf.extend(chunk)
                    while b"\n" in line_buf:
                        raw_line, _, rest = line_buf.partition(b"\n")
                        line_buf = bytearray(rest)
                        text_line = raw_line.decode("utf-8", errors="replace")
                        if not interrupted and marker in text_line:
                            child.send_signal(signal.SIGINT)
                            interrupted = True
                else:
                    stderr_buf.extend(chunk)

        if not sel.get_map():
            remaining = max(0.0, deadline - time.monotonic())
            try:
                returncode: int | None = child.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                returncode = None
        else:
            returncode = None

        if returncode is None:
            phase = (
                "waiting for exit after SIGINT" if interrupted else "waiting for marker"
            )
            parent_stack = "".join(traceback.format_stack())
            if dump_signal is not None and child.poll() is None:
                try:
                    child.send_signal(dump_signal)
                    # Briefly drain stderr so a faulthandler dump cannot fill the pipe.
                    dump_end = time.monotonic() + 0.3
                    while time.monotonic() < dump_end:
                        if sel.select(timeout=0.05):
                            _drain_nonblocking(child.stderr, stderr_buf)
                            _drain_nonblocking(child.stdout, stdout_buf)
                except OSError:
                    pass
            extra_out, extra_err = _terminate_and_reap(child)
            reaped = True
            stdout_buf.extend(extra_out)
            stderr_buf.extend(extra_err)
            out_text = stdout_buf.decode("utf-8", errors="replace")
            err_text = stderr_buf.decode("utf-8", errors="replace")
            elapsed = time.monotonic() - started
            raise _SubprocessStallError(
                f"child pid={child.pid} stalled after {elapsed:.2f}s "
                f"(timeout={timeout}s, phase={phase!r})\n"
                f"--- stdout ---\n{out_text}\n"
                f"--- stderr ---\n{err_text}\n"
                f"--- parent stack ---\n{parent_stack}",
                pid=child.pid,
                phase=phase,
                stdout=out_text,
                stderr=err_text,
                parent_stack=parent_stack,
            )

        extra_out, extra_err = _terminate_and_reap(child)
        reaped = True
        stdout_buf.extend(extra_out)
        stderr_buf.extend(extra_err)
        return _InterruptRunResult(
            returncode=returncode,
            stdout=stdout_buf.decode("utf-8", errors="replace"),
            stderr=stderr_buf.decode("utf-8", errors="replace"),
            interrupted=interrupted,
            pid=child.pid,
        )
    finally:
        if sel is not None:
            sel.close()
        if not reaped:
            _terminate_and_reap(child)


@pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX signal delivery to a child process"
)
def test_sigint_keeps_checkpoint_and_rerun_resumes(tmp_path: Path) -> None:
    ckpt = tmp_path / "e07.ckpt"
    env = {
        **os.environ,
        "DEMO_PORT": str(8990 + os.getpid() % 900),  # parallel-run safe
        "DEMO_CKPT": str(ckpt),
    }
    cmd = [sys.executable, str(EXAMPLE)]

    # Run 1: interrupt at the first deterministic progress marker (bounded lifetime).
    run1 = _run_and_interrupt(cmd, env=env, marker="progress: 20/60", timeout=60.0)

    assert run1.interrupted, (
        f"the run finished before the interrupt marker:\n{run1.stdout}"
    )
    assert run1.returncode == 130, (
        f"graceful interrupt must exit 128+SIGINT, got {run1.returncode}\n"
        f"stdout:\n{run1.stdout}\nstderr:\n{run1.stderr}"
    )
    assert ckpt.exists(), "the checkpoint must survive the interrupt"
    match = re.search(r"cancelled\D+(\d+) completed", run1.stdout)
    completed_at_cancel = int(match.group(1)) if match else None
    assert completed_at_cancel is not None and 20 <= completed_at_cancel < 60, (
        f"unexpected cancel count in stdout:\n{run1.stdout}"
    )

    # Run 2: the SAME command must resume — only the remainder may hit
    # the server — then clean up and exit 0.
    rerun = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        env={**env, "PYTHONUNBUFFERED": "1"},
        timeout=60,
    )
    assert rerun.returncode == 0, f"{rerun.stdout}\n{rerun.stderr}"
    assert "resuming a previously interrupted run" in rerun.stdout
    served = re.search(r"server served (\d+) OK calls", rerun.stdout)
    assert served is not None, rerun.stdout
    assert int(served.group(1)) == 60 - completed_at_cancel, (
        "a resumed run must not re-spend checkpointed calls"
    )
    assert not ckpt.exists(), "a completed run must clean up its checkpoint"


@pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX signal delivery to a child process"
)
def test_bounded_harness_times_out_when_marker_never_arrives() -> None:
    """Child that stalls before printing the marker fails bounded with no orphan."""
    script = (
        "import faulthandler, signal, time\n"
        "faulthandler.register(signal.SIGUSR1)\n"
        "print('started without marker', flush=True)\n"
        "time.sleep(60)\n"
    )
    t0 = time.monotonic()
    with pytest.raises(_SubprocessStallError) as exc_info:
        _run_and_interrupt(
            [sys.executable, "-c", script],
            env=dict(os.environ),
            marker="progress: 20/60",
            timeout=1.0,
            dump_signal=signal.SIGUSR1,
        )
    elapsed = time.monotonic() - t0
    err = exc_info.value
    assert elapsed < 5.0
    assert err.phase == "waiting for marker"
    assert "started without marker" in err.stdout
    assert "Current thread" in err.stderr
    assert "_run_and_interrupt" in err.parent_stack
    with pytest.raises(ProcessLookupError):
        os.kill(err.pid, 0)


@pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX signal delivery to a child process"
)
def test_bounded_harness_times_out_when_child_stalls_after_sigint() -> None:
    """Child that ignores SIGINT after marker fails bounded with no orphan."""
    script = (
        "import faulthandler, signal, time\n"
        "faulthandler.register(signal.SIGUSR1)\n"
        "signal.signal(signal.SIGINT, lambda *_: None)\n"
        "print('progress: 20/60', flush=True)\n"
        "time.sleep(60)\n"
    )
    t0 = time.monotonic()
    with pytest.raises(_SubprocessStallError) as exc_info:
        _run_and_interrupt(
            [sys.executable, "-c", script],
            env=dict(os.environ),
            marker="progress: 20/60",
            timeout=1.0,
            dump_signal=signal.SIGUSR1,
        )
    elapsed = time.monotonic() - t0
    err = exc_info.value
    assert elapsed < 5.0
    assert err.phase == "waiting for exit after SIGINT"
    assert "progress: 20/60" in err.stdout
    assert "Current thread" in err.stderr
    assert "_run_and_interrupt" in err.parent_stack
    with pytest.raises(ProcessLookupError):
        os.kill(err.pid, 0)
