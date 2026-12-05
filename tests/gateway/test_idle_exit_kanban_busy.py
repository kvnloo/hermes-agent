"""``_kanban_busy`` counts only work this gateway can dispatch (R1): waits are not work."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from gateway import run_idle_exit
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb._INITIALIZED_PATHS.discard(str(kb.kanban_db_path(board="default").resolve()))
    kb.init_db()
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: (lambda name: name == "served"))
    monkeypatch.setattr(kbd, "review_dispatch_enabled", lambda: True)
    with kbc.connect() as conn:
        yield conn


def test_empty_board_is_idle(board):
    assert run_idle_exit._kanban_busy() is None


def test_untyped_and_future_scheduled_are_not_work(board):
    a = kb.create_task(board, title="a", assignee="served")
    b = kb.create_task(board, title="b", assignee="served")
    kb.schedule_task(board, a, reason="frozen")
    kb.schedule_task(board, b, until=int(time.time()) + 3600)
    assert run_idle_exit._kanban_busy() is None


def test_due_scheduled_is_work(board):
    a = kb.create_task(board, title="a", assignee="served")
    kb.schedule_task(board, a, until=int(time.time()) - 1)
    assert run_idle_exit._kanban_busy()


def test_ready_for_unserved_assignee_is_not_work(board):
    kb.create_task(board, title="orphan", assignee="nobody-serves-this")
    kb.create_task(board, title="unassigned")
    assert run_idle_exit._kanban_busy() is None


def test_ready_for_served_assignee_is_work(board):
    kb.create_task(board, title="real", assignee="served")
    assert run_idle_exit._kanban_busy()


def test_running_is_work(board):
    tid = kb.create_task(board, title="r", assignee="nobody-serves-this")
    board.execute("UPDATE tasks SET status='running' WHERE id = ?", (tid,))
    board.commit()
    assert run_idle_exit._kanban_busy()
