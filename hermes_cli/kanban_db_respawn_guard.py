"""Respawn guard: the per-card decision whether a ready/review task may be
re-spawned on this tick.

Split out of ``hermes_cli.kanban_db_dispatch``; origin-resident helpers are
reached late-bound via ``_kb`` (import-cycle breaking) so monkeypatching
``kanban_db.<name>`` keeps working. ``kanban_db_dispatch`` re-imports
:func:`check_respawn_guard` at the bottom of the module — callers and tests
keep reading/patching ``kanban_db_dispatch.check_respawn_guard``.
"""

from __future__ import annotations

import re
import sqlite3
import time
from typing import Any
from typing import Iterator
from typing import Optional

# Patterns in a failed run's recorded error that indicate a quota / auth
# blocker. These errors won't resolve by retrying immediately — auto-block
# instead. The auth family is a curated list, not an open `auth\w*` stem: that
# stem also matched ordinary English words like "author"/"authored"/
# "authoring"/"authoritative" in worker progress prose, parking a healthy card
# forever (#117009).
_RESPAWN_BLOCKER_RE = re.compile(
    r"\b(quota|rate[\s_\-]?limit|429|403|"
    r"auth|authenticat(?:e|es|ed|ing|ion)|authoriz(?:e|es|ed|ing|ation)|"
    r"authoris(?:e|es|ed|ing|ation)|authz|"
    r"unauthorized|forbidden|billing|subscription|"
    r"access[\s_]denied|permission[\s_]denied|"
    r"invalid[\s_]api[\s_]key)\b",
    re.IGNORECASE,
)

# Within this window a completed run counts as "recent proof"; don't re-spawn.
_RESPAWN_GUARD_SUCCESS_WINDOW = 3600  # 1 hour

# Within this window a GitHub PR URL in a comment blocks re-spawn.
_RESPAWN_GUARD_PR_WINDOW = 86400  # 24 hours

_RESPAWN_GUARD_PR_URL_RE = re.compile(
    r"https?://github\.com/[^/\s]+/[^/\s]+/pull/\d+",
    re.IGNORECASE,
)


