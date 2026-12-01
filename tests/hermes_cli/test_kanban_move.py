"""Status-only moves through the public Kanban CLI parser and dispatcher."""

import argparse
from pathlib import Path

import pytest

from hermes_cli import kanban, kanban_db as kb, kanban_db_connect as kbc
from hermes_cli import kanban_moves


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    kb.init_db()
    with kbc.connect_closing() as connection:
        yield connection


def _move(task_id, target, *flags):
    parser = argparse.ArgumentParser()
    kanban.build_parser(parser.add_subparsers())
    return kanban.kanban_command(parser.parse_args(["kanban", "move", task_id, "--to", target, *flags]))


@pytest.mark.parametrize("target", ["ready", "todo"])
def test_move_triage_preserves_text(conn, capsys, target):
    title, body = "Already specified", "  Keep this body verbatim.\n\n"
    task_id = kb.create_task(conn, title=title, body=body, assignee="a", triage=True)
    assert _move(task_id, target) == 0
    task = kb.get_task(conn, task_id)
    assert (task.status, task.title, task.body) == (target, title, body)
    assert f"triage -> {target}" in capsys.readouterr().out


def test_move_rejects_disallowed_transition(conn, capsys):
    task_id = kb.create_task(conn, title="Triage", triage=True)
    assert _move(task_id, "triage") == 1
    assert "not allowed" in capsys.readouterr().err
    task = kb.get_task(conn, task_id)
    assert task and task.status == "triage"


@pytest.mark.parametrize("target", ["running", "done", "review", "blocked", "archived", "bogus"])
def test_move_only_offers_plain_status_targets(conn, capsys, target):
    task_id = kb.create_task(conn, title="Triage", triage=True)
    assert _move(task_id, target) == 1
    assert "not allowed" in capsys.readouterr().err
    task = kb.get_task(conn, task_id)
    assert task and task.status == "triage"


def test_move_rejects_open_parent(conn, capsys):
    parent = kb.create_task(conn, title="Open parent", triage=True)
    child = kb.create_task(conn, title="Child", triage=True, parents=[parent])
    assert _move(child, "ready") == 1
    assert parent in capsys.readouterr().err
    assert kb.get_task(conn, child).status == "triage"


def test_move_rejects_missing_task(conn, capsys):
    assert _move("t_missing", "ready") == 1
    assert "not found" in capsys.readouterr().err


def _snapshot(conn, task_id):
    task = conn.execute(
        "SELECT status, claim_lock, worker_pid, current_run_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
    events = conn.execute("SELECT COUNT(*) FROM task_events WHERE task_id = ?", (task_id,)).fetchone()[0]
    runs = conn.execute("SELECT id, status FROM task_runs WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()
    return tuple(task), events, [tuple(r) for r in runs]


@pytest.mark.parametrize("target", ["ready", "todo", "triage"])
def test_move_refuses_actively_claimed_card(conn, capsys, target):
    task_id = kb.create_task(conn, title="Being worked", assignee="a")
    assert kb.claim_task(conn, task_id)
    before = _snapshot(conn, task_id)
    assert before[0][0] == "running"
    assert _move(task_id, target) == 1
    assert "is running it" in capsys.readouterr().err
    assert _snapshot(conn, task_id) == before


def test_move_refuses_review_card(conn, capsys):
    task_id = kb.create_task(conn, title="Needs changes", assignee="implementer")
    assert kb.request_review(conn, task_id, reviewer="reviewer")
    before = _snapshot(conn, task_id)
    assert _move(task_id, "todo") == 1
    assert "reopen-review" in capsys.readouterr().err
    assert _snapshot(conn, task_id) == before


def test_move_refuses_card_claimed_between_read_and_write(conn, capsys, monkeypatch):
    task_id = kb.create_task(conn, title="Claimed mid-move", assignee="a")
    created = kb.get_task(conn, task_id)
    assert created and created.status == "ready"
    original = kanban_moves.drag_to

    def race(connection, task_id, target, **kwargs):
        with kbc.connect_closing() as other:
            assert kb.claim_task(other, task_id)
        return original(connection, task_id, target, **kwargs)

    monkeypatch.setattr(kanban_moves, "drag_to", race)
    assert _move(task_id, "todo") == 1
    assert "status changed" in capsys.readouterr().err
    task = kb.get_task(conn, task_id)
    assert task and task.status == "running" and task.claim_lock


def test_move_rejects_status_change_before_write(conn, capsys, monkeypatch):
    task_id = kb.create_task(conn, title="Racing move", triage=True)
    original = kanban_moves.drag_to

    def race(connection, task_id, target, **kwargs):
        with kbc.connect_closing() as other:
            assert kb.archive_task(other, task_id)
        return original(connection, task_id, target, **kwargs)

    monkeypatch.setattr(kanban_moves, "drag_to", race)
    assert _move(task_id, "ready") == 1
    assert "status changed" in capsys.readouterr().err
    task = kb.get_task(conn, task_id)
    assert task and task.status == "archived"
