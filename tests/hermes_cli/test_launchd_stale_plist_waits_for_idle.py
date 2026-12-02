"""A stale-plist reload never stops a gateway (t_0f0cc0e1 fix B, reworked by t_730c3f59).

12-01 07:43:07 CST: ``hermes gateway restart`` ran while the launchd plist was stale. The reload
helper began ``sleep 2; launchctl bootout ...``, and bootout SIGTERMed the gateway with live work
("final-cleanup: killed 14 tool subprocess(es)"). #867 made the helper wait for the old PID. That
still booted out the *label*, which a KeepAlive successor may already be serving. The reload is now
the serialized handoff in ``hermes_cli.gateway_launchd_handoff`` (its race cases are in
``test_launchd_reload_handoff.py``). This file pins the CLI side: refresh only records and
launches, and never runs ``bootout`` itself.
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import gateway as gw_mod
from hermes_cli import gateway_launchd as gl
from hermes_cli import gateway_launchd_handoff as handoff

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="launchd is macOS-only")


@pytest.fixture
def stale(monkeypatch, tmp_path):
    plist = tmp_path / "ai.hermes.gateway.plist"
    plist.write_text("OLD")

    def _rewrite():
        plist.write_text("NEW")
        return True

    monkeypatch.setattr(gl, "_rewrite_stale_launchd_plist", _rewrite)
    monkeypatch.setattr(gw_mod, "get_launchd_plist_path", lambda: plist)
    monkeypatch.setattr(gw_mod, "get_launchd_label", lambda: "ai.hermes.gateway")
    monkeypatch.setattr(gw_mod, "_launchd_domain", lambda: "gui/501")
    monkeypatch.setattr(gw_mod, "get_hermes_home", lambda: tmp_path)
    ran: list[list[str]] = []

    def _run(argv, *a, **k):
        ran.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(gl.subprocess, "run", _run)
    return SimpleNamespace(plist=plist, home=tmp_path, ran=ran)


def _claim_on_launch(home: Path):
    """What the real helper does first: claim the marker under the lock."""
    def _launch(*, label, nonce):
        marker = handoff.read_marker(home)
        marker.update(state="waiting", helper_pid=os.getpid(), helper_birth=1.0)
        handoff._atomic_write_json(handoff.marker_path(home), marker)
        return True
    return _launch


def test_refresh_hands_the_reload_to_the_helper_and_never_boots_out(monkeypatch, stale):
    monkeypatch.setattr(gw_mod, "_launch_reload_helper", _claim_on_launch(stale.home))
    assert gl.refresh_launchd_plist_if_needed() is True
    assert stale.plist.read_text() == "NEW"
    assert handoff.read_marker(stale.home)["state"] == "waiting"
    assert not any(argv[:2] == ["launchctl", "bootout"] for argv in stale.ran), stale.ran


def test_helper_launch_failure_defers_with_the_old_plist_and_no_stop(monkeypatch, stale):
    """``launchctl submit`` refused. #867 fell back to an in-process bootout here; now nothing is
    booted out, and the old plist goes back so a later restart sees it stale and retries."""
    monkeypatch.setattr(gw_mod, "_launch_reload_helper", lambda **k: False)
    assert gl.refresh_launchd_plist_if_needed() is False
    assert stale.plist.read_text() == "OLD"
    assert handoff.read_marker(stale.home) is None
    assert not any(argv[:2] == ["launchctl", "bootout"] for argv in stale.ran), stale.ran


def test_a_second_refresh_joins_the_reload_in_progress(monkeypatch, stale):
    import threading
    monkeypatch.setattr(gw_mod, "_launch_reload_helper", _claim_on_launch(stale.home))
    assert gl._reload_stale_launchd_definition()[0] == "handed_off"
    first = handoff.read_marker(stale.home)["nonce"]
    held, release = threading.Event(), threading.Event()

    def _live_helper():  # the claimed helper holds the home's lock while it works
        with handoff.reload_lock(stale.home):
            held.set()
            release.wait(5)

    t = threading.Thread(target=_live_helper)
    t.start()
    try:
        assert held.wait(5)
        monkeypatch.setattr(gw_mod, "_launch_reload_helper", lambda **k: pytest.fail("second helper"))
        assert gl._reload_stale_launchd_definition() == ("handed_off", first)
    finally:
        release.set()
        t.join(5)


def test_helper_is_submitted_outside_the_gateway_coalition(monkeypatch, stale):
    monkeypatch.setattr(gw_mod, "PROJECT_ROOT", Path("/opt/hermes"))
    monkeypatch.setattr(gw_mod, "get_python_path", lambda: "/opt/hermes/venv/bin/python")
    assert gl._launch_reload_helper(label="ai.hermes.gateway", nonce="abc123") is True
    argv = stale.ran[-1]
    assert argv[:4] == ["launchctl", "submit", "-l", "ai.hermes.gateway.reload.abc123"]
    command = argv[-1]
    assert "-m hermes_cli.gateway_launchd_handoff" in command and "--nonce abc123" in command
    assert "bootout" not in command and "kill" not in command


def _unloaded(stale, monkeypatch, *, bootstrap_rc=0, identity=None):
    """launchd answers ``list`` with 113 (no such job) until a bootstrap succeeds."""
    loaded = []

    def _run(argv, *a, **k):
        argv = list(argv)
        stale.ran.append(argv)
        if argv[:2] == ["launchctl", "list"]:
            return SimpleNamespace(returncode=0 if loaded else 113,
                                   stdout='{\n\t"PID" = 99;\n};' if loaded else "", stderr="")
        if argv[:2] == ["launchctl", "bootstrap"] and bootstrap_rc == 0:
            loaded.append(True)
        return SimpleNamespace(returncode=bootstrap_rc if argv[:2] == ["launchctl", "bootstrap"] else 0,
                               stdout="", stderr="")

    monkeypatch.setattr(gl.subprocess, "run", _run)
    monkeypatch.setattr(handoff.subprocess, "run", _run)
    monkeypatch.setattr(gw_mod, "_gateway_identity", lambda: identity)
    monkeypatch.setattr(gw_mod, "_launch_reload_helper", lambda **k: pytest.fail("helper for an unloaded job"))


def test_unloaded_job_is_rewritten_and_bootstrapped_in_place(monkeypatch, stale):
    """``hermes update`` booted the job out before the swap; its resume (``_start_job``) refreshes,
    and on True only kickstarts. Nothing runs, so the new definition loads here, synchronously,
    under the reload lock: no helper to race the resume's 15 s wait, and nothing is booted out."""
    _unloaded(stale, monkeypatch)
    assert gl.refresh_launchd_plist_if_needed() is True
    assert stale.plist.read_text() == "NEW"
    assert ["launchctl", "bootstrap", "gui/501", str(stale.plist)] in stale.ran
    assert not any(argv[:2] in (["launchctl", "bootout"], ["launchctl", "submit"]) for argv in stale.ran)
    assert handoff.read_marker(stale.home) is None


