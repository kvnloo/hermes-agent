"""A session host started from a Kanban worker's shell must not inherit the worker's write fence.

A dispatcher worker's subprocesses carry ``HERMES_DELEGATED_CHILD_CONTEXT`` (the fenced board root)
plus its ``HERMES_KANBAN_*`` pins (``scrub_kanban_env``). A worker that ran
``hermes dashboard`` as a persistent background process left a dashboard that outlived it and hosted
the human's main TUI session: every ``kanban_comment`` there was refused as a "delegate_task child",
and the dashboard's notification poll raised the same PermissionError. A session host (dashboard,
shared gateway daemon) serves top-level sessions, so it is a grant boundary like the dispatcher's
worker spawn: the lineage fence and the worker's pins stop there.
"""
from __future__ import annotations

import json
import os

import pytest


def _board_with_task(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_PROFILE", "tek")
    for key in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_DB",
                "HERMES_KANBAN_BOARD", "HERMES_KANBAN_WORKSPACES_ROOT"):
        monkeypatch.delenv(key, raising=False)
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="owned by nobody here", assignee="someone")
    finally:
        conn.close()
    return home, kb, tid


def _inherit_worker_descendant_env(monkeypatch, home, kb, tmp_path):
    """The env a dispatcher worker's terminal hands to anything it launches (observed on 92335)."""
    from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER

    monkeypatch.setenv(DELEGATED_CHILD_ENV_MARKER, str(home))
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", str(tmp_path / "workspaces" / "t_25a2a79e"))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(kb.kanban_db_path()))
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "default")
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_TTL_SECONDS", "900")


def _comment(tid):
    from tools import kanban_tools as kt

    try:
        return json.loads(kt._handle_comment({"task_id": tid, "body": "parent still owns the board"}))
    except Exception as exc:  # the refusal may surface as a raised rejection
        return {"error": str(exc)}


def test_dashboard_launched_from_worker_shell_can_still_comment(monkeypatch, tmp_path):
    home, kb, tid = _board_with_task(monkeypatch, tmp_path)
    _inherit_worker_descendant_env(monkeypatch, home, kb, tmp_path)
    # Precondition: this is exactly the symptom tek's main session hit.
    refused = _comment(tid)
    assert "delegate_task child" in json.dumps(refused), refused

    # What ``hermes dashboard`` runs first, before routing or serving (hermes_cli.main.cmd_dashboard).
    # Importing hermes_cli.main itself is out of reach of the home-I/O guard, so the seam is the helper.
    from agent.delegation_context import drop_worker_lineage_env
    drop_worker_lineage_env(os.environ)

    from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER
    assert DELEGATED_CHILD_ENV_MARKER not in os.environ
    assert "HERMES_KANBAN_WORKSPACE" not in os.environ
    result = _comment(tid)
    assert result.get("ok") is True, result


def test_gateway_daemon_launch_env_drops_worker_fence():
    from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER
    from hermes_cli.gateway_runtime_start import DAEMON_STRIPPED_ENV

    # spawn_unmanaged_gateway pops DAEMON_STRIPPED_ENV; the Kanban pins were already there.
    assert DELEGATED_CHILD_ENV_MARKER in DAEMON_STRIPPED_ENV
    assert "HERMES_KANBAN_WORKSPACE" in DAEMON_STRIPPED_ENV


def test_delegate_child_and_execute_code_leave_parent_env_unfenced(monkeypatch, tmp_path):
    """The hypothesis in the bug report: a delegate child / execute_code env build mutates the
    parent's os.environ. They must not; the parent keeps commenting afterwards."""
    _home, _kb, tid = _board_with_task(monkeypatch, tmp_path)
    from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER, delegated_child_context
    from tools import code_execution_env as cee

    monkeypatch.delenv(DELEGATED_CHILD_ENV_MARKER, raising=False)
    before = dict(os.environ)
    with delegated_child_context():
        assert "delegate_task child" in json.dumps(_comment(tid))
        # The execute_code sandbox env build: the child gets the marker, the parent must not.
        assert cee._scrub_child_env(dict(os.environ)).get(DELEGATED_CHILD_ENV_MARKER)
    assert dict(os.environ) == before
    assert _comment(tid).get("ok") is True

def test_session_host_keeps_operator_board_pins_without_worker_lineage(monkeypatch):
    """No marker and no worker task: the board pins are the operator's own choice and stay."""
    from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER, drop_worker_lineage_env

    env = {"HERMES_KANBAN_BOARD": "ops", "HERMES_KANBAN_DB": "/x/kanban.db", "PATH": "/bin"}
    assert drop_worker_lineage_env(env) == []
    assert env == {"HERMES_KANBAN_BOARD": "ops", "HERMES_KANBAN_DB": "/x/kanban.db", "PATH": "/bin"}
    env[DELEGATED_CHILD_ENV_MARKER] = "/h"
    assert set(drop_worker_lineage_env(env)) == {DELEGATED_CHILD_ENV_MARKER, "HERMES_KANBAN_BOARD", "HERMES_KANBAN_DB"}
    assert env == {"PATH": "/bin"}
