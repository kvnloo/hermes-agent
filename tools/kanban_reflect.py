"""Failure reflection for kanban workers.

A worker that hits a wall has two exits. ``kanban_block`` ends the run and
pages a human. ``kanban_question`` (this module) records a reflection on the
card and on the ask's orchestrator, then lets the run continue.

Only Kevin's gates may stop a run for a human: see :data:`GATES`. Every other
failure goes to the orchestrator as a question. An env-type block
(``capability`` / ``transient``) whose reason repeats an earlier reason on
another card is refused with a pointer to the earlier card, so the recorded
fix surfaces instead of a second page.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from typing import Optional

GATES = (
    "money",
    "secrets",
    "sudo",
    "delete_outside_sandbox",
    "push_to_main",
    "post_as_owner",
    "copy_over_5gb",
)
ENV_BLOCK_KINDS = frozenset({"capability", "transient"})
SIG_PREFIX = "sig:"
_SCAN_LIMIT = 1000


def signature(text: str) -> str:
    """Stable id for "the same failure": digits, hex ids and paths collapse."""
    t = text.lower()
    t = re.sub(r"t_[0-9a-f]{6,}", "T", t)
    t = re.sub(r"0x[0-9a-f]+|[0-9a-f]{8,}", "H", t)
    t = re.sub(r"\d+", "N", t)
    t = re.sub(r"(/[\w.@+-]+)+", "P", t)
    t = re.sub(r"\W+", " ", t).strip()[:160]
    return hashlib.sha1(t.encode()).hexdigest()[:12]


def orchestrator_ids(conn: sqlite3.Connection, task_id: str) -> list[str]:
    """The creating task, else the parents. Empty when the card was made by a human."""
    import json

    row = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'created' "
        "ORDER BY id ASC LIMIT 1",
        (task_id,),
    ).fetchone()
    if row and row["payload"]:
        try:
            creator = json.loads(row["payload"]).get("creator_task_id")
        except (ValueError, AttributeError):
            creator = None
        if creator:
            return [creator]
    rows = conn.execute(
        "SELECT parent_id FROM task_links WHERE child_id = ?", (task_id,)
    ).fetchall()
    return [r["parent_id"] for r in rows]


def prior_occurrences(conn: sqlite3.Connection, task_id: str, sig: str) -> list[str]:
    """Other cards that already blocked or asked about this failure."""
    needle = f"{SIG_PREFIX} {sig}"
    seen: list[str] = []

    def add(tid: str) -> None:
        if tid != task_id and tid not in seen:
            seen.append(tid)

    for r in conn.execute(
        "SELECT task_id FROM task_comments WHERE body LIKE ? "
        "ORDER BY id DESC LIMIT ?",
        (f"%{needle}%", _SCAN_LIMIT),
    ):
        add(r["task_id"])
    for r in conn.execute(
        "SELECT task_id, summary FROM task_runs WHERE outcome = 'blocked' "
        "AND summary IS NOT NULL ORDER BY id DESC LIMIT ?",
        (_SCAN_LIMIT,),
    ):
        if signature(r["summary"]) == sig:
            add(r["task_id"])
    return seen


def format_question(
    *, sig: str, fired: str, question: str, next_step: str,
    owner: Optional[str], gate: Optional[str], seen_on: list[str],
) -> str:
    lines = [
        "QUESTION (run continues, card not blocked)",
        f"{SIG_PREFIX} {sig}",
        f"fired: {fired}",
    ]
    if owner:
        lines.append(f"owner: {owner}")
    lines.append(f"seen before on: {', '.join(seen_on) if seen_on else 'no other card'}")
    if gate:
        lines.append(f"gate: {gate}")
    lines.append(f"question: {question}")
    lines.append(f"meanwhile: {next_step}")
    return "\n".join(lines)
