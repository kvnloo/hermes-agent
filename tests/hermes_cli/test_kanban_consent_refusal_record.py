"""A headless worker parked on a consent refusal leaves a record of the refused call.

The live approval request is gone once the gate refuses (timeout, denial), so the block is the
only thing the human sees. It must name the call the gate refused (tool, argument head and a
sha256 prefix, secrets redacted) and say that a resumed run asks for a fresh approval, instead
of quoting whatever the model wrote last. Each case runs the real path: the protected-write
gate, ``make_tool_result_message``, ``finalize_turn``, the managed worker's ``worker_result``
and the dispatcher's dead-worker sweep.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.tool_dispatch_helpers import make_tool_result_message
from gateway import session_kanban
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.kanban_db_connect import connect_closing
from tests.agent.test_turn_finalizer_consent_latch import _REFUSAL, _StubAgent, _finalize

_SECRET = "«redacted:sk-…»"
_ARGS = json.dumps({"path": "AGENTS.md", "content": f"OPENAI_API_KEY={_SECRET}\n"})


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return kb.kanban_db_path()


def _claimed(path):
    host = kb._claimer_id().split(":", 1)[0]
    with connect_closing(path) as conn:
        tid = kb.create_task(conn, title="edit the instructions", assignee="worker")
        task = kb.claim_task(conn, tid, claimer=f"{host}:owner")
        assert task is not None
        kbd._set_worker_pid(conn, tid, 991234)
        with kb.write_txn(conn):
            kb._append_event(conn, tid, "worker_bound",
                             {"pid": os.getpid(), "claim_lock": task.claim_lock},
                             run_id=task.current_run_id)
    return {"db": str(path), "task_id": tid, "run_id": task.current_run_id,
            "claim_lock": task.claim_lock}


def _turn(*, refused: bool):
    from tools.file_tools_write_guards import _request_protected_instruction_approval
    messages = [{"role": "user", "content": "update AGENTS.md"},
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "c1", "function": {"name": "write_file", "arguments": _ARGS}}]}]
    if refused:
        gate = _request_protected_instruction_approval(["AGENTS.md"], task_id="t")
        messages.append(make_tool_result_message("write_file", json.dumps({"error": gate}), "c1"))
    else:
        messages.append(make_tool_result_message("write_file", '{"ok": true}', "c1"))
    return _finalize(_StubAgent(), messages, history=[], user_message="update AGENTS.md")


def _park(path, context, result, monkeypatch):
    monkeypatch.setattr(session_kanban, "_run_task_turns", lambda *_a: result)
    session_kanban.run_worker_turns(SimpleNamespace(), {"policy": {"kanban_json": json.dumps(context)}}, [])
    monkeypatch.setattr(kb, "_pid_alive", lambda p: False)
    with connect_closing(path) as conn:
        kbd.detect_crashed_workers(conn)
        task = kb.get_task(conn, context["task_id"])
        blocked = [e.payload for e in kb.list_events(conn, context["task_id"]) if e.kind == "blocked"]
    return task, blocked


def test_block_names_the_refused_call_and_requires_a_fresh_approval(board, monkeypatch):
    context = _claimed(board)
    task, blocked = _park(board, context, _turn(refused=True), monkeypatch)

    assert task is not None and blocked and blocked[-1]
    assert (task.status, task.block_kind) == ("blocked", "needs_input")
    reason = blocked[-1]["reason"]
    print(reason)
    assert "write_file" in reason and "AGENTS.md" in reason  # what was refused
    assert "args sha256 " in reason                           # which exact call
    assert "protected agent-instruction" in reason            # the gate's own words
    assert "fresh" in reason                                  # not approvable later
    assert _SECRET not in reason                              # redacted before it is stored


def test_clean_turn_records_no_refusal(board, monkeypatch):
    context = _claimed(board)
    result = _turn(refused=False)
    assert result["consent_refused"] is False
    monkeypatch.setattr(session_kanban, "_run_task_turns", lambda *_a: result)
    session_kanban.run_worker_turns(SimpleNamespace(), {"policy": {"kanban_json": json.dumps(context)}}, [])
    with connect_closing(board) as conn:
        results = [e.payload for e in kb.list_events(conn, context["task_id"]) if e.kind == "worker_result"]
    assert results and results[-1] is not None and "consent_refusal" not in results[-1]

def _refused(call_id, *calls):
    return [*calls, make_tool_result_message("terminal", _REFUSAL, call_id)]


def refusal_record(messages, watermark):
    from agent.tool_dispatch_helpers import refusal_record
    return refusal_record(messages, watermark)


def _assistant(call_id, function):
    return {"role": "assistant", "content": "", "tool_calls": [{"id": call_id, "function": function}]}


def test_turn_result_record_is_redacted_at_birth():
    """Every consumer of the turn result sees the record, not only the Kanban worker."""
    record = _turn(refused=True)["consent_refusal"]
    assert "AGENTS.md" in record and _SECRET not in record


def test_a_secret_cut_by_the_head_limit_leaves_no_prefix():
    filler = "x" * (160 - len('{"command": "') - len("OPENAI_API_KEY=") - 10)
    args = json.dumps({"command": f"{filler}OPENAI_API_KEY={_SECRET}"})
    record = refusal_record(_refused("c9", _assistant("c9", {"name": "terminal", "arguments": args})), 0)
    assert record.startswith("terminal ")
    assert _SECRET[:8] not in record


def test_an_unmatched_call_claims_no_arguments():
    """The assistant row is gone (trimmed history): no head and no empty-string digest."""
    record = refusal_record(_refused("gone"), 0)
    assert record.startswith("terminal: BLOCKED")
    assert "sha256" not in record


@pytest.mark.parametrize("function", ["x", [], {"arguments": {"a": object()}}, {}])
def test_a_malformed_call_never_raises(function):
    record = refusal_record(_refused("c7", _assistant("c7", function)), 0)
    assert record.startswith("terminal") and "BLOCKED" in record
