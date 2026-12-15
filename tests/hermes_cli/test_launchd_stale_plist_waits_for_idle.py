"""A stale-plist reload never stops a gateway that still has live work (t_0f0cc0e1, fix B).

12-01 07:43:07 CST: ``hermes gateway restart`` ran while the launchd plist was stale.
``launchd_restart`` refreshes the plist FIRST; the refresh handed the reload to a ``launchctl
submit`` helper whose script began ``sleep 2; launchctl bootout ...``. bootout SIGTERMs the job, so
2 s after the graceful SIGUSR1 the gateway was stopped with live work ("final-cleanup: killed 14
tool subprocess(es)"), bypassing the restart-when-idle wait entirely.

The helper script is executed here for real (bash), against a fake ``launchctl`` on PATH and a fake
gateway process that has live work: it only exits once its graceful restart reaches idle.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="launchd helper is a POSIX script")

GATEWAY = textwrap.dedent("""
    import signal, sys, time
    log = open(sys.argv[1], "a", buffering=1)
    work_s = float(sys.argv[2])
    state = {"restart": None}
    def usr1(*_):
        log.write("USR1\\n")  # restart when idle: keep serving until the live work is done
        state["restart"] = time.monotonic()
    def term(*_):
        log.write("TERM\\n")  # a stop: live work would be interrupted here
        sys.exit(143)
    signal.signal(signal.SIGUSR1, usr1)
    signal.signal(signal.SIGTERM, term)
    log.write("READY\\n")
    while True:
        time.sleep(0.05)
        if state["restart"] is not None and time.monotonic() - state["restart"] >= work_s:
            log.write("IDLE-EXIT\\n")
            sys.exit(75)
""")

LAUNCHCTL = textwrap.dedent("""\
    #!/bin/bash
    gw_state=alive
    case "$(ps -o stat= -p "$FAKE_GW_PID" 2>/dev/null)" in ''|Z*) gw_state=dead;; esac
    echo "$1 gw=$gw_state" >> "$FAKE_CALLS"
    case "$1" in
      bootout) [ "$gw_state" = alive ] && kill -TERM "$FAKE_GW_PID" ;;
      bootstrap) touch "$FAKE_CALLS.bootstrapped" ;;
      list) [ -e "$FAKE_CALLS.bootstrapped" ] && echo '	"PID" = 4242;' ;;
    esac
    exit 0
""")


@pytest.fixture
def fake_host(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    launchctl = bin_dir / "launchctl"
    launchctl.write_text(LAUNCHCTL)
    launchctl.chmod(0o755)
    gw_script = tmp_path / "gateway.py"
    gw_script.write_text(GATEWAY)
    return tmp_path, bin_dir, gw_script


def _start_gateway(gw_script: Path, log: Path, work_s: float) -> subprocess.Popen:
    proc = subprocess.Popen([sys.executable, "-I", str(gw_script), str(log), str(work_s)])
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and "READY" not in (log.read_text() if log.exists() else ""):
        time.sleep(0.05)
    return proc


def _reload_script(tmp_path: Path, gateway_pid: int) -> str:
    from hermes_cli import gateway_launchd as gl
    return gl._deferred_launchd_reload_script(
        domain="gui/501", label="ai.hermes.gateway", target="gui/501/ai.hermes.gateway",
        plist_path=tmp_path / "ai.hermes.gateway.plist", gateway_pid=gateway_pid,
        reload_log_path=tmp_path / "launchd-reload.log", submit_label="ai.hermes.gateway.reload.test",
        reload_budget=5,
    )


def test_stale_plist_reload_waits_for_the_graceful_idle_restart(fake_host):
    """Live work for 4 s after the restart request: no SIGTERM ever; bootout only once it exited."""
    tmp_path, bin_dir, gw_script = fake_host
    gw_log, calls = tmp_path / "gateway.log", tmp_path / "calls.log"
    gw = _start_gateway(gw_script, gw_log, work_s=4.0)
    try:
        env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}",
                   FAKE_GW_PID=str(gw.pid), FAKE_CALLS=str(calls))
        helper = subprocess.run(["/bin/bash", "-c", _reload_script(tmp_path, gw.pid)],
                                env=env, timeout=60, check=False)
        assert helper.returncode == 0
        events = gw_log.read_text().split()
        assert "TERM" not in events, events
        assert events == ["READY", "USR1", "IDLE-EXIT"]
        lines = calls.read_text().splitlines()
        verbs = [line.split()[0] for line in lines]
        assert "bootout" in verbs and "bootstrap" in verbs
        assert verbs.index("bootout") < verbs.index("bootstrap")
        # The bootout reached launchd only after the old gateway was gone.
        assert all(line.endswith("gw=dead") for line in lines if line.startswith("bootout")), lines
    finally:
        if gw.poll() is None:
            gw.kill()
        gw.wait(timeout=5)


def test_the_wait_has_no_deadline_that_falls_through_to_a_stop(fake_host):
    """Work outlasting the reload budget (5 s here, the drain timeout live) still is not stopped:
    the old helper's deadline fell through to bootstrap and its bootout had already SIGTERMed."""
    tmp_path, bin_dir, gw_script = fake_host
    gw_log, calls = tmp_path / "gateway.log", tmp_path / "calls.log"
    gw = _start_gateway(gw_script, gw_log, work_s=8.0)
    try:
        env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}",
                   FAKE_GW_PID=str(gw.pid), FAKE_CALLS=str(calls))
        subprocess.run(["/bin/bash", "-c", _reload_script(tmp_path, gw.pid)], env=env, timeout=60,
                       check=False)
        assert gw_log.read_text().split() == ["READY", "USR1", "IDLE-EXIT"]
    finally:
        if gw.poll() is None:
            gw.kill()
        gw.wait(timeout=5)


