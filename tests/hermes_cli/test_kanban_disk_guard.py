"""The kanban dispatcher spawns no worker while the shared disk gate reads critical (#158790).

Before: workers kept being spawned into a critically full volume and failed after spending model
calls when persistence writes hit ENOSPC.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd

pytestmark = pytest.mark.real_disk_guard


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _spawner(spawns: list[str]):
    def fake_spawn(task, workspace, board=None):
        spawns.append(task.id)
        return 42

    return fake_spawn


def _unreachable_free_mb(path: Path) -> int:
    return (shutil.disk_usage(path).free // (1024 * 1024)) + 1024


def _set_floor(home: Path, free_mb: int) -> None:
    (home / "config.yaml").write_text(f"runtime:\n  disk_critical_free_mb: {free_mb}\n", encoding="utf-8")


def test_critical_disk_spawns_nothing_and_keeps_tasks_ready(
    kanban_home: Path, all_assignees_spawnable
) -> None:
    _set_floor(kanban_home, _unreachable_free_mb(kanban_home))
    spawns: list[str] = []
    with kbc.connect() as conn:
        ids = [kb.create_task(conn, title=t, assignee="alice") for t in ("a", "b")]
        res = kbd.dispatch_once(conn, spawn_fn=_spawner(spawns))
        statuses = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM tasks")}
    assert spawns == [] and res.spawned == []
    assert res.disk_pressure == "critical"
    assert all(statuses[i] == "ready" for i in ids), statuses
    assert "disk_pressure=critical" in kbd.describe_suppression([res])


def test_healthy_disk_dispatches_normally(kanban_home: Path, all_assignees_spawnable) -> None:
    _set_floor(kanban_home, 0)
    spawns: list[str] = []
    with kbc.connect() as conn:
        kb.create_task(conn, title="a", assignee="alice")
        res = kbd.dispatch_once(conn, spawn_fn=_spawner(spawns))
    assert len(spawns) == 1
    assert res.disk_pressure is None


def test_kanban_dispatch_cli_reports_critical_disk_pressure(
    kanban_home: Path, all_assignees_spawnable, capsys
) -> None:
    import json
    from argparse import Namespace
    from hermes_cli import kanban_ops

    (kanban_home / "config.yaml").write_text(
        "runtime:\n  disk_critical_free_mb: 0\n  disk_critical_used_percent: 0.01\n",
        encoding="utf-8",
    )
    with kbc.connect() as conn:
        kb.create_task(conn, title="queued-card", assignee="alice")
    args = Namespace(max=None, dry_run=False, json=True, board=None)
    assert kanban_ops._cmd_dispatch(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["spawned"] == []
    assert payload["disk_pressure"] == "critical"

    args_text = Namespace(max=None, dry_run=False, json=False, board=None)
    assert kanban_ops._cmd_dispatch(args_text) == 0
    assert "Disk pressure critical" in capsys.readouterr().out
