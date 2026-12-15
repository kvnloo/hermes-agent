"""A session host started from a Kanban worker's shell must not inherit the worker's write fence.

A dispatcher worker's subprocesses carry ``HERMES_DELEGATED_CHILD_CONTEXT`` plus the worker's
``HERMES_KANBAN_*`` pins. A worker that relaunched ``hermes dashboard`` from its terminal left a
dashboard that outlived it and hosted the operator's main sessions: every ``kanban_comment`` /
``kanban_create`` there was refused as a "delegate_task child", and every process the dashboard
spawned inherited the same marker. A session host serves top-level sessions, so it is a grant
boundary like the dispatcher's worker spawn: the lineage fence and the worker's pins stop there.
"""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER

_WORKER_PINS = {
    "HERMES_KANBAN_TASK": "t_worker",
    "HERMES_KANBAN_RUN_ID": "42",
    "HERMES_KANBAN_WORKSPACE": "workspaces/t_worker",
    "HERMES_KANBAN_BRANCH": "wt/t_worker",
    "HERMES_KANBAN_CLAIM_TTL_SECONDS": "900",
    "HERMES_KANBAN_BOARD": "default",
}


def _dashboard_args(**over):
    base = dict(
        status=False, stop=False, headless_backend=True, ssh_owner_nonce=None,
        ssh_session_token_file=None, host="127.0.0.1", port=0, no_open=True, insecure=False,
        open_profile="", isolated=False, skip_build=True,
    )
    base.update(over)
    return SimpleNamespace(**base)


def _inherit_worker_shell_env(monkeypatch, marker="1"):
    """The env a Kanban worker's terminal hands to anything it launches."""
    monkeypatch.setenv(DELEGATED_CHILD_ENV_MARKER, marker)
    for key, value in _WORKER_PINS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("HERMES_SERVE_HEADLESS", "0")  # cmd_dashboard rewrites it; restore on teardown


def _assert_no_lineage(env):
    leaked = sorted(k for k in (DELEGATED_CHILD_ENV_MARKER, *_WORKER_PINS) if k in env)
    assert leaked == [], f"session host kept worker lineage: {leaked}"


def test_named_profile_dashboard_reexec_from_worker_shell_starts_clean(monkeypatch, tmp_path, capsys):
    """`hermes -p <named> dashboard` from a worker shell re-execs as the machine dashboard.

    The re-exec env (and this process) must carry no marker and no worker pins.
    """
    from hermes_cli import main as cli_main
    from hermes_cli import main_dashboard
    import hermes_cli.profiles
    import hermes_constants
    from tools.environments import local as local_environment

    _inherit_worker_shell_env(monkeypatch)
    monkeypatch.delenv("HERMES_DESKTOP", raising=False)
    monkeypatch.setattr(hermes_cli.profiles, "get_active_profile_name", lambda: "worker")
    monkeypatch.setattr(main_dashboard, "_dashboard_listening", lambda *a: False)
    # The real factory copies os.environ; keep that, just skip the profile-home plumbing.
    monkeypatch.setattr(local_environment, "build_subprocess_env", lambda **kw: dict(os.environ))
    monkeypatch.setattr(hermes_constants, "get_default_hermes_root", lambda: tmp_path)

    class _Exec(Exception):
        pass

    seen = {}

    def stop_at_exec(executable, argv, env):
        seen["env"] = env
        raise _Exec

    monkeypatch.setattr(cli_main.os, "execvpe", stop_at_exec)

    with pytest.raises(_Exec):
        cli_main.cmd_dashboard(_dashboard_args())

    _assert_no_lineage(seen["env"])
    _assert_no_lineage(os.environ)
    assert "ignoring inherited Kanban worker env" in capsys.readouterr().err


def test_machine_dashboard_from_worker_shell_serves_without_fence(monkeypatch, capsys):
    """The default-profile path (no re-exec): os.environ is clean before the server starts."""
    from hermes_cli import main as cli_main
    import hermes_cli.plugins
    import hermes_cli.web_server

    _inherit_worker_shell_env(monkeypatch, marker="1")
    seen = {}
    monkeypatch.setattr(cli_main, "_sync_bundled_skills_quietly", lambda: None)
    monkeypatch.setattr(cli_main, "_build_web_ui", lambda *a, **kw: True)
    monkeypatch.setattr(cli_main, "_maybe_setup_dashboard_auth_interactively", lambda args: None)
    monkeypatch.setattr(hermes_cli.plugins, "discover_plugins", lambda: None)
    monkeypatch.setattr(hermes_cli.web_server, "start_server",
                        lambda **kw: seen.setdefault("env", dict(os.environ)))

    cli_main.cmd_dashboard(_dashboard_args(isolated=True))

    _assert_no_lineage(seen["env"])
    assert "ignoring inherited Kanban worker env" in capsys.readouterr().err


def test_dropping_the_lineage_lifts_the_kanban_write_fence(monkeypatch, tmp_path):
    """The symptom: a hosted main session's kanban_comment is refused until the drop runs."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_PROFILE", "operator")
    for key in _WORKER_PINS:
        monkeypatch.delenv(key, raising=False)
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    kbc._INITIALIZED_PATHS.clear()
    kbc.init_db()
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="owned by nobody here", assignee="someone")
    finally:
        conn.close()

    def comment():
        try:
            return json.loads(kt._handle_comment({"task_id": tid, "body": "operator note"}))
        except Exception as exc:  # the refusal may surface as a raised rejection
            return {"error": str(exc)}

    _inherit_worker_shell_env(monkeypatch)
    monkeypatch.delenv("HERMES_KANBAN_TASK")  # a descendant shell may lose TASK; the marker stays
    refused = comment()
    assert "delegate_task child" in json.dumps(refused), refused

    from agent.delegation_context import drop_worker_lineage_env

    drop_worker_lineage_env(os.environ)
    assert comment().get("ok") is True


def test_operator_board_pins_without_worker_lineage_are_kept():
    """No marker and no worker task: the board pins are the operator's own choice and stay."""
    from agent.delegation_context import drop_worker_lineage_env

    env = {"HERMES_KANBAN_BOARD": "ops", "HERMES_KANBAN_DB": "/x/kanban.db", "PATH": "/bin"}
    assert drop_worker_lineage_env(env) == []
    assert env == {"HERMES_KANBAN_BOARD": "ops", "HERMES_KANBAN_DB": "/x/kanban.db", "PATH": "/bin"}
    env[DELEGATED_CHILD_ENV_MARKER] = "1"
    assert set(drop_worker_lineage_env(env)) == {
        DELEGATED_CHILD_ENV_MARKER, "HERMES_KANBAN_BOARD", "HERMES_KANBAN_DB",
    }
    assert env == {"PATH": "/bin"}
