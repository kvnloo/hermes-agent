"""A managed worker's quota-wall receipt carries the provider's structured reset time."""
import json
import os
import time
from types import SimpleNamespace

import pytest

from gateway import session_kanban
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing


def _bound_claim(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    kb.init_db()
    path = kb.kanban_db_path()
    with connect_closing(path) as conn:
        task_id = kb.create_task(conn, title="private fixture", assignee="default")
        task = kb.claim_task(conn, task_id, claimer="private-host:owner")
        context = {"db": str(path), "task_id": task_id,
                   "run_id": task.current_run_id, "claim_lock": task.claim_lock}
        with kb.write_txn(conn):
            kb._append_event(conn, task_id, "worker_bound",
                             {"pid": os.getpid(), "claim_lock": task.claim_lock},
                             run_id=task.current_run_id)
    return path, context


def _receipt(path, context):
    with connect_closing(path) as conn:
        row = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='worker_result' "
                           "ORDER BY id DESC LIMIT 1", (context["task_id"],)).fetchone()
    return json.loads(row[0])


@pytest.mark.parametrize("result, expected_code, keeps_reset", [
    ({"failed": True, "failure_reason": "rate_limit", "failure_resets_at": 1_800_000_000.5},
     kb.KANBAN_RATE_LIMIT_EXIT_CODE, True),
    ({"failed": True, "failure_reason": "rate_limit"}, kb.KANBAN_RATE_LIMIT_EXIT_CODE, False),
    ({"failed": True, "failure_reason": "rate_limit", "failure_resets_at": True},
     kb.KANBAN_RATE_LIMIT_EXIT_CODE, False),
    # A reset on a non-quota exit says nothing about admission.
    ({"failed": True, "failure_reason": "auth", "failure_resets_at": 1_800_000_000},
     kb.KANBAN_TERMINAL_PROVIDER_EXIT_CODE, False),
    ({"completed": True, "failure_resets_at": 1_800_000_000}, 0, False),
])
def test_turn_result_reset_reaches_the_worker_receipt(tmp_path, monkeypatch, result, expected_code, keeps_reset):
    path, context = _bound_claim(tmp_path, monkeypatch)
    monkeypatch.setattr(session_kanban, "_run_task_turns", lambda *_args: result)
    frame = {"policy": {"kanban_json": json.dumps(context)}}

    session_kanban.run_worker_turns(SimpleNamespace(), frame, [])

    receipt = _receipt(path, context)
    assert receipt["exit_code"] == expected_code
    if keeps_reset:
        assert receipt["resets_at"] == result["failure_resets_at"]
    else:
        assert "resets_at" not in receipt


@pytest.mark.parametrize("lane, result, expected", [
    ("codex", {"failed": True, "failure_reason": "rate_limit"}, "codex"),
    ("", {"failed": True, "failure_reason": "rate_limit"}, ""),
    (None, {"failed": True, "failure_reason": "rate_limit"}, None),  # older gateway context
    ("codex", {"completed": True}, None),  # only a quota wall keys a hold
])
def test_admitted_route_reaches_the_quota_wall_receipt(tmp_path, monkeypatch, lane, result, expected):
    path, context = _bound_claim(tmp_path, monkeypatch)
    if lane is not None:
        context["pin_skipped_lane"] = lane
    monkeypatch.setattr(session_kanban, "_run_task_turns", lambda *_args: result)

    session_kanban.run_worker_turns(SimpleNamespace(), {"policy": {"kanban_json": json.dumps(context)}}, [])

    assert _receipt(path, context).get("pin_skipped_lane") == expected


def test_codex_start_failure_reset_reaches_the_worker_receipt(tmp_path, monkeypatch):
    """The pool's persisted Codex reset (the t_7e81cccf wall: ~136 h) fails agent construction."""
    from hermes_cli.auth_codex import _codex_quota_exhausted_error

    path, context = _bound_claim(tmp_path, monkeypatch)
    frame = {"policy": {"kanban_json": json.dumps(context)}}
    before = time.time()
    wrapped = RuntimeError("agent init failed")
    wrapped.__cause__ = _codex_quota_exhausted_error(489_600)

    session_kanban.record_start_failure(frame, wrapped)

    receipt = _receipt(path, context)
    assert receipt["exit_code"] == kb.KANBAN_RATE_LIMIT_EXIT_CODE
    assert before + 489_600 <= receipt["resets_at"] <= time.time() + 489_600


def test_codex_start_failure_without_a_reset_has_no_hint(tmp_path, monkeypatch):
    from hermes_cli.auth_codex import _codex_quota_exhausted_error

    path, context = _bound_claim(tmp_path, monkeypatch)
    frame = {"policy": {"kanban_json": json.dumps(context)}}

    session_kanban.record_start_failure(frame, _codex_quota_exhausted_error(None))

    receipt = _receipt(path, context)
    assert receipt["exit_code"] == kb.KANBAN_RATE_LIMIT_EXIT_CODE
    assert "resets_at" not in receipt
