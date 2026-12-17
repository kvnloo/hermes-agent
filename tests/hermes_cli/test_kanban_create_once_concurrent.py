"""create_task with one idempotency_key returns one card under concurrent creators."""

from __future__ import annotations

import threading

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(kb.Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.mark.parametrize("harness", ["t3", "agy", "codex", "claude", "hermes"])
def test_concurrent_create_with_same_key_makes_one_card(kanban_home, harness):
    key = f"ask:{harness}:A1"
    ids: list[str] = []
    barrier = threading.Barrier(8)

    def create(i: int) -> None:
        conn = kbc.connect()
        try:
            barrier.wait()
            ids.append(
                kb.create_task(
                    conn,
                    title=f"{harness} ask",
                    assignee=harness,
                    idempotency_key=key,
                    created_by=harness,
                    creator_task_id="t_parent" if i % 2 else None,
                )
            )
        finally:
            conn.close()

    threads = [threading.Thread(target=create, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(ids) == 8
    assert len(set(ids)) == 1
    conn = kbc.connect()
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE idempotency_key = ?", (key,)
        ).fetchone()[0]
    finally:
        conn.close()
    assert n == 1
