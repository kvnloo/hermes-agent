"""``run_bounded`` — I/O contract of the bounded check-runner spawn."""

from __future__ import annotations

import signal
import sys

import psutil
import pytest

from hermes_cli._subprocess_compat import run_bounded


def test_default_mode_round_trips_bytes_unchanged():
    """Without ``text=True``, stdin and stdout are raw bytes: no decode, no newline translation."""
    payload = b"\xff\x00line\r\n"
    echo = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"

    result = run_bounded([sys.executable, "-c", echo], input=payload, timeout=30)

    assert result is not None
    assert (result.returncode, result.stdout) == (0, payload)


@pytest.mark.platforms("posix")
def test_interrupt_kills_the_child_before_propagating(tmp_path):
    """The child has its own process group, so Ctrl+C in the caller must not orphan it."""
    pidfile = tmp_path / "child.pid"
    child = f"import os, pathlib, time; pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid())); time.sleep(30)"

    def interrupt(*_):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGALRM, interrupt)
    try:
        signal.setitimer(signal.ITIMER_REAL, 2)
        with pytest.raises(KeyboardInterrupt):
            run_bounded([sys.executable, "-c", child], timeout=20)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)

    pid = int(pidfile.read_text())
    assert (
        not psutil.pid_exists(pid)
        or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    )
