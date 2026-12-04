"""Which kanban events wake the subscribing chat's agent turn.

A wake spends a whole agent turn. Only terminal completion and a true Kevin
gate earn one; retries and routine blocks stay on the board and in the passive
chat ping (the board feed).
"""

from __future__ import annotations

import re
from typing import Any, Iterable

# Always wake: the work finished, died for good, or was routed to a human.
# Review handoffs wake the origin session because someone must act on them.
ALWAYS_WAKE = frozenset(
    {"completed", "gave_up", "block_loop_detected", "review_requested", "changes_requested"}
)

# Retries and progress: never wake.
FEED_ONLY = frozenset({"crashed", "timed_out"})

# kanban_block(kind=...) values that explicitly ask for a human.
HUMAN_BLOCK_KINDS = frozenset({"needs_input", "capability"})

# The seven Kevin gates, matched against a block reason.
_GATES = (
    r"\b(money|payment|pay|purchase|buy|spend|billing|invoice|wire|charge|\$\s?\d)",
    r"\b(secrets?|credentials?|api[ _-]?keys?|tokens?|passwords?|private key)",
    r"\bsudo\b",
    r"\bdelet\w*\b.*\b(outside|passport|media|production|prod)\b|\brm -rf\b",
    r"\bpush(ing)?\b.*\b(to )?(main|master)\b|\bforce[- ]push\b",
    r"\bpost(ing)?\b.*\bas kevin\b|\bas kevin\b.*\bpost",
    r"\bcopy\b.*(>\s?5\s?gb|over 5\s?gb|more than 5\s?gb)",
)
_GATE_RE = re.compile("|".join(_GATES), re.IGNORECASE)


def is_kevin_gate(payload: dict[str, Any] | None) -> bool:
    payload = payload or {}
    if payload.get("kind") in HUMAN_BLOCK_KINDS:
        return True
    return bool(_GATE_RE.search(str(payload.get("reason") or "")))


def wake_kinds(events: Iterable[Any]) -> set[str]:
    """Event kinds in ``events`` that should wake the chat."""
    kinds: set[str] = set()
    for ev in events:
        if ev.kind in ALWAYS_WAKE:
            kinds.add(ev.kind)
        elif ev.kind == "blocked" and is_kevin_gate(ev.payload):
            kinds.add(ev.kind)
    return kinds
