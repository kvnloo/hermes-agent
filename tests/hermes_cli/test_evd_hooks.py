"""The 8 evd hooks wired into Hermes: each one acts while evd is on, and is a no-op when it is off."""
from __future__ import annotations

import errno
import json
import os
import sys
from pathlib import Path

import pytest

from hermes_cli import evd_bridge as eb
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from tests.hermes_cli.evd_fixtures import FakeVfs, evd_on, reset_bridge  # noqa: F401


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _events(conn, tid, kind):
    return conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = ?", (tid, kind)).fetchall()


def _spawner(spawned):
    return lambda task, ws, **kw: spawned.append(task.id) or 4242


# ----------------------------------------------------------------------------- 1. ENOSPC in the session store

def _full_disk_once(monkeypatch):
    import utils
    real = utils.atomic_write_bytes
    state = {"full": True}

    def write(*a, **kw):
        if state["full"]:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(*a, **kw)

    monkeypatch.setattr(utils, "atomic_write_bytes", write)
    return state


def test_enospc_keeps_the_turn_retryable(evd_on, tmp_path, monkeypatch):
    from agent.runtime_session_store import RuntimeSessionStore, WorkerPersistenceError
    cfg, _ = evd_on
    store = RuntimeSessionStore(lambda *a, **k: {}, {"session_id": "s"}, tmp_path / "private")
    disk = _full_disk_once(monkeypatch)
    try:
        with pytest.raises(WorkerPersistenceError, match="disk_full"):
            store.queue_token_counts("s", input_tokens=1)
        assert store.failure is None  # not latched
        assert any(n.startswith("enospc-") for n in os.listdir(cfg["events_dir"]))
        disk["full"] = False  # space is back
        store.queue_token_counts("s", input_tokens=2)
        assert store.journal["next_sequence"] == 2
    finally:
        store.close()


def test_enospc_without_evd_is_unchanged(tmp_path, monkeypatch):
    from agent.runtime_session_store import RuntimeSessionStore
    monkeypatch.setenv("HERMES_EVD", "0")
    store = RuntimeSessionStore(lambda *a, **k: {}, {"session_id": "s"}, tmp_path / "private")
    _full_disk_once(monkeypatch)
    try:
        with pytest.raises(OSError, match="No space"):
            store.queue_token_counts("s", input_tokens=1)
        assert store.failure  # latched, exactly as before
    finally:
        store._outbox_owner.close()


# ----------------------------------------------------------------------------- 2. disk admission

def test_claim_below_floor_is_held_then_released(evd_on, kanban_home, all_assignees_spawnable, monkeypatch):
    vfs = FakeVfs(1.0)
    monkeypatch.setattr(eb, "_statvfs", vfs)
    spawned: list = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="alice")
        for _ in range(3):
            res = kbd.dispatch_once(conn, spawn_fn=_spawner(spawned))
            assert res.claim_deferred and "space event" in res.claim_deferred[0][1]
        assert len(_events(conn, tid, "claim_deferred")) == 1  # one row per hold, not per tick
        vfs.pct = 40.0
        kbd.dispatch_once(conn, spawn_fn=_spawner(spawned))
    assert spawned == [tid]


# ----------------------------------------------------------------------------- 3. seat breaker

def _rate_limited(conn, tid, assignee="alice"):
    sweep = kbd._CrashSweep(rate_limited=[tid], exited_hook_payloads=[{"task_id": tid, "assignee": assignee}])
    return kbd._evd_book_rate_limits(conn, sweep, board=None)


def test_exit_75_parks_the_seat_and_success_closes_it(evd_on, kanban_home, all_assignees_spawnable):
    spawned: list = []
    with kbc.connect() as conn:
        a = kb.create_task(conn, title="a", assignee="alice")
        b = kb.create_task(conn, title="b", assignee="alice")
        assert _rate_limited(conn, a) == []
        res = kbd.dispatch_once(conn, spawn_fn=_spawner(spawned))
        assert spawned == [] and {r for _, r in res.respawn_guarded} == {"seat_breaker_open"}
        other = kb.create_task(conn, title="c", assignee="bob")
        kbd.dispatch_once(conn, spawn_fn=_spawner(spawned))
        assert spawned == [other]  # another seat is not affected
        kb.complete_task(conn, other, result="ok", force=True)  # a success on... bob, not alice
        kbd.dispatch_once(conn, spawn_fn=_spawner(spawned))
        assert a not in spawned
        eb.breaker_success("x", "profile:alice")
        kbd.dispatch_once(conn, spawn_fn=_spawner(spawned))
        assert a in spawned or b in spawned


