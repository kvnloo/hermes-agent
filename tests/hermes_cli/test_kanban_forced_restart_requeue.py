"""A forced gateway restart must not spend a card's failure budget (t_b5830724).

Replay of 11-29 20:49:48 / 20:50:32 CST: ``pause_gateway_for_update(force=True)`` stopped the pc
and default gateways. Their managed kanban workers exited 130, each admission settled
``terminal/interrupted`` and the owner process that admitted it was gone. The next crash sweep
booked every card ``crashed``; the identical ``pid N exited with code 130 [owner admission settled
interrupted]`` fingerprints (>= 3 per tick) took the "systemic" branch (limit 1, sticky) and 18
cards landed ``blocked`` with ``gave_up``, including a card whose REVIEW run was killed.

The restart is the owner's act, not the card's fault: the card goes back to its source phase
(``ready`` / ``review``) without touching ``consecutive_failures``. Only when the owner itself
recorded a worker loss, or the owner is still alive (a user's Stop), or the same card keeps
being interrupted by restarts, does the ordinary breaker apply.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import psutil
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd

NOW = int(time.time())
HOST = kb._claimer_id().split(":", 1)[0]
FINGERPRINT = "6a232414-2dbf-40ab-a534-d9b71db05658:116|4162240"


def _absent_pid(base: int) -> int:
    pid = base
    while psutil.pid_exists(pid):
        pid += 1
    return pid


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    conn = kbc.connect()
    ledger = tmp_path / "state.db"
    with sqlite3.connect(ledger) as store:
        store.execute("CREATE TABLE session_admissions "
                      "(target_session_id TEXT, request_id TEXT, status TEXT, outcome TEXT)")
    yield _Board(conn, ledger)
    conn.close()


class _Board:
    _next_pid = 3_700_000

    def __init__(self, conn, ledger: Path):
        self.conn, self.ledger = conn, ledger
        # The gateway that admitted every worker; the forced restart replaced it.
        self.old_owner = _absent_pid(3_650_000)

    def _pid(self) -> int:
        pid = _absent_pid(_Board._next_pid)
        _Board._next_pid = pid + 1
        return pid

    def live_worker(self, tid: str, *, source: str = "ready", owner_pid=None,
                    admission=("terminal", "interrupted"), worker_lost=False) -> int:
        """A card whose managed worker the restart interrupted (exit 130, admission settled)."""
        if self.conn.execute("SELECT 1 FROM tasks WHERE id=?", (tid,)).fetchone() is None:
            self.conn.execute(
                "INSERT INTO tasks (id, title, assignee, status, created_at, priority) "
                "VALUES (?, ?, 'evolve', 'running', ?, 5)", (tid, tid, NOW - 3600))
        submitter, interpreter = self._pid(), self._pid()
        lock = f"{HOST}:{self.old_owner}"
        started = NOW - 120
        run_id = int(self.conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, claim_lock, claim_expires, worker_pid, started_at) "
            "VALUES (?, 'evolve', 'running', ?, ?, ?, ?)",
            (tid, lock, NOW + 900, submitter, started)).lastrowid)
        self.conn.execute(
            "UPDATE tasks SET status='running', claim_lock=?, claim_expires=?, worker_pid=?, "
            "worker_started_at=?, last_heartbeat_at=?, current_run_id=?, started_at=? WHERE id=?",
            (lock, NOW + 900, submitter, FINGERPRINT, NOW - 20, run_id, started, tid))
        claimed = {"lock": lock, "expires": NOW + 900, "run_id": run_id}
        if source == "review":
            claimed["source_status"] = "review"
        self.event(tid, run_id, "claimed", claimed, started)
        self.event(tid, run_id, "spawned", {"pid": submitter, "started_at": FINGERPRINT}, started)
        request_id = f'kanban:["default","{tid}",{run_id}]'
        session = f"sess-{tid}-{run_id}"
        self.event(tid, run_id, "owner_admitted",
                   {"db": str(self.ledger), "session_id": session, "request_id": request_id,
                    "pid": owner_pid or self.old_owner, "birth": 1795932523.784038}, started + 2)
        self.event(tid, run_id, "worker_bound",
                   {"pid": interpreter, "claim_lock": lock, "started_at": FINGERPRINT}, started + 5)
        if worker_lost:
            self.event(tid, run_id, "worker_lost",
                       {"reason": "managed_worker_failed", "claim_lock": lock, "run_id": run_id,
                        "pid": interpreter, "bound": True}, started + 60)
        self.event(tid, run_id, "worker_result",
                   {"pid": interpreter, "claim_lock": lock, "exit_code": 130,
                    "last_output": "Operation interrupted: waiting for model response (2.8s elapsed)."},
                   NOW - 10)
        with sqlite3.connect(self.ledger) as store:
            store.execute("INSERT INTO session_admissions VALUES (?, ?, ?, ?)",
                          (session, request_id, *admission))
        self.conn.commit()
        return run_id

    def event(self, tid, run, kind, payload, ts):
        self.conn.execute("INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
                          "VALUES (?, ?, ?, ?, ?)", (tid, run, kind, json.dumps(payload), ts))

    def state(self, tid):
        return dict(self.conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())

    def kinds(self, tid):
        return [r[0] for r in self.conn.execute(
            "SELECT kind FROM task_events WHERE task_id=? ORDER BY id", (tid,))]

    def tick(self):
        """One real dispatcher tick in the NEW gateway: reclaim + promotion, no spawn slot."""
        return kbd.dispatch_once(self.conn, max_spawn=0, stale_timeout_seconds=0)


def _assert_requeued(board, tid, phase):
    row = board.state(tid)
    assert row["status"] == phase, (tid, row["status"], row["last_failure_error"])
    assert row["consecutive_failures"] == 0
    assert (row["claim_lock"], row["worker_pid"]) == (None, None)
    assert "gave_up" not in board.kinds(tid)
    assert "crashed" not in board.kinds(tid)


def test_forced_restart_with_two_live_workers_requeues_both_without_a_failure(board):
    """The done-check: two live kanban workers, one of them a review run, one forced restart.
    Both go back to their phase on their own and the board has no gave_up / crashed."""
    board.live_worker("t_impl")
    board.live_worker("t_review", source="review")
    board.tick()
    _assert_requeued(board, "t_impl", "ready")
    _assert_requeued(board, "t_review", "review")
    run = dict(board.conn.execute(
        "SELECT * FROM task_runs WHERE task_id='t_impl' ORDER BY id DESC LIMIT 1").fetchone())
    assert run["outcome"] == "reclaimed"
    assert json.loads(run["metadata"])["owner_restart"] is True
    assert "gateway restart" in run["error"]


def test_two_forced_restarts_in_a_row_still_do_not_block_the_cards(board):
    """``DEFAULT_FAILURE_LIMIT`` is 2: under the old booking a second restart blocked both."""
    for _ in range(2):
        board.live_worker("t_impl")
        board.live_worker("t_review", source="review")
        board.tick()
    _assert_requeued(board, "t_impl", "ready")
    _assert_requeued(board, "t_review", "review")


def test_the_incident_shape_three_or_more_identical_exits_is_not_systemic(board):
    """11 identical exit-130 fingerprints in one tick took the systemic branch: limit 1, sticky."""
    for i in range(5):
        board.live_worker(f"t_{i}")
    board.tick()
    for i in range(5):
        _assert_requeued(board, f"t_{i}", "ready")


def test_a_users_stop_under_a_live_owner_still_counts(board):
    """The owner is still the same process: no restart happened, so the crash is the card's."""
    board.live_worker("t_stop", owner_pid=os.getpid())
    # A live owner whose birth matches: the receipt's identity rule must see "same process".
    from hermes_cli.process_identity import worker_birth
    board.conn.execute(
        "UPDATE task_events SET payload=json_set(payload, '$.birth', ?) WHERE task_id='t_stop' "
        "AND kind='owner_admitted'", (worker_birth(psutil.Process(os.getpid())),))
    board.conn.commit()
    board.tick()
    row = board.state("t_stop")
    assert row["consecutive_failures"] == 1
    assert "crashed" in board.kinds("t_stop")


def test_a_worker_loss_the_owner_recorded_still_counts(board):
    """``worker_lost`` is the owner saying the worker died under it, not that it stopped it."""
    board.live_worker("t_lost", worker_lost=True)
    board.tick()
    assert board.state("t_lost")["consecutive_failures"] == 1
    assert "crashed" in board.kinds("t_lost")


def test_a_card_that_keeps_getting_restarted_falls_back_to_the_breaker(board):
    """A card whose own work restarts its gateway (t_1573134a's shape) must not loop forever."""
    for _ in range(kbd.OWNER_RESTART_REQUEUE_LIMIT):
        board.live_worker("t_loop")
        board.tick()
        assert board.state("t_loop")["consecutive_failures"] == 0
    for _ in range(kbd.DEFAULT_FAILURE_LIMIT):
        board.live_worker("t_loop")
        board.tick()
    row = board.state("t_loop")
    assert row["status"] == "blocked"
    assert "gave_up" in board.kinds("t_loop")
