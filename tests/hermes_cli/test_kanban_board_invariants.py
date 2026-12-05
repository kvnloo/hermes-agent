"""Board invariants enforced where cards are written (``kanban.enforce_board_invariants``).

1. No unassigned ``ready``: the dispatcher never claims such a card, so it
   lands in ``triage`` (unless ``kanban.default_assignee`` stamps it).
2. Every ``scheduled`` card has a wake: a typed ``until`` or an unfinished parent.
"""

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
    monkeypatch.setattr(kb, "_kanban_config", lambda: {"enforce_board_invariants": True})
    kb._INITIALIZED_PATHS.discard(str(kb.kanban_db_path(board="default").resolve()))
    kb.init_db()
    return home


@pytest.fixture
def conn(kanban_home):
    with kbc.connect() as c:
        yield c


def _status(conn, tid):
    return conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()[0]


def _kinds(conn, tid):
    return [r[0] for r in conn.execute("SELECT kind FROM task_events WHERE task_id = ? ORDER BY id", (tid,))]


def _scheduled_payload(conn, tid):
    row = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'scheduled' ORDER BY id DESC LIMIT 1",
        (tid,)).fetchone()
    return json.loads(row[0])


def _ready_unassigned(conn):
    return conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE status = 'ready' AND (assignee IS NULL OR assignee = '')"
    ).fetchone()[0]


# --- guard 1: no unassigned ready ---

def test_unassigned_create_lands_in_triage_not_ready(conn):
    tid = kb.create_task(conn, title="nobody")
    assert _status(conn, tid) == "triage"
    assert kb.UNASSIGNED_TRIAGE_EVENT in _kinds(conn, tid)
    assert _ready_unassigned(conn) == 0


def test_assigned_create_is_ready_and_unassigned_child_waits_in_todo(conn):
    parent = kb.create_task(conn, title="p", assignee="a")
    assert _status(conn, parent) == "ready"
    child = kb.create_task(conn, title="c", parents=[parent])
    assert _status(conn, child) == "todo"  # not ready yet: nothing to guard


def test_promotion_of_unassigned_child_routes_to_triage(conn):
    parent = kb.create_task(conn, title="p", assignee="a")
    child = kb.create_task(conn, title="c", parents=[parent])
    conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (parent,))
    conn.commit()
    kb.recompute_ready(conn)
    assert _status(conn, child) == "triage"
    assert _ready_unassigned(conn) == 0


def test_unassigning_a_ready_card_moves_it_to_triage(conn):
    tid = kb.create_task(conn, title="x", assignee="a")
    assert kb.assign_task(conn, tid, None)
    assert _status(conn, tid) == "triage"
    assert _ready_unassigned(conn) == 0


def test_assigning_an_unassigned_triage_card_returns_it_to_ready(conn):
    tid = kb.create_task(conn, title="x")
    assert _status(conn, tid) == "triage"
    assert kb.assign_task(conn, tid, "a")
    assert _status(conn, tid) == "ready"


def test_assigning_a_real_triage_card_leaves_it_for_the_specifier(conn):
    tid = kb.create_task(conn, title="rough idea", triage=True)
    assert kb.assign_task(conn, tid, "a")
    assert _status(conn, tid) == "triage"


def test_guard_off_keeps_upstream_behaviour(conn, monkeypatch):
    monkeypatch.setattr(kb, "_kanban_config", lambda: {})
    tid = kb.create_task(conn, title="x")
    assert _status(conn, tid) == "ready"
    assert kb.schedule_task(conn, tid, reason="untyped")  # no wake: allowed when off
    assert _scheduled_payload(conn, tid) == {"reason": "untyped"}


def test_default_assignee_keeps_the_dispatcher_stamp_path(conn, monkeypatch):
    monkeypatch.setattr(kb, "_kanban_config", lambda: {"enforce_board_invariants": True,
                                                        "default_assignee": "fallback"})
    tid = kb.create_task(conn, title="x")
    assert _status(conn, tid) == "ready"  # dispatcher stamps kanban.default_assignee on claim
    assert kb.route_unassigned_ready(conn) == 0


def test_reconciler_sweeps_a_raw_unassigned_ready_row(conn):
    tid = kb.create_task(conn, title="x", assignee="a")
    conn.execute("UPDATE tasks SET assignee = NULL WHERE id = ?", (tid,))
    conn.commit()
    assert kb.route_unassigned_ready(conn) == 1
    assert _status(conn, tid) == "triage"


# --- guard 2: every scheduled card has a wake ---

