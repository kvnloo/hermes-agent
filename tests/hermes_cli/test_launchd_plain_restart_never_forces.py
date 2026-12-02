"""A plain launchd restart never forces (t_730c3f59).

Before: ``launchd_restart`` escalated to SIGTERM→SIGKILL on a wedged probe, and to ``launchctl
kickstart -k`` after the graceful wait timed out, after a failed pending confirmation, or when the
successor check missed (which compared launchd's osascript PID with the gateway's own PID). Now
every such path either confirms the restart is pending or stops short with
``LaunchdRestartNotForced``. A cold start happens only when launchd *proves* the label has no
process and none will be revived.

Every test runs with tripwires: any ``-k``, ``bootout``, signal escalation or ``kill`` fails it.
No real launchctl runs.
"""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

import hermes_cli.gateway as gw
from hermes_cli import gateway_launchd as gl
from hermes_cli import gateway_launchd_handoff as handoff

LABEL, DOMAIN = "ai.hermes.gateway", "gui/501"
TARGET = f"{DOMAIN}/{LABEL}"
OLD = (4242, 1000.0)
NEW = (5151, 2000.0)


class Seam:
    def __init__(self):
        self.calls: list[list[str]] = []
        self.identities: list = [OLD]  # successive _gateway_identity() answers; the last repeats
        self.list_reply = (0, '{\n\t"LastExitStatus" = 0;\n};')
        self.supervised = 77  # launchd's (osascript wrapper) PID, never the gateway's
        self.graceful = True
        self.pending = False
        self.after_kick = None  # identity that appears once kickstart/bootstrap ran

    def identity(self):
        if len(self.identities) > 1:
            return self.identities.pop(0)
        return self.identities[0]

    def run(self, cmd, *a, **kw):
        cmd = list(cmd)
        self.calls.append(cmd)
        if cmd[:2] == ["launchctl", "list"]:
            rc, out = self.list_reply
            return SimpleNamespace(returncode=rc, stdout=out, stderr="")
        if cmd[:2] in (["launchctl", "kickstart"], ["launchctl", "bootstrap"]) and self.after_kick:
            self.identities = [self.after_kick]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def writes(self):
        return [c for c in self.calls if c[:2] != ["launchctl", "list"]]


