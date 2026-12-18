"""A forced gateway restart kills live workers; that is the host's doing, not the cards' (t_8c4ea977).

Replay of 2026-12-18 15:14:55: four cards, exit 130, owner admission settled ``interrupted``, the
owner process gone. Each left only ``attempt_note = "owner admission settled interrupted"``, so they
looked like four identical card crashes, tripped the systemic rule (limit 1, sticky) and were all
blocked. With a LIVE owner the same exit is a deliberate interrupt of one worker and still counts.
"""
from __future__ import annotations

import os

import pytest

from hermes_cli import kanban_db_dispatch as kbd
from tests.hermes_cli.test_kanban_owner_receipt_reclaim import HOST, _Board, _absent_pid


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(kbd, "_worker_final_output", lambda *a, **k: "")
    scratch = _Board(tmp_path)
    yield scratch
    scratch.close()


def _killed(board, tid, **kw):
    run = board.dead_attempt(tid, dead_hours=0, expires_age_seconds=-3600, **kw)
    row = board.state(tid)
    board.event(tid, run, "worker_result",
                {"pid": row["worker_pid"], "claim_lock": row["claim_lock"], "exit_code": 130}, 0)
    board.conn.commit()


def _tids(n):
    return [f"t_kill{i}" for i in range(n)]


def test_restart_killed_cards_return_to_ready_uncounted(board):
    for tid in _tids(4):
        _killed(board, tid)
    kbd.detect_crashed_workers(board.conn)
    for tid in _tids(4):
        row = board.state(tid)
        assert (row["status"], row["consecutive_failures"]) == ("ready", 0), tid
        kinds = [e["kind"] for e in board.events(tid)]
        assert "gave_up" not in kinds and "blocked" not in kinds


def test_same_exit_with_a_live_owner_still_counts(board):
    for tid in _tids(4):
        _killed(board, tid, owner_pid=os.getpid(), owner_birth=None)
    kbd.detect_crashed_workers(board.conn)
    for tid in _tids(4):
        assert board.state(tid)["consecutive_failures"] == 1, tid
