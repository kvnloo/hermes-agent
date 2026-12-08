"""Trailing reason tokens after a bulk ``--ids`` list must stay part of the reason."""

from __future__ import annotations

import json
import re

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    return tmp_path


def _create_ids(count: int) -> list[str]:
    out = []
    for i in range(count):
        match = re.search(r"(t_[a-f0-9]+)", kc.run_slash(f"create 'bulk task {i}'"))
        assert match is not None
        out.append(match.group(1))
    return out


def test_bulk_schedule_reason_after_ids_is_kept(kanban_home):
    ids = _create_ids(3)
    out = kc.run_slash(f"schedule {ids[0]} --ids {ids[1]} {ids[2]} 'deferred for review'")
    assert "cannot schedule" not in out, out
    with kbc.connect_closing() as conn:
        for tid in ids:
            assert conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()[0] == "scheduled"
            payload = conn.execute(
                "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'scheduled' ORDER BY id DESC LIMIT 1",
                (tid,),
            ).fetchone()[0]
            assert json.loads(payload)["reason"] == "deferred for review"


def test_bulk_schedule_unquoted_multiword_reason_after_ids_is_kept(kanban_home):
    ids = _create_ids(2)
    out = kc.run_slash(f"schedule {ids[0]} --ids {ids[1]} waiting on upstream release")
    assert "cannot schedule" not in out, out
    with kbc.connect_closing() as conn:
        for tid in ids:
            payload = conn.execute(
                "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'scheduled' ORDER BY id DESC LIMIT 1",
                (tid,),
            ).fetchone()[0]
            assert json.loads(payload)["reason"] == "waiting on upstream release"


def test_bulk_schedule_merges_prefix_and_trailing_reason_around_ids(kanban_home):
    ids = _create_ids(2)
    out = kc.run_slash(f"schedule {ids[0]} paused --ids {ids[1]} until next sprint")
    assert "cannot schedule" not in out, out
    with kbc.connect_closing() as conn:
        for tid in ids:
            payload = conn.execute(
                "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'scheduled' ORDER BY id DESC LIMIT 1",
                (tid,),
            ).fetchone()[0]
            assert json.loads(payload)["reason"] == "paused until next sprint"


def test_bulk_block_and_promote_reason_after_ids_are_kept(kanban_home):
    ids = _create_ids(2)
    block_out = kc.run_slash(f"block {ids[0]} --ids {ids[1]} 'needs design sign-off'")
    assert "cannot block" not in block_out, block_out
    with kbc.connect_closing() as conn:
        for tid in ids:
            assert conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()[0] == "blocked"
            payload = conn.execute(
                "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'blocked' ORDER BY id DESC LIMIT 1",
                (tid,),
            ).fetchone()[0]
            assert json.loads(payload)["reason"] == "needs design sign-off"

    promote_out = kc.run_slash(f"promote {ids[0]} --ids {ids[1]} 'design approved'")
    assert "cannot promote" not in promote_out, promote_out
    with kbc.connect_closing() as conn:
        for tid in ids:
            assert conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()[0] == "ready"
            payload = conn.execute(
                "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'promoted_manual' ORDER BY id DESC LIMIT 1",
                (tid,),
            ).fetchone()[0]
            assert json.loads(payload)["reason"] == "design approved"


def test_bulk_ids_without_any_task_id_reports_usage_error(kanban_home):
    ids = _create_ids(1)
    err = kc.run_slash(f"schedule {ids[0]} --ids notanid")
    assert "needs at least one task id" in err, err
    with kbc.connect_closing() as conn:
        assert conn.execute("SELECT status FROM tasks WHERE id = ?", (ids[0],)).fetchone()[0] == "ready"
