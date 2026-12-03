"""Revision tokens for triage decisions made against a board snapshot."""

from __future__ import annotations

import hashlib
import json
import sqlite3


def triage_revision(conn: sqlite3.Connection, task_id: str) -> str | None:
    """Return an opaque token for a triage card, or None if it is not in triage.

    Planners must read the inputs to their decision and this token in the
    same read transaction. The writer compares it under BEGIN IMMEDIATE.
    Only board-local state is covered, not external policy or approval stores.
    """
    owns_snapshot = not conn.in_transaction
    if owns_snapshot:
        conn.execute("BEGIN")
    try:
        row = conn.execute(
            "SELECT * FROM tasks WHERE id = ? AND status = 'triage'", (task_id,),
        ).fetchone()
        if row is None:
            return None
        comments = conn.execute(
            "SELECT id, author, body, created_at FROM task_comments WHERE task_id = ? ORDER BY id",
            (task_id,),
        )
        links = conn.execute(
            """SELECT l.parent_id, l.child_id, t.status FROM task_links l
               LEFT JOIN tasks t ON t.id = l.parent_id WHERE l.child_id = ?
               UNION ALL
               SELECT l.parent_id, l.child_id, t.status FROM task_links l
               LEFT JOIN tasks t ON t.id = l.child_id WHERE l.parent_id = ?
               ORDER BY 1, 2""",
            (task_id, task_id),
        )
        event = conn.execute(
            "SELECT MAX(id) FROM task_events WHERE task_id = ?", (task_id,),
        ).fetchone()[0]
        payload = [tuple(row), list(map(tuple, comments)), list(map(tuple, links)), event]
        return hashlib.sha256(json.dumps(payload).encode()).hexdigest()
    finally:
        if owns_snapshot:
            conn.rollback()