@pytest.fixture
def seam(monkeypatch, tmp_path):
    s = Seam()
    plist = tmp_path / f"{LABEL}.plist"
    plist.write_text("<plist/>")
    monkeypatch.setattr(gw, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(gw, "get_launchd_label", lambda: LABEL)
    monkeypatch.setattr(gw, "_launchd_domain", lambda: DOMAIN)
    monkeypatch.setattr(gw, "get_launchd_plist_path", lambda: plist)
    monkeypatch.setattr(gl.gateway_service_owner, "refuse_foreign_launchd_plist", lambda _v: None)
    monkeypatch.setattr(gw, "_reload_stale_launchd_definition", lambda: ("not_needed", None))
    monkeypatch.setattr(gw, "_gateway_identity", s.identity)
    monkeypatch.setattr(gw, "_request_gateway_self_restart", lambda pid: False)
    monkeypatch.setattr(gw, "_get_restart_exit_wait_budget", lambda: 1.0)
    monkeypatch.setattr(gw, "_graceful_restart_via_sigusr1", lambda pid, budget, **kw: s.graceful)
    monkeypatch.setattr(gw, "_launchctl_supervised_pid", lambda label: s.supervised)
    monkeypatch.setattr(gw, "_launchd_unsupported_marker_exists", lambda: False)
    monkeypatch.setattr("hermes_cli.update_cmd_drain_report.leave_restart_pending",
                        lambda pid, label, home=None, **kw: s.pending)
    monkeypatch.setattr("hermes_cli.update_cmd_posix_pause.is_left_pending", lambda pid: False)
    monkeypatch.setattr(gl, "LAUNCHD_SUCCESSOR_WAIT_S", 0.6)
    monkeypatch.setattr(gl.subprocess, "run", s.run)
    monkeypatch.setattr(handoff.subprocess, "run", s.run)

    def _forbidden(*a, **k):
        raise AssertionError(f"forced stop attempted: {a} {k}")

    monkeypatch.setattr(gw, "_escalate_wedged_gateway", _forbidden)
    monkeypatch.setattr(gw, "terminate_pid", _forbidden)
    monkeypatch.setattr(gw, "_wait_for_gateway_exit", _forbidden)
    monkeypatch.setattr(gl.os, "kill", _forbidden)
    yield s
    for call in s.calls:
        assert "-k" not in call, call
        assert call[:2] != ["launchctl", "bootout"], call


def test_drain_timeout_with_pending_confirmed_leaves_it_running(seam):
    seam.graceful, seam.pending = False, True
    assert gl.launchd_restart() == OLD[0]
    assert seam.writes() == []


def test_drain_timeout_without_pending_confirmation_stops_short_never_forces(seam):
    """The wedged / unsignalable case used to fall through to ``kickstart -k``."""
    seam.graceful, seam.pending = False, False
    with pytest.raises(gl.LaunchdRestartNotForced):
        gl.launchd_restart()
    assert seam.writes() == []


def test_wedged_probe_does_not_escalate(seam, monkeypatch):
    """No liveness probe gates a stop any more: a plain restart only ever sends SIGUSR1."""
    monkeypatch.setattr(gw, "probe_gateway_loop_liveness", lambda *a, **k: gw.GATEWAY_LOOP_WEDGED)
    seam.identities = [OLD, OLD, NEW]
    assert gl.launchd_restart() is None  # the tripwire on _escalate_wedged_gateway did not fire


def test_graceful_exit_then_fresh_successor_is_verified_by_gateway_identity(seam, capsys):
    seam.identities = [OLD, NEW]
    assert gl.launchd_restart() is None
    assert f"PID {NEW[0]}" in capsys.readouterr().out
    assert seam.writes() == []


def test_launchd_pid_differing_from_the_old_gateway_is_not_a_successor(seam):
    """launchd reports its osascript wrapper's PID (77), never the gateway's. The old check passed on
    77 != 4242 with no new gateway at all; now only a fresh gateway identity counts."""
    seam.identities = [OLD, None]
    seam.list_reply = (0, '{\n\t"PID" = 77;\n\t"LastExitStatus" = 0;\n};')
    with pytest.raises(gl.LaunchdRestartNotForced, match="unidentified|no gateway identity"):
        gl.launchd_restart()
    assert seam.writes() == []


def test_no_successor_and_unknown_launchd_state_never_starts_anything(seam):
    seam.identities = [OLD, None]
    seam.list_reply = (5, "")
    with pytest.raises(gl.LaunchdRestartNotForced, match="does not prove"):
        gl.launchd_restart()
    assert seam.writes() == []


def test_no_successor_with_a_revival_pending_waits_for_launchd_not_kickstart(seam):
    """Exit 75 with no PID yet: KeepAlive will revive it. Absence is not proven: no kickstart."""
    seam.identities = [OLD, None]
    seam.list_reply = (0, '{\n\t"LastExitStatus" = 19200;\n};')
    with pytest.raises(gl.LaunchdRestartNotForced):
        gl.launchd_restart()
    assert seam.writes() == []


def test_parked_label_gets_a_plain_kickstart_and_the_successor_is_verified(seam):
    seam.identities = [OLD, None]
    seam.after_kick = NEW
    assert gl.launchd_restart() is None
    assert seam.writes() == [["launchctl", "kickstart", TARGET]]


def test_no_gateway_and_unloaded_label_is_bootstrapped(seam):
    seam.identities = [None]
    seam.list_reply = (113, "")
    seam.after_kick = NEW
    assert gl.launchd_restart() is None
    assert seam.writes() == [["launchctl", "bootstrap", DOMAIN, str(gw.get_launchd_plist_path())]]


def test_no_gateway_identity_but_a_launchd_process_is_never_touched(seam):
    seam.identities = [None]
    seam.list_reply = (0, '{\n\t"PID" = 77;\n};')
    with pytest.raises(gl.LaunchdRestartNotForced):
        gl.launchd_restart()
    assert seam.writes() == []


def test_concurrent_reload_in_progress_blocks_the_cold_start(seam, tmp_path):
    """A reload helper holds the home's lock: the plain restart must not bootstrap/kickstart beside it."""
    seam.identities = [None]
    seam.list_reply = (113, "")
    held, release = threading.Event(), threading.Event()

    def _helper():
        with handoff.reload_lock(tmp_path):
            held.set()
            release.wait(10)

    t = threading.Thread(target=_helper)
    t.start()
    try:
        assert held.wait(5)
        with pytest.raises(gl.LaunchdRestartNotForced, match="reload is in progress"):
            gl.launchd_restart()
        assert seam.writes() == []
    finally:
        release.set()
        t.join(5)


def test_stale_plist_restart_reports_the_verified_handoff_result(seam, monkeypatch, tmp_path):
    monkeypatch.setattr(gw, "_reload_stale_launchd_definition", lambda: ("handed_off", "abc"))
    handoff._atomic_write_json(handoff.result_path(tmp_path), {
        "nonce": "abc", "status": "reloaded", "successor_pid": NEW[0]})
    assert gl.launchd_restart() is None
    assert seam.writes() == []  # the helper, not this CLI, touches launchd


def test_stale_plist_restart_failed_handoff_stops_short(seam, monkeypatch, tmp_path):
    monkeypatch.setattr(gw, "_reload_stale_launchd_definition", lambda: ("handed_off", "abc"))
    handoff._atomic_write_json(handoff.result_path(tmp_path), {
        "nonce": "abc", "status": "failed", "detail": "launchd state stayed unproven"})
    with pytest.raises(gl.LaunchdRestartNotForced, match="unproven"):
        gl.launchd_restart()


def test_stale_plist_restart_still_waiting_leaves_the_old_gateway_pending(seam, monkeypatch):
    monkeypatch.setattr(gw, "_reload_stale_launchd_definition", lambda: ("handed_off", "abc"))
    monkeypatch.setattr(handoff, "wait_for_result", lambda *a, **k: None)
    assert gl.launchd_restart() == OLD[0]
    assert seam.writes() == []


def test_stale_plist_of_an_unloaded_job_bootstrapped_in_place_is_verified_not_cold_started(seam, monkeypatch):
    """The refresh already loaded the new definition (nothing ran): the restart waits for that
    successor instead of treating launchd's fresh PID as an unidentified process."""
    monkeypatch.setattr(gw, "_reload_stale_launchd_definition", lambda: ("bootstrapped", None))
    seam.identities = [None, None, NEW]
    seam.list_reply = (0, '{\n\t"PID" = 77;\n};')
    assert gl.launchd_restart() is None
    assert seam.writes() == []


def test_stale_plist_of_an_unloaded_job_with_no_successor_stops_short(seam, monkeypatch):
    monkeypatch.setattr(gw, "_reload_stale_launchd_definition", lambda: ("bootstrapped", None))
    seam.identities = [None]
    with pytest.raises(gl.LaunchdRestartNotForced, match="no gateway appeared"):
        gl.launchd_restart()
    assert seam.writes() == []


def test_not_forced_is_a_called_process_error_so_callers_report_failure():
    err = gl.LaunchdRestartNotForced("nope")
    assert isinstance(err, gw.subprocess.CalledProcessError) and err.returncode == 1
