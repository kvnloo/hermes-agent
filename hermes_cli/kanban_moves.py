"""Manual Kanban status transitions shared by the CLI and dashboard."""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Optional

from hermes_cli import kanban_db, kanban_workflow


def drag_to(
    conn: sqlite3.Connection, task_id: str, target: str, *,
    expected_status: str | None = None, source: str = "dashboard",
) -> bool:
    """Route moves into ready/todo/triage through lifecycle operations when needed."""
    status = expected_status
    if status is None and target != "triage":
        status = kanban_db._task_status(conn, task_id)
    if target == "ready" and status in ("blocked", "scheduled"):
        return kanban_db.unblock_task(conn, task_id, expected_status=expected_status)
    if target != "triage" and status == "review":
        return kanban_db.reopen_review_task(conn, task_id, to_todo=expected_status is not None and target == "todo")
    return set_status_direct(conn, task_id, target, expected_status=expected_status, source=source)


def set_status_direct(
    conn: sqlite3.Connection, task_id: str, new_status: str, *,
    expected_status: str | None = None, source: str = "dashboard",
) -> bool:
    """Direct status write for drag-drop moves without a structured verb (todo<->ready,
    running<->ready) + a ``status`` event. Leaving ``running`` closes the run as 'reclaimed'
    so attempt history isn't orphaned; the worker is killed only AFTER the txn commits."""
    terminations: list[tuple[Optional[int], Optional[str], Optional[int]]] = []
    effective_status = new_status
    with kanban_db.write_txn(conn):
        prev = conn.execute(
            "SELECT status, current_run_id, worker_pid, claim_lock, worker_started_at FROM tasks WHERE id = ?",
            (task_id,)).fetchone()
        if prev is None or (expected_status is not None and prev["status"] != expected_status):
            return False
        if prev["status"] == "running" and new_status == "ready":
            resume_status = kanban_db._retry_status_for_run(conn, task_id, prev["current_run_id"])
            if resume_status == "review":
                effective_status = "review" if kanban_db._parents_satisfied(conn, task_id) else "todo"
        # Never promote to 'ready' unless all parents are done/archived — otherwise the
        # dispatcher spawns a child whose upstream work hasn't completed.
        if effective_status == "ready" and not kanban_db._parents_satisfied(conn, task_id):
            return False
        was_running = prev["status"] == "running"
        reopening_satisfied_parent = prev["status"] in {"done", "archived"} and effective_status not in {"done", "archived"}
        cur = conn.execute(
            "UPDATE tasks SET status = ?, "
            "  claim_lock = CASE WHEN ? = 'running' THEN claim_lock ELSE NULL END, "
            "  claim_expires = CASE WHEN ? = 'running' THEN claim_expires ELSE NULL END, "
            "  worker_pid = CASE WHEN ? = 'running' THEN worker_pid ELSE NULL END "
            "WHERE id = ?",
            (effective_status,) * 4 + (task_id,))
        if cur.rowcount != 1:
            return False
        run_id = None
        if was_running and effective_status != "running" and prev["current_run_id"]:
            run_id = kanban_db._end_run(
                conn, task_id, outcome="reclaimed", status="reclaimed",
                summary=f"status changed to {effective_status} ({source}/direct)")
            terminations.append((prev["worker_pid"], prev["claim_lock"], prev["worker_started_at"]))
        conn.execute(
            "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) VALUES (?, ?, 'status', ?, ?)",
            (task_id, run_id, json.dumps({"status": effective_status, "requested_status": new_status}), int(time.time())))
        if reopening_satisfied_parent:
            # Domain-layer invalidation composes via a savepoint inside our txn and hands
            # back worker terminations to perform post-commit.
            result = kanban_db.invalidate_descendants_for_parent_reopen(conn, task_id, author=source)
            terminations.extend(result["terminations"])
    for pid, claim_lock, started_at in terminations:
        kanban_db._terminate_reclaimed_worker(pid, claim_lock, started_at=started_at)
    # Re-opening something may have made children stale.
    if effective_status in {"done", "ready", "review"}:
        kanban_db.recompute_ready(conn)
    return True


def move_task(conn: sqlite3.Connection, task_id: str, target: str, *, summary: str | None = None) -> tuple[str, str]:
    """Apply the manual workflow and return the original and resulting statuses.

    Each underlying write checks the observed status again inside its transaction,
    so a dispatch or operator action racing this move cannot change its meaning.
    """
    status = kanban_db._task_status(conn, task_id)
    if status is None:
        raise ValueError(f"task {task_id} not found")
    if not kanban_workflow.DEFAULT_WORKFLOW.can_move(status, target):
        raise ValueError(f"move {status!r} -> {target!r} is not allowed for {task_id}")
    if summary is not None and target not in {"done", "review"}:
        raise ValueError("--summary is only supported when moving to done or review")

    if target in {"ready", "done", "review"}:
        parents = kanban_db.unsatisfied_parents(conn, task_id)
        if parents:
            detail = ", ".join(f"{tid} ({state})" for tid, state in parents)
            raise ValueError(f"cannot move {task_id} to {target!r}: unsatisfied parents: {detail}")

    handlers = {
        "archived": kanban_db.archive_task,
        "blocked": kanban_db.block_task,
        "scheduled": kanban_db.schedule_task,
        "done": lambda c, t, **kw: kanban_db.complete_task(c, t, summary=summary, force=True, **kw),
        "review": lambda c, t, **kw: kanban_db.request_review(c, t, summary=summary, force=True, **kw),
    }
    handler = handlers.get(target)
    if handler:
        ok = handler(conn, task_id, expected_status=status)
    else:
        ok = drag_to(conn, task_id, target, expected_status=status, source="cli")
    if not ok:
        raise ValueError(f"cannot move {task_id} from {status!r} to {target!r}: status changed or move refused")
    return status, kanban_db._task_status(conn, task_id) or target
