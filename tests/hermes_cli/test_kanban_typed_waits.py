"""R1 typed waits: ``schedule --until`` + the reconciler in ``recompute_ready``."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb._INITIALIZED_PATHS.discard(str(kb.kanban_db_path(board="default").resolve()))
    kb.init_db()
    return home


@pytest.fixture
def conn(kanban_home):
    with kbc.connect() as c:
        yield c


def _status(conn, tid):
    return conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()[0]


def test_parse_until_forms():
    assert kb.parse_until(None) is None
    assert kb.parse_until("  ") is None
    assert kb.parse_until("1800000000") == 1800000000
    assert kb.parse_until("+2h", now=1000) == 1000 + 7200
    assert kb.parse_until("+30m", now=0) == 1800
    assert kb.parse_until("2026-12-05T00:00:00+00:00") == 1796428800
    with pytest.raises(ValueError):
        kb.parse_until("tomorrowish")


def test_due_scheduled_card_is_released(conn):
    tid = kb.create_task(conn, title="timed", assignee="a")
    assert kb.schedule_task(conn, tid, reason="wait", until=int(time.time()) - 5)
    assert _status(conn, tid) == "scheduled"
    assert kb.recompute_ready(conn) == 1
    assert _status(conn, tid) == "ready"
    kinds = [r[0] for r in conn.execute("SELECT kind FROM task_events WHERE task_id = ?", (tid,))]
    assert "unblocked" in kinds and "wait_released" in kinds


def test_future_until_and_no_until_stay_scheduled(conn):
    future = kb.create_task(conn, title="future", assignee="a")
    untyped = kb.create_task(conn, title="untyped", assignee="a")
    kb.schedule_task(conn, future, until=int(time.time()) + 3600)
    kb.schedule_task(conn, untyped, reason="no exit")  # allowed: board invariants off by default
    assert kb.recompute_ready(conn) == 0
    assert _status(conn, future) == "scheduled"
    assert _status(conn, untyped) == "scheduled"
    assert kb.due_scheduled_count(conn) == 0


def test_released_card_regates_on_open_parents(conn):
    parent = kb.create_task(conn, title="parent", assignee="a")
    child = kb.create_task(conn, title="child", assignee="a", parents=[parent])
    assert _status(conn, child) == "todo"
    # force it ready then park it, as a schedule from a running phase would
    conn.execute("UPDATE tasks SET status='ready' WHERE id = ?", (child,))
    conn.commit()
    kb.schedule_task(conn, child, until=int(time.time()) - 1)
    kb.recompute_ready(conn)
    assert _status(conn, child) == "todo"  # parent still open: same re-gate as unblock


def test_untyped_waits_are_logged(conn, caplog):
    import logging
    tid = kb.create_task(conn, title="untyped", assignee="a")
    kb.schedule_task(conn, tid)
    kb._scheduled_wait_logged_at = 0.0
    with caplog.at_level(logging.INFO, logger=kb._log.name):
        kb.recompute_ready(conn)
    assert any("no 'until'" in r.getMessage() for r in caplog.records)


def test_cli_schedule_until_and_reason_flag(kanban_home):
    out = kc.run_slash("create 'cli timed'")
    tid = re.search(r"(t_[a-f0-9]+)", out).group(1)
    out2 = kc.run_slash(f"schedule {tid} --until +2h --reason 'park for later'")
    assert "Scheduled" in out2, out2
    c = kbc.connect()
    try:
        payload = json.loads(c.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'scheduled'", (tid,)).fetchone()[0])
    finally:
        c.close()
    assert payload["reason"] == "park for later"
    assert abs(payload["until"] - (time.time() + 7200)) < 60


def test_cli_reason_flag_after_greedy_ids(kanban_home):
    ids = [re.search(r"(t_[a-f0-9]+)", kc.run_slash(f"create 'g{i}'")).group(1) for i in range(2)]
    out = kc.run_slash(f"schedule {ids[0]} --ids {ids[1]} --reason 'kept via flag'")
    assert "cannot schedule" not in out, out
    c = kbc.connect()
    try:
        for tid in ids:
            payload = json.loads(c.execute(
                "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'scheduled'", (tid,)).fetchone()[0])
            assert payload["reason"] == "kept via flag"
    finally:
        c.close()


def test_cli_bad_until_is_rejected(kanban_home):
    tid = re.search(r"(t_[a-f0-9]+)", kc.run_slash("create 'bad'")).group(1)
    out = kc.run_slash(f"schedule {tid} --until nonsense")
    assert "cannot parse until" in out, out
    c = kbc.connect()
    try:
        assert _status(c, tid) != "scheduled"
    finally:
        c.close()