def test_unloaded_job_whose_bootstrap_fails_leaves_the_new_plist_for_the_callers_bootstrap(monkeypatch, stale):
    _unloaded(stale, monkeypatch, bootstrap_rc=5)
    assert gl.refresh_launchd_plist_if_needed() is False  # callers bootstrap on False; it reads NEW
    assert stale.plist.read_text() == "NEW"
    assert not any(argv[:2] == ["launchctl", "bootout"] for argv in stale.ran)


def test_unloaded_job_with_a_live_gateway_identity_still_goes_through_the_handoff(monkeypatch, stale):
    """A gateway running outside launchd (detached fallback) must not get a launchd twin here."""
    _unloaded(stale, monkeypatch, identity=(4242, 1000.0))
    monkeypatch.setattr(gw_mod, "_launch_reload_helper", _claim_on_launch(stale.home))
    assert gl._reload_stale_launchd_definition()[0] == "handed_off"
    assert not any(argv[:2] == ["launchctl", "bootstrap"] for argv in stale.ran)


def test_unloaded_job_never_bootstraps_while_a_helper_holds_the_lock(monkeypatch, stale):
    import threading
    _unloaded(stale, monkeypatch)
    held, release = threading.Event(), threading.Event()

    def _helper():
        with handoff.reload_lock(stale.home):
            held.set()
            release.wait(10)

    t = threading.Thread(target=_helper)
    t.start()
    try:
        assert held.wait(5)
        monkeypatch.setattr(gw_mod, "_launch_reload_helper", lambda **k: False)
        assert gl._reload_stale_launchd_definition()[0] != "bootstrapped"
        assert not any(argv[:2] == ["launchctl", "bootstrap"] for argv in stale.ran)
    finally:
        release.set()
        t.join(5)


def test_the_handoff_module_loads_with_gateway_launchd():
    """``hermes update`` imports nothing from the moved checkout after the swap
    (test_update_post_swap_imports): the reload path must not lazily import the handoff module."""
    root = Path(gl.__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, "-c", "import sys, hermes_cli.gateway_launchd; "
         "print('hermes_cli.gateway_launchd_handoff' in sys.modules)"],
        cwd=root, env=dict(os.environ, PYTHONPATH=str(root)), capture_output=True, text=True, timeout=120)
    assert proc.stdout.strip().splitlines()[-1] == "True", proc.stderr


FAKE_LAUNCHCTL = textwrap.dedent("""\
    #!/bin/bash
    echo "$*" >> "$FAKE_CALLS"
    exit 0
""")


def test_helper_process_with_a_withdrawn_request_touches_nothing(tmp_path):
    """The real helper module as a process (the identity-failure path): its request was withdrawn,
    so it exits 0 with no launchctl call except removing its own submit label."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "launchctl").write_text(FAKE_LAUNCHCTL)
    (bin_dir / "launchctl").chmod(0o755)
    calls, log = tmp_path / "calls.log", tmp_path / "reload.log"
    root = Path(gl.__file__).resolve().parents[1]
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", FAKE_CALLS=str(calls),
               HERMES_HOME=str(tmp_path / "home"), PYTHONPATH=str(root))
    proc = subprocess.run(
        [sys.executable, "-m", "hermes_cli.gateway_launchd_handoff", "--home", str(tmp_path / "home"),
         "--nonce", "gone", "--log", str(log), "--submit-label", "ai.hermes.gateway.reload.gone"],
        env=env, cwd=root, timeout=120, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert "nothing to do" in log.read_text()
    assert calls.read_text().splitlines() == ["remove ai.hermes.gateway.reload.gone"]
