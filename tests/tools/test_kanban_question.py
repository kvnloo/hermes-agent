"""kanban_question: non-terminal failure reflection, and the block gate."""
from __future__ import annotations

import json

import pytest

from tools import kanban_reflect as kr


@pytest.fixture
def two_cards(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_PROFILE", "test-worker")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    from pathlib import Path as _Path
    monkeypatch.setattr(_Path, "home", lambda: tmp_path)

    from hermes_cli import kanban_db as kb
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    conn = kb.connect()
    try:
        boss = kb.create_task(conn, title="orchestrator", assignee="orch")
        a = kb.create_task(conn, title="a", assignee="w")
        b = kb.create_task(conn, title="b", assignee="w")
        for t in (a, b):
            kb.claim_task(conn, t)
            conn.execute("INSERT INTO task_links (parent_id, child_id) VALUES (?, ?)", (boss, t))
        conn.commit()
    finally:
        conn.close()
    return kb, boss, a, b


def _call(handler, **args):
    return json.loads(handler(args))


def test_signature_ignores_ids_numbers_and_paths():
    a = kr.signature("ENOSPC at /Users/kvn/x/t_9a93c73c: 3 GiB free")
    b = kr.signature("ENOSPC at /tmp/other/t_11112222: 12 GiB free")
    assert a == b
    assert a != kr.signature("permission denied by leave-no-trace")


def test_question_keeps_run_going_and_reaches_orchestrator(two_cards, monkeypatch):
    kb, boss, a, _ = two_cards
    monkeypatch.setenv("HERMES_KANBAN_TASK", a)
    from tools import kanban_tools as kt

    out = _call(kt._handle_question, fired="clone refused by placement",
                question="may I run on studio?", next_step="using boat box")
    assert out["task_id"] == a and out["seen_before"] == []
    conn = kb.connect()
    try:
        assert kb.get_task(conn, a).status == "running"
        assert "QUESTION" in kb.list_comments(conn, boss)[0].body
        assert "QUESTION" in kb.list_comments(conn, a)[0].body
    finally:
        conn.close()


def test_second_card_sees_first_occurrence(two_cards, monkeypatch):
    kb, boss, a, b = two_cards
    from tools import kanban_tools as kt
    monkeypatch.setenv("HERMES_KANBAN_TASK", a)
    _call(kt._handle_question, fired="disk floor 3% tripped", question="q", next_step="n")
    monkeypatch.setenv("HERMES_KANBAN_TASK", b)
    out = _call(kt._handle_question, fired="disk floor 5% tripped", question="q", next_step="n")
    assert a in out["seen_before"]


def test_env_block_repeating_other_card_is_refused(two_cards, monkeypatch):
    kb, boss, a, b = two_cards
    from tools import kanban_tools as kt
    monkeypatch.setenv("HERMES_KANBAN_TASK", a)
    _call(kt._handle_question, fired="no sudo on groot", question="q", next_step="n")
    monkeypatch.setenv("HERMES_KANBAN_TASK", b)
    out = _call(kt._handle_block, reason="no sudo on groot", kind="capability")
    assert "error" in out and a in out["error"]
    conn = kb.connect()
    try:
        assert kb.get_task(conn, b).status == "running"
    finally:
        conn.close()


def test_env_block_with_a_gate_still_blocks(two_cards, monkeypatch):
    kb, boss, a, b = two_cards
    from tools import kanban_tools as kt
    monkeypatch.setenv("HERMES_KANBAN_TASK", a)
    _call(kt._handle_question, fired="need root", question="q", next_step="n")
    monkeypatch.setenv("HERMES_KANBAN_TASK", b)
    out = _call(kt._handle_block, reason="need root", kind="capability", gate="sudo")
    assert out.get("status") == "blocked"


def test_first_env_block_and_needs_input_pass(two_cards, monkeypatch):
    kb, boss, a, _ = two_cards
    from tools import kanban_tools as kt
    monkeypatch.setenv("HERMES_KANBAN_TASK", a)
    out = _call(kt._handle_block, reason="brand new wall", kind="capability")
    assert out.get("status") == "blocked"


def test_unknown_gate_rejected(two_cards, monkeypatch):
    kb, boss, a, _ = two_cards
    from tools import kanban_tools as kt
    monkeypatch.setenv("HERMES_KANBAN_TASK", a)
    out = _call(kt._handle_block, reason="x", kind="capability", gate="vibes")
    assert "error" in out
