"""hermes_cli.evd_bridge: the one fail-soft door from Hermes to hermes-evd."""
from __future__ import annotations

import errno
import json
import logging
import os
import time

import pytest

from hermes_cli import evd_bridge as eb
from tests.hermes_cli.evd_fixtures import FakeVfs, evd_on, reset_bridge  # noqa: F401


# ----------------------------------------------------------------------------- off means off

def test_off_under_the_test_sandbox_unless_opted_in(monkeypatch):
    monkeypatch.delenv("HERMES_EVD", raising=False)
    monkeypatch.setenv("HERMES_TEST_ISOLATION", "1")
    assert eb.enabled() is False
    monkeypatch.setenv("HERMES_EVD", "1")
    assert eb.enabled() is True


def test_hermes_evd_0_turns_every_hook_off(evd_on, monkeypatch):
    monkeypatch.setenv("HERMES_EVD", "0")
    reset_bridge()
    assert eb.config() is None
    assert eb.evd("disk") is None


def test_missing_config_means_old_behaviour_everywhere(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_EVD", "1")
    monkeypatch.setenv("HERMES_EVD_CONFIG", str(tmp_path / "nope.json"))
    reset_bridge()
    assert eb.config() is None
    assert eb.emit_disk_full(tmp_path / "x", 1, OSError(errno.ENOSPC, "full")) is False
    assert eb.admission_hold("t_1") is None
    assert eb.breaker_admit("t_1", "profile:a") is True
    assert eb.breaker_exit("t_1", "profile:a", 75) is None
    assert eb.wait_parked("t_1", lambda: (0, 0)) is None
    assert eb.dispatch_hold_reason() is None
    assert eb.drain_before_restart(lambda: 5, timeout_s=0) is True
    assert eb.approval_receipt("ls", str(tmp_path)) is None
    assert eb.approval_park("ls", str(tmp_path), "t_1") is None
    assert eb.done_gate("t_1", "x", ["false"], cwd=str(tmp_path)) is None
    eb.card_terminal("t_1", str(tmp_path))  # no exception, nothing spawned


def test_missing_evd_repo_means_old_behaviour(evd_on, monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_EVD_ROOT", str(tmp_path / "no-repo"))
    monkeypatch.setattr(eb.sys, "path", [p for p in eb.sys.path if "hermes-evd" not in p])
    for name in [m for m in eb.sys.modules if m == "evd" or m.startswith("evd.")]:
        monkeypatch.delitem(eb.sys.modules, name)
    assert eb.evd("disk") is None
    assert eb.admission_hold("t_1") is None


def test_a_raising_evd_call_is_swallowed(evd_on, monkeypatch):
    def boom(_name):
        raise RuntimeError("evd exploded")
    monkeypatch.setattr(eb, "evd", boom)
    assert eb.breaker_admit("t_1", "profile:a") is True
    assert eb.admission_hold("t_1") is None
    assert eb.dispatch_hold_reason() is None


# ----------------------------------------------------------------------------- 1. disk full

def test_disk_full_drops_an_enospc_event_for_the_watcher(evd_on, tmp_path):
    cfg, _ = evd_on
    assert eb.emit_disk_full(tmp_path / "j.json", 10, OSError(errno.ENOSPC, "full")) is True
    names = os.listdir(cfg["events_dir"])
    assert len(names) == 1 and names[0].startswith("enospc-")
    rec = json.loads(open(os.path.join(cfg["events_dir"], names[0])).read())
    assert rec["errno"] == errno.ENOSPC and rec["source"] == "hermes"


def test_other_os_errors_are_not_disk_full(evd_on, tmp_path):
    cfg, _ = evd_on
    assert eb.emit_disk_full(tmp_path / "j", 1, OSError(errno.EACCES, "no")) is False
    assert os.listdir(cfg["events_dir"]) == []


# ----------------------------------------------------------------------------- 2. admission

def test_admission_holds_once_and_releases_on_space(evd_on, monkeypatch, caplog):
    vfs = FakeVfs(2.0)
    monkeypatch.setattr(eb, "_statvfs", vfs)
    with caplog.at_level(logging.WARNING, logger="hermes_cli.evd_bridge"):
        assert "held" in eb.admission_hold("t_a")
        assert "held" in eb.admission_hold("t_a")
        assert "held" in eb.admission_hold("t_a")
    holds = [r for r in caplog.records if "holding t_a" in r.getMessage()]
    assert len(holds) == 1  # one log line per hold, not per tick
    vfs.pct = 10.0
    assert eb.admission_hold("t_a") is None
    assert eb._held_disk == set()


def test_admission_reclaimed_event_releases_held_claims(evd_on, monkeypatch):
    cfg, _ = evd_on
    vfs = FakeVfs(1.0)
    monkeypatch.setattr(eb, "_statvfs", vfs)
    assert eb.admission_hold("t_a") is not None
    vfs.pct = 50.0
    time.sleep(0.01)
    open(os.path.join(cfg["events_dir"], "reclaimed-1-1.json"), "w").write("{}")
    assert eb.admission_hold("t_b") is None  # a new card sees the space event...
    assert eb._held_disk == set()             # ...and the held one was released with it


def test_admission_floor_comes_from_config(evd_on, monkeypatch):
    _, write = evd_on
    write(admission_floor_pct=20.0)
    monkeypatch.setattr(eb, "_statvfs", FakeVfs(10.0))
    assert "20%" in eb.admission_hold("t_a")


# ----------------------------------------------------------------------------- 3. breakers

def test_rate_limit_parks_the_seat_until_success(evd_on):
    assert eb.breaker_exit("t_a", "profile:x", 75, "429 slow down", cooldown_s=300) == "parked"
    assert eb.breaker_admit("t_b", "profile:x") is False
    assert eb.breaker_admit("t_c", "profile:other") is True
    eb.breaker_success("t_a", "profile:x")
    assert eb.breaker_admit("t_b", "profile:x") is True


def test_third_rate_limit_blocks_the_card(evd_on):
    assert eb.breaker_exit("t_a", "profile:x", 75, "429") == "parked"
    assert eb.breaker_exit("t_a", "profile:x", 75, "429") == "parked"
    assert eb.breaker_exit("t_a", "profile:x", 75, "429") == "blocked"
    # blocked cards leave the books: an unblock starts fresh
    assert eb.breaker_exit("t_a", "profile:x", 75, "429") == "parked"


def test_breaker_closes_lazily_after_reset_at(evd_on, monkeypatch):
    eb.breaker_exit("t_a", "profile:x", 75, "429", cooldown_s=60)
    assert eb.breaker_admit("t_a", "profile:x") is False
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 61)
    assert eb.breaker_admit("t_a", "profile:x") is True


def test_routing_change_closes_every_breaker(evd_on, tmp_path):
    _, write = evd_on
    routing = tmp_path / "routing.json"
    routing.write_text("{}")
    write(routing_json=str(routing))
    eb.breaker_exit("t_a", "profile:x", 75, "429", cooldown_s=3600)
    assert eb.breaker_admit("t_a", "profile:x") is False
    os.utime(routing, (time.time() + 5, time.time() + 5))
    assert eb.breaker_admit("t_a", "profile:x") is True


def test_breaker_state_survives_processes(evd_on):
    cfg, _ = evd_on
    eb.breaker_exit("t_a", "profile:x", 75, "429", cooldown_s=300)
    data = json.loads(open(os.path.join(cfg["state_dir"], "breakers.json")).read())
    assert "profile:x" in data["open"] and data["attempts"]["t_a"] == 1


# ----------------------------------------------------------------------------- 4. waits

def test_parked_card_stays_parked_until_activity(evd_on):
    eb.wait_park("t_a", "pr:kvnloo/home#262", "active_pr", activity=(5, 1))
    assert eb.wait_parked("t_a", lambda: (5, 1)) == "active_pr"
    assert eb.wait_parked("t_a", lambda: (6, 1)) is None   # new event wakes it
    assert eb.wait_parked("t_a", lambda: (6, 1)) is None   # and it is no longer parked


def test_external_fire_releases_the_card(evd_on):
    cfg, _ = evd_on
    eb.wait_park("t_a", "pr:kvnloo/home#262", "active_pr", activity=(1, 1))
    w = eb.evd("waits").Waits(os.path.join(cfg["state_dir"], "waits.json"))
    assert w.fire("pr:kvnloo/home#262") == ["t_a"]
    assert eb.wait_parked("t_a", lambda: (1, 1)) is None


def test_file_key_fires_on_mtime_change(evd_on, tmp_path):
    cred = tmp_path / "auth.json"
    cred.write_text("{}")
    eb.wait_park("t_a", f"file:{cred}", "blocker_auth", activity=(1, 1))
    eb.wait_park("t_b", f"file:{cred}", "blocker_auth", activity=(1, 1))
    assert eb.wait_parked("t_a", lambda: (1, 1)) == "blocker_auth"
    os.utime(cred, (time.time() + 5, time.time() + 5))
    assert eb.wait_parked("t_a", lambda: (1, 1)) is None
    assert eb.wait_parked("t_b", lambda: (1, 1)) is None  # the key woke every card on it


def test_park_expires(evd_on):
    eb.wait_park("t_a", "pr:o/r#1", "active_pr", activity=(1, 1), until=time.time() - 1)
    assert eb.wait_parked("t_a", lambda: (1, 1)) is None


# ----------------------------------------------------------------------------- 5. gateway gate + drain

def test_restart_marker_holds_spawns_and_stale_marker_is_dropped(evd_on):
    cfg, _ = evd_on
    marker = os.path.join(cfg["state_dir"], "restart-pending.json")
    json.dump({"pid": os.getpid(), "until": time.time() + 60}, open(marker, "w"))
    assert "restart pending" in eb.dispatch_hold_reason()
    json.dump({"pid": os.getpid(), "until": time.time() - 1}, open(marker, "w"))
    assert eb.dispatch_hold_reason() is None
    assert not os.path.exists(marker)


def test_gateway_down_holds_spawns_for_this_home_only(evd_on, tmp_path):
    from hermes_constants import get_hermes_home
    cfg, write = evd_on
    pid_file = get_hermes_home() / "gateway.pid"
    write(gateway_pid_file=str(pid_file))
    if pid_file.exists():
        pid_file.unlink()
    assert "gateway down" in eb.dispatch_hold_reason()
    pid_file.write_text(json.dumps({"pid": os.getppid()}))
    assert eb.dispatch_hold_reason() is None
    time.sleep(0.01)
    open(os.path.join(cfg["events_dir"], "gateway-down-1-1.json"), "w").write("{}")
    assert "gateway down" in eb.dispatch_hold_reason()
    # another home's gateway is none of this dispatcher's business
    write(gateway_pid_file=str(tmp_path / "elsewhere" / "gateway.pid"))
    assert eb.dispatch_hold_reason() is None
    pid_file.unlink()


def test_drain_waits_for_inflight_zero(evd_on):
    cfg, _ = evd_on
    marker = os.path.join(cfg["state_dir"], "restart-pending.json")
    counts = iter([2, 2, 1, 0])
    seen = []

    def inflight():
        n = next(counts)
        seen.append(os.path.exists(marker))
        return n

    assert eb.drain_before_restart(inflight, timeout_s=5, poll_s=0, say=lambda _m: None) is True
    assert all(seen) and not os.path.exists(marker)


def test_drain_times_out(evd_on):
    assert eb.drain_before_restart(lambda: 1, timeout_s=0.05, poll_s=0.01, say=lambda _m: None) is False


# ----------------------------------------------------------------------------- 6. approvals

def test_timeout_is_persisted_and_a_receipt_answers_the_retry(evd_on, tmp_path):
    cfg, _ = evd_on
    status, rid = eb.approval_park("rm -rf build", str(tmp_path), "t_a", reason="dangerous")
    assert status == "pending"
    rec = json.loads(open(os.path.join(cfg["approvals_dir"], "pending", rid + ".json")).read())
    assert rec["task"] == "t_a" and rec["argv"] == ["rm", "-rf", "build"]
    assert eb.approval_receipt("rm -rf build", str(tmp_path)) is None
    eb.evd("approvals").Ledger(cfg["approvals_dir"]).grant(rid, by="kevin")
    assert eb.approval_receipt("rm -rf build", str(tmp_path)) == rid
    assert eb.approval_receipt("rm -rf build", str(tmp_path)) is None  # one shot


def test_receipt_is_bound_to_the_exact_command(evd_on, tmp_path):
    cfg, _ = evd_on
    _, rid = eb.approval_park("rm -rf build", str(tmp_path), "t_a")
    eb.evd("approvals").Ledger(cfg["approvals_dir"]).grant(rid, by="kevin")
    assert eb.approval_receipt("rm -rf /", str(tmp_path)) is None


# ----------------------------------------------------------------------------- 7. done gate

def _py(code):
    import sys
    return [sys.executable, "-c", code]


def test_done_gate_passes_a_matching_check(evd_on, tmp_path):
    rec = eb.done_gate("t_a", "opened 13 PRs", _py("print('13 open')"), cwd=str(tmp_path))
    assert rec["rc"] == 0


@pytest.mark.parametrize("summary,check,block,force,why", [
    ("opened 19 PRs", "print('13 open')", None, False, "19"),
    ("tests pass", "import sys; sys.exit(3)", None, False, "exited 3"),
    ("done", "print(1)", "waiting on Kevin", False, "open block"),
    ("done", "print(1)", None, True, "receipt"),
])
def test_done_gate_refuses_false_done(evd_on, tmp_path, summary, check, block, force, why):
    with pytest.raises(eb.DoneRefused, match=why):
        eb.done_gate("t_a", summary, _py(check), cwd=str(tmp_path), open_block=block, force=force)


# ----------------------------------------------------------------------------- 8. card terminal

def test_card_terminal_is_fire_and_forget(evd_on, monkeypatch, tmp_path):
    calls = []

    class P:
        def __init__(self, argv, **kw):
            calls.append((argv, kw))

    monkeypatch.setattr(eb.subprocess, "Popen", P)
    eb.card_terminal("t_a", str(tmp_path))
    argv, kw = calls[0]
    assert argv[1:4] == ["-I", str(eb.os.path.join(os.environ["HERMES_EVD_ROOT"], "bin", "evd")), "card-terminal"]
    assert argv[-2:] == ["t_a", str(tmp_path)]
    assert kw["start_new_session"] is True and kw["stdout"] is eb.subprocess.DEVNULL