def test_third_rate_limit_blocks_the_card_with_the_message(evd_on, kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="a", assignee="alice")
        assert _rate_limited(conn, tid) == []
        assert _rate_limited(conn, tid) == []
        assert _rate_limited(conn, tid) == [tid]
        row = conn.execute("SELECT status, last_failure_error FROM tasks WHERE id = ?", (tid,)).fetchone()
    assert row["status"] == "blocked" and "evd breaker" in row["last_failure_error"]


def test_breaker_is_a_noop_without_evd(kanban_home, monkeypatch):
    monkeypatch.setenv("HERMES_EVD", "0")
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="a", assignee="alice")
        for _ in range(4):
            assert _rate_limited(conn, tid) == []


# ----------------------------------------------------------------------------- 4. wait keys

@pytest.fixture(autouse=True)
def _pr_state_unknown(monkeypatch):
    """Where the dispatcher resolves PR state (gh), keep it offline: unknown -> active_pr."""
    monkeypatch.setattr(kbd, "resolve_pr", lambda url: (None, None), raising=False)


def test_active_pr_card_is_parked_not_re_evaluated(evd_on, kanban_home, all_assignees_spawnable, monkeypatch):
    calls = []
    real = kbd.check_respawn_guard
    monkeypatch.setattr(kbd, "check_respawn_guard", lambda *a, **k: calls.append(a[1]) or real(*a, **k))
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="a", assignee="alice")
        kb.add_comment(conn, tid, "alice", "opened https://github.com/kvnloo/home/pull/262")
        for _ in range(4):
            res = kbd.dispatch_once(conn, spawn_fn=_spawner([]))
            assert res.respawn_guarded == [(tid, "active_pr")]
        assert len(_events(conn, tid, "respawn_guarded")) == 1
        guard_calls = calls.count(tid)
        kb.add_comment(conn, tid, "kevin", "still waiting")  # activity wakes it
        kbd.dispatch_once(conn, spawn_fn=_spawner([]))
        assert calls.count(tid) == guard_calls + 1
    meta = json.load(open(os.path.join(evd_on[0]["state_dir"], "waits-meta.json")))
    assert meta[tid]["key"] == "pr:kvnloo/home#262"


def test_active_pr_without_evd_writes_every_tick(kanban_home, all_assignees_spawnable, monkeypatch):
    monkeypatch.setenv("HERMES_EVD", "0")
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="a", assignee="alice")
        kb.add_comment(conn, tid, "alice", "opened https://github.com/kvnloo/home/pull/262")
        for _ in range(3):
            kbd.dispatch_once(conn, spawn_fn=_spawner([]))
        assert len(_events(conn, tid, "respawn_guarded")) == 3


# ----------------------------------------------------------------------------- 5. gateway gate + drain

def test_no_spawns_while_a_restart_drains(evd_on, kanban_home, all_assignees_spawnable):
    cfg, _ = evd_on
    marker = os.path.join(cfg["state_dir"], "restart-pending.json")
    json.dump({"pid": os.getpid(), "until": 4e9}, open(marker, "w"))
    spawned: list = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="a", assignee="alice")
        kbd.dispatch_once(conn, spawn_fn=_spawner(spawned))
        assert spawned == []
        os.unlink(marker)
        kbd.dispatch_once(conn, spawn_fn=_spawner(spawned))
    assert spawned == [tid]


def test_restart_refuses_when_the_drain_times_out(monkeypatch):
    from types import SimpleNamespace
    from hermes_cli import gateway as gw
    monkeypatch.setattr(eb, "drain_before_restart", lambda fn: False)
    with pytest.raises(SystemExit):
        gw._drain_kanban_before_restart(SimpleNamespace(interrupt=False, force=False))
    gw._drain_kanban_before_restart(SimpleNamespace(interrupt=True, force=False))  # --yes skips


def test_inflight_excludes_the_calling_card(kanban_home, monkeypatch):
    from hermes_cli import gateway as gw
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="a", assignee="alice")
        conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (tid,))
        conn.commit()
    assert gw._kanban_inflight() == 1
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    assert gw._kanban_inflight() == 0


