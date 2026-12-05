"""A dashboard (session host) started from a Kanban worker's shell must not host fenced sessions.

A dispatcher worker's subprocesses carry HERMES_DELEGATED_CHILD_CONTEXT plus HERMES_KANBAN_*
pins. If such a subprocess runs ``hermes dashboard``, every top-level session the dashboard hosts
inherits them and its own kanban writes are refused as a "delegate_task child".

Behavior-only: the real ``hermes_cli.main.main()`` is entered with ``dashboard`` in argv, the
server start is replaced by a probe that runs where the server would start, and the probe calls
the real kanban_comment handler. No helper name from any implementation is referenced.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MARKER = "HERMES_DELEGATED_CHILD_CONTEXT"

PROBE = textwrap.dedent(
    """
    import json, os, sys
    import hermes_cli.main as m

    def _probe(*a, **k):
        from tools import kanban_tools as kt
        try:
            out = json.loads(kt._handle_comment({"task_id": os.environ["PROBE_TASK"], "body": "hello"}))
        except Exception as exc:
            out = {"error": str(exc)}
        env = {k: v for k, v in os.environ.items() if k.startswith("HERMES_KANBAN_") or k == "@MARKER@"}
        print("PROBE:" + json.dumps({"comment": out, "env": env}))
        raise SystemExit(0)

    # first calls inside cmd_dashboard that happen after process-level env policy
    for name in ("_attach_to_host_backend", "_dashboard_prepare_runtime"):
        if hasattr(m, name):
            setattr(m, name, _probe)
    sys.argv = ["hermes"] + json.loads(os.environ["PROBE_ARGV"])
    m.main()
    print("PROBE:" + json.dumps({"comment": {"error": "probe never reached"}, "env": {}}))
    """
).replace("@MARKER@", MARKER)


def _run(tmp_path, argv, extra_env, with_task=True):
    home = tmp_path / "hh"
    home.mkdir(exist_ok=True)
    base = {k: v for k, v in os.environ.items() if not k.startswith("HERMES_")}
    base.update(HERMES_HOME=str(home), PYTHONDONTWRITEBYTECODE="1", PROBE_ARGV=json.dumps(argv))
    # a board + task, created from a clean (operator) environment
    setup = (
        "from hermes_cli import kanban_db as kb, kanban_db_connect as c; kb.init_db(); "
        "conn=c.connect(); print('TID:'+kb.create_task(conn,title='card',assignee='someone')); conn.close()"
    )
    r = subprocess.run([sys.executable, "-c", setup], cwd=REPO, env=base, capture_output=True, text=True, timeout=300, check=False)
    assert r.returncode == 0, r.stderr
    tid = r.stdout.split("TID:")[1].split()[0]
    db = subprocess.run(
        [sys.executable, "-c", "from hermes_cli import kanban_db as kb; print(kb.kanban_db_path())"],
        cwd=REPO, env=base, capture_output=True, text=True, timeout=300, check=False,
    ).stdout.strip().splitlines()[-1]
    env = dict(base, PROBE_TASK=tid)
    for k, v in extra_env.items():
        env[k] = v.replace("@HOME@", str(home)).replace("@DB@", db)
    r = subprocess.run([sys.executable, "-c", PROBE], cwd=REPO, env=env, capture_output=True, text=True, timeout=300, check=False)
    lines = [l for l in r.stdout.splitlines() if l.startswith("PROBE:")]
    assert lines, (r.returncode, r.stdout[-2000:], r.stderr[-2000:])
    return json.loads(lines[-1][6:])


WORKER_ENV = {
    MARKER: "@HOME@",
    "HERMES_KANBAN_TASK": "task-fixture",
    "HERMES_KANBAN_WORKSPACE": "@HOME@/kanban/workspaces/task-fixture",
    "HERMES_KANBAN_RUN_ID": "7",
    "HERMES_KANBAN_DB": "@DB@",
    "HERMES_KANBAN_BOARD": "default",
}


def test_precondition_fenced_env_refuses_comment_in_a_plain_process(tmp_path):
    """Control: the inherited env really does fence kanban_comment (so the next test is meaningful)."""
    home = tmp_path / "hh"
    home.mkdir()
    base = {k: v for k, v in os.environ.items() if not k.startswith("HERMES_")}
    base.update(HERMES_HOME=str(home), PYTHONDONTWRITEBYTECODE="1", **{MARKER: str(home)})
    code = (
        "import json;from hermes_cli import kanban_db as kb, kanban_db_connect as c;from tools import kanban_tools as kt;"
        f"import os;os.environ.pop({MARKER!r});kb.init_db();conn=c.connect();t=kb.create_task(conn,title='x',assignee='a');conn.close();"
        f"os.environ[{MARKER!r}]={str(home)!r};"
        "\ntry:\n r=kt._handle_comment({'task_id':t,'body':'b'})\nexcept Exception as e:\n r=str(e)\nprint('R:'+str(r))"
    )
    r = subprocess.run([sys.executable, "-c", code], cwd=REPO, env=base, capture_output=True, text=True, timeout=300, check=False)
    assert "delegate_task child" in r.stdout, (r.stdout, r.stderr[-1500:])


def test_dashboard_from_worker_shell_hosts_sessions_that_can_comment(tmp_path):
    res = _run(tmp_path, ["dashboard", "--no-open"], WORKER_ENV)
    assert res["comment"].get("ok") is True, res
    assert MARKER not in res["env"], res


def test_dashboard_from_worker_shell_drops_the_dead_workers_task_identity(tmp_path):
    """Sessions hosted by the dashboard must not believe they are the (finished) worker's run."""
    res = _run(tmp_path, ["dashboard", "--no-open"], WORKER_ENV)
    for key in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_WORKSPACE", "HERMES_KANBAN_RUN_ID"):
        assert key not in res["env"], res


def test_dashboard_keeps_operator_board_pins_without_worker_evidence(tmp_path):
    pins = {"HERMES_KANBAN_BOARD": "ops", "HERMES_KANBAN_DB": "@DB@"}
    res = _run(tmp_path, ["dashboard", "--no-open"], pins)
    assert res["env"].get("HERMES_KANBAN_BOARD") == "ops", res
    assert res["env"].get("HERMES_KANBAN_DB"), res
    assert res["comment"].get("ok") is True, res