def test_helper_spawn_failure_never_falls_back_to_booting_out_a_busy_gateway(monkeypatch, tmp_path):
    """``launchctl submit`` failed: the in-process fallback asks for the graceful restart; a
    gateway still busy when the CLI's budget ends is left running (reload deferred), not stopped."""
    from hermes_cli import gateway as gw_mod
    from hermes_cli import gateway_launchd as gl

    monkeypatch.setattr(gl, "_rewrite_stale_launchd_plist", lambda: True)
    monkeypatch.setattr(gw_mod, "get_launchd_plist_path", lambda: tmp_path / "x.plist")
    monkeypatch.setattr(gw_mod, "get_launchd_label", lambda: "ai.hermes.gateway")
    monkeypatch.setattr(gw_mod, "_launchd_domain", lambda: "gui/501")
    monkeypatch.setattr(gw_mod, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(gw_mod, "_get_restart_drain_timeout", lambda: 1.0, raising=False)
    from gateway import status
    monkeypatch.setattr(status, "get_running_pid", lambda *a, **k: os.getpid())
    monkeypatch.setattr(gl, "_spawn_deferred_launchd_reload", lambda **k: False)
    asked: list[int] = []
    monkeypatch.setattr(gw_mod, "_graceful_restart_via_sigusr1",
                        lambda pid, budget, **k: asked.append(pid) or False)
    ran: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", lambda argv, *a, **k: ran.append(list(argv)))
    assert gl.refresh_launchd_plist_if_needed() is False
    assert asked == [os.getpid()]
    assert not any("bootout" in argv for argv in ran)


def test_refresh_hands_a_live_gateway_to_the_helper_and_never_boots_it_out(monkeypatch, tmp_path):
    """The in-CLI half: with a live gateway the refresh only spawns the helper; nothing in this
    process runs ``launchctl bootout`` (a direct bootout is the forced stop B forbids)."""
    from hermes_cli import gateway as gw_mod
    from hermes_cli import gateway_launchd as gl

    plist = tmp_path / "ai.hermes.gateway.plist"
    monkeypatch.setattr(gw_mod, "_rewrite_stale_launchd_plist", lambda: True, raising=False)
    monkeypatch.setattr(gl, "_rewrite_stale_launchd_plist", lambda: True)
    monkeypatch.setattr(gw_mod, "get_launchd_plist_path", lambda: plist)
    monkeypatch.setattr(gw_mod, "get_launchd_label", lambda: "ai.hermes.gateway")
    monkeypatch.setattr(gw_mod, "_launchd_domain", lambda: "gui/501")
    monkeypatch.setattr(gw_mod, "get_hermes_home", lambda: tmp_path)
    from gateway import status
    monkeypatch.setattr(status, "get_running_pid", lambda *a, **k: os.getpid())
    ran: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", lambda argv, *a, **k: ran.append(list(argv)))
    popened: list[list[str]] = []

    class _Popen:
        def __init__(self, argv, *a, **k):
            popened.append(list(argv))

    monkeypatch.setattr(subprocess, "Popen", _Popen)
    assert gl.refresh_launchd_plist_if_needed() is True
    assert popened and popened[0][:2] == ["launchctl", "submit"]
    assert not any("bootout" in argv for argv in ran)
    script = popened[0][-1]
    assert script.index("kill -USR1") < script.index("launchctl bootout")