def test_schedule_without_until_or_parent_is_refused(conn):
    tid = kb.create_task(conn, title="x", assignee="a")
    with pytest.raises(ValueError, match="without a wake"):
        kb.schedule_task(conn, tid, reason="waiting on Kevin")
    assert _status(conn, tid) == "ready"


def test_schedule_with_until_is_typed(conn):
    tid = kb.create_task(conn, title="x", assignee="a")
    assert kb.schedule_task(conn, tid, until="+2h")
    assert abs(_scheduled_payload(conn, tid)["until"] - (time.time() + 7200)) < 60


def test_scheduled_until_text_marker_becomes_typed_until(conn):
    tid = kb.create_task(conn, title="x", assignee="a")
    assert kb.schedule_task(conn, tid, reason="recheck SCHEDULED_UNTIL=2026-12-05T08:00:00Z.")
    assert _scheduled_payload(conn, tid)["until"] == 1796457600


def test_until_from_reason_forms():
    assert kb.until_from_reason(None) is None
    assert kb.until_from_reason("no marker") is None
    assert kb.until_from_reason("SCHEDULED_UNTIL=garbage") is None
    assert kb.until_from_reason("SCHEDULED_UNTIL=2026-12-05T08:00:00+00:00;") == 1796457600


def test_past_marker_is_released_by_the_reconciler(conn):
    tid = kb.create_task(conn, title="x", assignee="a")
    kb.schedule_task(conn, tid, reason="SCHEDULED_UNTIL=2020-01-01T00:00:00Z")
    assert kb.recompute_ready(conn) == 1
    assert _status(conn, tid) == "ready"


def test_legacy_untyped_marker_event_is_released_by_the_reconciler(conn):
    """Cards parked before typed waits carry only a text marker; the reconciler wakes them too."""
    tid = kb.create_task(conn, title="x", assignee="a")
    conn.execute("UPDATE tasks SET status = 'scheduled' WHERE id = ?", (tid,))
    conn.execute(
        "INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, 'scheduled', ?, ?)",
        (tid, json.dumps({"reason": "SCHEDULED_UNTIL=2026-11-21T12:00:00Z recheck"}), int(time.time())),
    )
    conn.commit()
    assert kb.due_scheduled_count(conn) == 1
    assert kb.recompute_ready(conn) == 1
    assert _status(conn, tid) == "ready"


def test_schedule_on_open_parent_is_a_parents_wait_released_when_parent_finishes(conn):
    parent = kb.create_task(conn, title="p", assignee="a")
    child = kb.create_task(conn, title="c", assignee="a", parents=[parent])
    assert kb.schedule_task(conn, child, reason="after p")
    payload = _scheduled_payload(conn, child)
    assert payload["wait"] == "parents" and payload["parents"] == [parent]
    kb.recompute_ready(conn)
    assert _status(conn, child) == "scheduled"
    conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (parent,))
    conn.commit()
    kb.recompute_ready(conn)
    assert _status(conn, child) == "ready"
    assert "wait_released" in _kinds(conn, child)


def test_cli_schedule_without_wake_is_refused_and_leaves_no_comment(kanban_home):
    tid = re.search(r"(t_[a-f0-9]+)", kc.run_slash("create 'x' --assignee a")).group(1)
    out = kc.run_slash(f"schedule {tid} --reason 'someday'")
    assert "without a wake" in out, out
    c = kbc.connect()
    try:
        assert _status(c, tid) == "ready"
        assert c.execute("SELECT COUNT(*) FROM task_comments WHERE task_id = ?", (tid,)).fetchone()[0] == 0
    finally:
        c.close()


def test_tool_schedule_until_and_refusal(kanban_home, monkeypatch):
    from tools import kanban_tools as kt

    c = kbc.connect()
    try:
        a = kb.create_task(c, title="a", assignee="a")
        b = kb.create_task(c, title="b", assignee="a")
    finally:
        c.close()
    monkeypatch.setattr(kt, "_worker_run_id", lambda tid: None)
    monkeypatch.setattr(kt, "_worker_guard", lambda name, args: args["task_id"])
    refused = json.loads(kt._handle_schedule({"task_id": a, "reason": "later"}))
    assert "without a wake" in json.dumps(refused)
    ok = json.loads(kt._handle_schedule({"task_id": b, "reason": "later", "until": "+1h"}))
    assert "error" not in ok, ok
    c = kbc.connect()
    try:
        assert _status(c, a) == "ready"
        assert _status(c, b) == "scheduled"
        assert _scheduled_payload(c, b)["until"] > time.time()
    finally:
        c.close()
