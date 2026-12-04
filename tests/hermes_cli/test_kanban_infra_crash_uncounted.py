"""A worker the HOST killed must not spend the card's failure budget (t_0f0cc0e1, t_13892cb1).

Replay of 12-04 01:48-03:00 CST on Studio: the default gateway sat in "restart pending; holding new
spawns" for ~70 min while an update ran. Workers that met it died with ``Kanban owner refused:
Kanban owner silent for 185s: Gateway draining: update_paused``; after the restart four z0-judge
cards gave_up at failures=1 on ``Kanban owner refused: Kanban execution unknown; retained by owner``.
Identical lines from many cards then looked "systemic" (limit 1, sticky). Each is the owner's
failure, not the card's: the card goes back to ``ready`` with ``consecutive_failures`` untouched,
spaced by an exponential ``infrastructure_cooldown``, and only past ``INFRA_REQUEUE_LIMIT`` in the
window does the ordinary breaker apply again.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import psutil
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd

HOST_LINES = [
    "Kanban owner refused: Kanban owner silent for 185s: Gateway draining: update_paused",
    "Kanban owner refused: Kanban execution unknown; retained by owner",
    "Kanban owner refused: Kanban owner silent for 215s: Gateway starting: deadline 30s",
    "hermes: a source update is unfinished; refusing to start (run hermes update)",
]


def _absent_pid(base: int) -> int:
    while psutil.pid_exists(base):
        base += 1
    return base


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    c = kbc.connect()
    yield c
    c.close()


_pids = [3_800_000]


def _dead_running(conn, monkeypatch, tid: str, output: str) -> None:
    """A card whose worker died after printing ``output`` (claim held by this host)."""
    kb.claim_task(conn, tid)
    pid = _absent_pid(_pids[0])
    _pids[0] = pid + 1
    conn.execute("UPDATE tasks SET worker_pid=? WHERE id=?", (pid, tid))
    conn.execute("UPDATE task_runs SET worker_pid=? WHERE id=(SELECT current_run_id FROM tasks WHERE id=?)",
                 (pid, tid))
    conn.commit()
    _OUTPUTS[tid] = output


_OUTPUTS: dict[str, str] = {}


@pytest.fixture
def board(conn, monkeypatch):
    """The worker's last output as the sweep reads it (its log tail), served from ``_OUTPUTS``."""
    _OUTPUTS.clear()
    monkeypatch.setattr(kbd, "_worker_final_output",
                        lambda task_id, board=None, limit=None: _OUTPUTS.get(task_id, ""))
    yield conn


def _new(conn, title):
    return kb.create_task(conn, title=title, assignee="a")


def _tick(conn):
    return kbd.dispatch_once(conn, max_spawn=0, stale_timeout_seconds=0)


def _state(conn, tid):
    return dict(conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())


def _kinds(conn, tid):
    return [r[0] for r in conn.execute("SELECT kind FROM task_events WHERE task_id=? ORDER BY id", (tid,))]


@pytest.mark.parametrize("line", HOST_LINES)
def test_host_crash_leaves_failures_unchanged_and_card_ready(board, monkeypatch, line):
    tid = _new(board, "victim")
    _dead_running(board, monkeypatch, tid, f"working...\n{line}\n")
    _tick(board)
    row = _state(board, tid)
    assert row["status"] == "ready", (row["status"], row["last_failure_error"])
    assert row["consecutive_failures"] == 0
    assert "gave_up" not in _kinds(board, tid)
    run = board.execute("SELECT outcome, metadata FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1",
                        (tid,)).fetchone()
    assert run["outcome"] == "crashed"
    assert json.loads(run["metadata"]).get("infrastructure") is True
    assert kbd.check_respawn_guard(board, tid) == "infrastructure_cooldown"


def test_many_cards_one_host_failure_is_not_systemic(board, monkeypatch):
    """Five cards dying of the same drain line in one tick: none blocks, none counts."""
    tids = [_new(board, f"c{i}") for i in range(5)]
    for tid in tids:
        _dead_running(board, monkeypatch, tid, HOST_LINES[0])
    _tick(board)
    for tid in tids:
        row = _state(board, tid)
        assert (row["status"], row["consecutive_failures"]) == ("ready", 0)


def test_card_crash_still_counts(board, monkeypatch):
    """Model prose that merely mentions the words is not the submitter's own line."""
    tid = _new(board, "own fault")
    _dead_running(board, monkeypatch, tid, "Traceback ... ValueError: the update_paused flag was wrong")
    _tick(board)
    assert _state(board, tid)["consecutive_failures"] == 1


def test_infra_requeue_is_bounded(board, monkeypatch):
    """Past INFRA_REQUEUE_LIMIT host crashes in the window the ordinary breaker counts again."""
    tid = _new(board, "always dies")
    for _ in range(kbd.INFRA_REQUEUE_LIMIT):
        _dead_running(board, monkeypatch, tid, HOST_LINES[1])
        _tick(board)
        assert _state(board, tid)["consecutive_failures"] == 0
    _dead_running(board, monkeypatch, tid, HOST_LINES[1])
    _tick(board)
    assert _state(board, tid)["consecutive_failures"] == 1


def test_infra_cooldown_doubles(board, monkeypatch):
    monkeypatch.setattr(kb, "_resolve_rate_limit_cooldown_seconds", lambda: 100)
    tid = _new(board, "backoff")
    _dead_running(board, monkeypatch, tid, HOST_LINES[0])
    _tick(board)
    _dead_running(board, monkeypatch, tid, HOST_LINES[0])
    _tick(board)
    # Two infra crashes -> 200 s backoff: 150 s after the last one it still holds.
    board.execute("UPDATE task_runs SET ended_at = ended_at - 150 WHERE task_id=?", (tid,))
    board.commit()
    assert kbd.check_respawn_guard(board, tid) == "infrastructure_cooldown"
    board.execute("UPDATE task_runs SET ended_at = ended_at - 100 WHERE task_id=?", (tid,))
    board.commit()
    assert kbd.check_respawn_guard(board, tid) is None
