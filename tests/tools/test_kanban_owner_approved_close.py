"""Owner-approved measured-negative close bypasses the goal-mode judge gate."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from tools import kanban_tools

_BLOCKED = ("blocked", "unachievable", False, None, False)
_META = {"outcome": "measured_negative", "owner_approval": "Telegram b225af916678#6"}
_APPROVAL = "Kevin APPROVED in Telegram (low risk). Close this card by hand as a measured negative."


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kbc.connect() as c:
        yield c


def _card(conn):
    return kb.create_task(conn, title="b5", assignee="tek", goal_mode=True)


def test_approved_close_requires_metadata_and_owner_comment(conn):
    tid = _card(conn)
    assert not kanban_tools._owner_approved_negative_close(kb, conn, tid, _META)  # no comment
    kb.add_comment(conn, tid, "tek", _APPROVAL)  # wrong author
    assert not kanban_tools._owner_approved_negative_close(kb, conn, tid, _META)
    kb.add_comment(conn, tid, "kevin-telegram", _APPROVAL)
    assert kanban_tools._owner_approved_negative_close(kb, conn, tid, _META)
    assert not kanban_tools._owner_approved_negative_close(kb, conn, tid, None)
    assert not kanban_tools._owner_approved_negative_close(kb, conn, tid, {"outcome": "measured_negative"})
    assert not kanban_tools._owner_approved_negative_close(
        kb, conn, tid, {**_META, "outcome": "done"})


def test_unrelated_owner_comment_does_not_approve(conn):
    tid = _card(conn)
    kb.add_comment(conn, tid, "kevin-telegram", "please keep going")
    assert not kanban_tools._owner_approved_negative_close(kb, conn, tid, _META)


def test_gate_skips_judge_only_when_owner_approved():
    task = SimpleNamespace(id="t", title="g", body="b", goal_mode=True)
    with patch.object(kanban_tools, "_goal_judge_available", return_value=True), \
            patch.object(kanban_tools, "judge_goal", return_value=_BLOCKED):
        with pytest.raises(kanban_tools._Reject):
            kanban_tools._goal_gate("kanban_complete", task, "t", "ev")
        kanban_tools._goal_gate("kanban_complete", task, "t", "ev", owner_approved=True)  # no raise