def check_respawn_guard(
    conn: sqlite3.Connection, task_id: str, *, lane: str = "ready",
) -> Optional[str]:
    """Return a guard reason if ``task_id`` should NOT be re-spawned, else None.

    Called per ready/review row before any claim attempt. Priority order:
    ``"infrastructure_cooldown"`` (latest run is a ``spawn_failed`` the host
    refused — no restart-safe scope — within the cooldown; never counted),
    ``"rate_limit_cooldown"`` (latest run ``rate_limited`` within the cooldown;
    checked BEFORE ``blocker_auth`` because the run's own recorded error is
    quota-flavored and would otherwise park the task forever — that path never
    increments ``consecutive_failures``), ``"blocker_auth"`` (the evidence
    picked by ``_blocker_evidence`` matches a quota/auth pattern while the
    task's ``last_failure_error`` stamp still stands — ``unblock_task``,
    ``complete_task`` or ``assign_task`` to a different profile NULLs the stamp, and a cleared
    stamp is the operator's "retry"; the breaker still trips eventually), then
    for the ready lane only ``"recent_success"`` (completed run within the window, unless
    a re-queue event arrived after it — a deliberate re-run) and ``"active_pr"``
    (PR URL in a recent comment; re-spawning risks a duplicate PR — unless a
    handoff or an explicit requeue (unblock, promotion, status → ready)
    followed the comment: the card was put back to work on that PR). The
    review lane skips the last two: they are the *inputs* to a review handoff.
    Stale / dead claim locks are NOT a guard reason — the reclaim
    passes own those.
    """
    row = conn.execute(
        "SELECT last_failure_error FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()
    if row is None:
        return None

    now = int(time.time())

    # 1. Rate-limit cooldown — see docstring for why this precedes blocker_auth.
    #    LATEST run only: a newer crash/completion supersedes the rate-limit run.
    #    An infrastructure spawn refusal (#114720) shares the cooldown: the host
    #    condition is not the card's (its text may still say 403), so it retries
    #    forever, spaced, and reaches neither the breaker nor blocker_auth.
    rl_cooldown = _kb._resolve_rate_limit_cooldown_seconds()
    latest_run = conn.execute(
        "SELECT outcome, ended_at, metadata, error FROM task_runs "
        "WHERE task_id = ? AND ended_at IS NOT NULL "
        "ORDER BY ended_at DESC, id DESC LIMIT 1",  # runs end on whole seconds: the later insert wins a tie
        (task_id,),
    ).fetchone()
    infrastructure = (latest_run is not None and latest_run["outcome"] == "spawn_failed"
                      and bool(_kb._json_dict(latest_run["metadata"]).get("infrastructure")))
    ended_at = _kb._to_epoch(latest_run["ended_at"]) if infrastructure else None
    if rl_cooldown > 0 and ended_at is not None and (now - ended_at) < rl_cooldown:
        return "infrastructure_cooldown"
    # An infrastructure crash (t_0f0cc0e1) backs off exponentially: the cooldown doubles with each
    # one in the window, so a sick owner is not hammered, and the card still comes back by itself.
    if (latest_run is not None and latest_run["outcome"] == "crashed" and rl_cooldown > 0
            and _kb._json_dict(latest_run["metadata"]).get("infrastructure")):
        from hermes_cli import kanban_db_dispatch as _kbd
        crashed_at = _kb._to_epoch(latest_run["ended_at"])
        streak = max(1, _kbd._infra_crashes(conn, task_id))
        backoff = min(rl_cooldown * 2 ** (streak - 1), _kbd.INFRA_BACKOFF_CAP_SECONDS)
        if crashed_at is not None and (now - crashed_at) < backoff:
            return "infrastructure_cooldown"
    if latest_run is not None and latest_run["outcome"] == "rate_limited":
        if rl_cooldown <= 0:
            # Cooldown disabled — respawn immediately, skipping blocker_auth so
            # the stamped rate-limit text doesn't re-trap the task.
            return None
        ended_at = _kb._to_epoch(latest_run["ended_at"])
        if ended_at is not None and (now - ended_at) < rl_cooldown:
            return "rate_limit_cooldown"
        # Cooldown elapsed — return early so blocker_auth doesn't catch the
        # stamped rate-limit text; this path intentionally retries forever
        # (spaced by the cooldown) until quota returns or a real run supersedes it.
        return None

    # 2. Quota / auth blocker: retrying immediately will not help.  The text
    #    judged is normally the LATEST ended run's own ``error`` (fallbacks in
    #    ``_blocker_evidence``), not the task-level ``last_failure_error``:
    #    that stamp is only written on failures and cleared only on success,
    #    unblock, a manual reclaim, reassignment or a board transfer, so a later run ending ``blocked``/
    #    ``review_requested``/``changes_requested`` leaves a stale quota
    #    string parked over evidence that no longer holds it (#119070).  The
    #    stamp still gates the match (``_blocker_evidence`` returns None while
    #    it is NULL) because NULLing it is the operator's "retry"; without the
    #    gate, a cleared task would re-park on the same run's error with no CLI
    #    escape left.  A plain crash is different: its
    #    persisted error includes the worker's last captured output, which is
    #    context rather than a diagnosis and may contain benign commands such
    #    as ``claude auth status`` (#117097).
    err = _blocker_evidence(row["last_failure_error"], latest_run)
    latest_outcome = latest_run["outcome"] if latest_run is not None else None
    if err and latest_outcome != "crashed" and not infrastructure and _RESPAWN_BLOCKER_RE.search(err):
        return "blocker_auth"

    # Review-lane spawns stop here: a recent completed run and a fresh PR URL
    # are the canonical *inputs* to a review handoff, not duplicate-work signals.
    if lane == "review":
        return _review_loop_guard(conn, task_id)

    # 3. Completed run within guard window. Exception: an explicit re-queue
    #    AFTER that success (done→ready drag, re-promotion, unblock, reclaim) is
    #    a deliberate "run it again" — otherwise a manual done→ready would sit
    #    silently held until the window elapses.
    success = max((t for t, _ in _rows_since(
        conn, "task_runs", task_id, now - _RESPAWN_GUARD_SUCCESS_WINDOW, "AND outcome = 'completed'")), default=None)
    if success is not None and not any(_rows_since(
            conn, "task_events", task_id, success, "AND kind IN ('status', 'promoted', 'promoted_manual', 'unblocked', 'reclaimed')")):
        return "recent_success"

    # 4. GitHub PR URL in a recent comment — prior worker already opened a PR.
    #    Exception: a handoff AFTER the newest PR comment (operator reassign,
    #    reviewer changes_requested, review reopen) names the profile that must
    #    now work on THAT PR — a closer or the implementer finishing it, not a
    #    duplicate implementation (#111910). So does an explicit requeue after
    #    it (unblock, promotion, a status move to ready), the same "run it
    #    again" step 3 honours: the card was parked on that PR and was put back
    #    on purpose to finish or merge it. A crash/reclaim is neither, so the
    #    worker that opened the PR is still not re-spawned against it.
    #    Only the card's own people count: a PR URL pasted by someone else (another
    #    bot linking an unrelated PR) is not evidence this card already opened one.
    own = _own_authors(conn, task_id)
    pr_times = [t for t, c in _rows_since(conn, "task_comments", task_id, now - _RESPAWN_GUARD_PR_WINDOW,
                                          cols=", body, author", unreadable=now)  # duplicate-PR risk: fail closed
                if _RESPAWN_GUARD_PR_URL_RE.search(_kb._lossy_text(c["body"]) or "")
                and (_kb._lossy_text(c["author"]) or "").strip().lower() in own]
    if pr_times:
        # Strictly after: a same-second tie stays guarded (fail closed).
        if any(_lifts_active_pr(e["kind"], e["payload"]) for _, e in _rows_since(
                conn, "task_events", task_id, max(pr_times),
                f"AND kind IN {_ACTIVE_PR_LIFT_KINDS}", cols=", kind, payload", strict=True)):
            return None
        return "active_pr"

    return None


def _own_authors(conn: sqlite3.Connection, task_id: str) -> set[str]:
    """Lower-cased names whose PR comments count: the card's assignee every
    profile that ran it, and past assignees."""
    names = {r[0] for r in conn.execute("SELECT assignee FROM tasks WHERE id = ?", (task_id,))}
    names |= {r[0] for r in conn.execute("SELECT DISTINCT profile FROM task_runs WHERE task_id = ?", (task_id,))}
    # Past owners too: an unassign or handoff must not turn the implementer's own PR comment foreign.
    for (payload,) in conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind IN ('created', 'assigned')", (task_id,)):
        data = _kb._json_or(payload, {})
        if isinstance(data, dict):
            names |= {data.get("assignee"), data.get("from")}
    return {str(n).strip().lower() for n in names if n}


_GUARD_TIME_COLS = {"task_runs": "ended_at", "task_events": "created_at", "task_comments": "created_at"}

# Failing outcomes whose ``_record_task_failure`` path stamps ``last_failure_error`` together
# with closing the run: when such a run carries no text of its own, the stamp stands in for it.
_STAMPING_OUTCOMES = frozenset({"spawn_failed", "timed_out", "gave_up"})


def _blocker_evidence(stamp: Any, latest_run: Optional[sqlite3.Row]) -> Optional[str]:
    """Text that may still claim a quota/auth blocker, or None.

    None while the stamp is cleared (the operator's retry latch). Otherwise the latest ended run's
    own ``error``; the stamp stands in when there is no ended run at all (boards migrated from
    ``last_spawn_error``) or the latest run is a stamping failure that recorded no text."""
    if stamp is None:
        return None
    if latest_run is None:
        return _kb._lossy_text(stamp)
    if latest_run["error"] is not None:
        return _kb._lossy_text(latest_run["error"])
    return _kb._lossy_text(stamp) if latest_run["outcome"] in _STAMPING_OUTCOMES else None


def _rows_since(conn: sqlite3.Connection, table: str, task_id: str, since: int, where: str = "", *,
                cols: str = "", strict: bool = False, unreadable: Optional[int] = None) -> Iterator[tuple[int, Any]]:
    """``(epoch, row)`` for ``task_id``'s ``table`` rows timed at/after ``since`` (after, if ``strict``).
    SQLite sorts TEXT above every INTEGER, so the indexed range also returns every text stamp (written
    outside the mutators, #97455); those are decided on their parsed epoch. An unreadable time is
    dropped (never guards or lifts) unless the caller substitutes ``unreadable``."""
    col = _GUARD_TIME_COLS[table]
    sql = f"SELECT {col}{cols} FROM {table} WHERE task_id = ? {where} AND {col} {'>' if strict else '>='} ?"
    for row in conn.execute(sql, (task_id, since)):
        t = _kb._to_epoch(row[0])
        t = unreadable if t is None else t
        if t is not None and (t > since if strict else t >= since):
            yield t, row


# Events after the newest PR comment that lift ``active_pr``: handoffs (filtered by
# ``_is_handoff_event``) and explicit requeues. ``reclaimed``/``crashed`` are absent on purpose.
_ACTIVE_PR_LIFT_KINDS = ("assigned", "changes_requested", "review_reopened",
                         "unblocked", "promoted", "promoted_manual", "status")


def _lifts_active_pr(kind: str, payload: Optional[str]) -> bool:
    """A handoff, or an explicit requeue of the card. ``unblocked``, ``promoted``
    and ``promoted_manual`` are always deliberate. A ``status`` event lifts only
    when it moved the card to ``ready``: the cascade's ``status`` → ``todo``
    (ancestor reopened) is not a requeue, and its later ``promoted`` is the one
    that counts. A missing or unreadable status payload fails closed."""
    if kind in ("unblocked", "promoted", "promoted_manual"):
        return True
    if kind == "status":
        data = _kb._json_or(payload, {})
        return isinstance(data, dict) and data.get("status") == "ready"
    return _is_handoff_event(kind, payload)


def _is_handoff_event(kind: str, payload: Optional[str]) -> bool:
    """Only an ``assigned`` event that moves the card to a DIFFERENT profile is
    a handoff. A no-op re-assign (dev→dev via CLI/dashboard/``reassign
    --reclaim``), an unassign, or the dispatcher's own
    ``kanban.default_assignee`` write would otherwise lift ``active_pr`` for
    the very implementer that opened the PR. Events without ``from`` (written
    before it was recorded) are not trusted as handoffs — fail closed."""
    if kind != "assigned":
        return True
    data = _kb._json_or(payload, {})
    if not isinstance(data, dict) or data.get("source") == "kanban.default_assignee":
        return False
    to = data.get("assignee")
    return bool(to) and "from" in data and data["from"] != to


from hermes_cli import kanban_db as _kb


_REVIEW_LOOP_LIMIT = 2


def _review_loop_guard(conn: sqlite3.Connection, task_id: str) -> Optional[str]:
    """Review-lane guard against an implementer re-spawned as its own reviewer.

    ``"review_self"``: the card's assignee is the profile that ran the latest
    ``review_requested`` handoff, so it has no reviewer role and would only hand
    back to review forever; the card waits for a human. ``"review_loop_breaker"``:
    ``_REVIEW_LOOP_LIMIT`` consecutive ``review_requested`` runs with no
    ``completed`` / ``changes_requested`` run (or ``review_reopened`` event)
    between them. Fail closed: an unreadable time counts as inside the streak.
    """
    row = conn.execute("SELECT assignee FROM tasks WHERE id = ?", (task_id,)).fetchone()
    assignee = (row["assignee"] or "").strip() if row is not None else ""
    handoff = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'review_requested' "
        "ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
    implementer = _kb._json_dict(handoff["payload"] if handoff is not None else None).get("implementer")
    if assignee and isinstance(implementer, str) and implementer.strip() == assignee:
        return "review_self"
    reopened = conn.execute(
        "SELECT MAX(created_at) FROM task_events WHERE task_id = ? AND kind = 'review_reopened'",
        (task_id,)).fetchone()[0]
    reopened = _kb._to_epoch(reopened) if reopened is not None else None
    streak = 0
    for run in conn.execute(
            "SELECT outcome, ended_at FROM task_runs WHERE task_id = ? AND ended_at IS NOT NULL "
            "ORDER BY id DESC", (task_id,)):
        ended = _kb._to_epoch(run["ended_at"])
        if reopened is not None and ended is not None and ended <= reopened:
            break
        if run["outcome"] in ("completed", "changes_requested"):
            break
        if run["outcome"] == "review_requested":
            streak += 1
    return "review_loop_breaker" if streak >= _REVIEW_LOOP_LIMIT else None


_REVIEW_LOOP_REASONS = frozenset({"review_self", "review_loop_breaker"})