# ----------------------------------------------------------------------------- 6. approval timeout

def _decide(monkeypatch, notified):
    from tools import approval as mod
    from tools import approval_gateway_wait as wait_mod
    mod._gateway_queues.clear()
    monkeypatch.setattr(wait_mod._ctx, "_fire_approval_hook", lambda name, **kw: None)
    monkeypatch.setattr(wait_mod._ctx, "_get_approval_timeout", lambda: 0)
    data = {"command": "rm -rf build", "description": "d", "pattern_key": "k", "pattern_keys": ["k"]}
    return wait_mod._await_gateway_decision("evd-sess", notified.append, data, identity="rm -rf build")


def test_timeout_is_saved_and_kevins_receipt_answers_the_retry(evd_on, monkeypatch, tmp_path):
    cfg, _ = evd_on
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_evd1")
    monkeypatch.chdir(tmp_path)
    notified: list = []
    first = _decide(monkeypatch, notified)
    assert first["resolved"] is False and first["evd_pending"]
    assert "kanban_block" in first["reason"]
    eb.evd("approvals").Ledger(cfg["approvals_dir"]).grant(first["evd_pending"], by="kevin")
    second = _decide(monkeypatch, notified)
    assert second["resolved"] is True and second["choice"] == "once"
    assert len(notified) == 1  # the retry needed no new prompt


def test_timeout_outside_kanban_or_without_evd_is_a_plain_deny(evd_on, monkeypatch, tmp_path):
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.chdir(tmp_path)
    d = _decide(monkeypatch, [])
    assert d["resolved"] is False and "evd_pending" not in d
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_evd1")
    monkeypatch.setenv("HERMES_EVD", "0")
    d = _decide(monkeypatch, [])
    assert d["resolved"] is False and "evd_pending" not in d


# ----------------------------------------------------------------------------- 7. done gate

def _check(code):
    return [sys.executable, "-c", code]


def test_done_gate_refuses_a_summary_the_check_contradicts(evd_on, kanban_home, tmp_path):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="a", assignee="alice")
        with pytest.raises(kb.DoneGateRefused, match="19"):
            kb.complete_task(conn, tid, summary="19 PRs wait",
                             metadata={"check": _check("print('13 open')"), "check_cwd": str(tmp_path)})
        assert conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()[0] == "ready"
        assert len(_events(conn, tid, "completion_blocked_done_gate")) == 1
        with pytest.raises(kb.DoneGateRefused, match="receipt"):
            kb.complete_task(conn, tid, summary="13 PRs wait", force=True,
                             metadata={"check": _check("print('13 open')"), "check_cwd": str(tmp_path)})
        assert kb.complete_task(conn, tid, summary="13 PRs wait",
                                metadata={"check": _check("print('13 open')"), "check_cwd": str(tmp_path)})


def test_done_gate_refuses_a_failing_check(evd_on, kanban_home, tmp_path):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="a", assignee="alice")
        with pytest.raises(kb.DoneGateRefused, match="exited 1"):
            kb.complete_task(conn, tid, summary="tests pass",
                             metadata={"check": _check("raise SystemExit(1)"), "check_cwd": str(tmp_path)})


def test_no_check_means_unchanged_completion(evd_on, kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="a", assignee="alice")
        assert kb.complete_task(conn, tid, summary="19 PRs wait")


# ----------------------------------------------------------------------------- 8. card terminal

def test_complete_and_archive_hand_the_worktree_to_card_terminal(evd_on, kanban_home, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(eb, "card_terminal", lambda task, ws: calls.append((task, ws)))
    with kbc.connect() as conn:
        wt = tmp_path / "wt-a"
        wt.mkdir()
        a = kb.create_task(conn, title="a", assignee="alice", workspace_kind="worktree", workspace_path=str(wt))
        b = kb.create_task(conn, title="b", assignee="alice", workspace_kind="worktree", workspace_path=str(wt))
        c = kb.create_task(conn, title="c", assignee="alice")  # scratch: not a worktree
        kb.complete_task(conn, a, summary="done")
        kb.archive_task(conn, b)
        kb.complete_task(conn, c, summary="done")
    assert calls == [(a, str(wt)), (b, str(wt))]
