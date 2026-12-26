"""Wake a parked /goal once its wait barrier lifts.

A judge ``wait`` (or ``/goal wait``) parks the goal and queues nothing. The classic CLI re-reads the barrier from
its idle hook; a gateway session (Desktop, Android, a messaging thread) had no such trigger, so the goal slept
until somebody typed. The ``/loop`` watcher calls this sweep for each served profile.

The admission identity is derived from the goal round and the wait, so one wait launches at most one turn, across
restarts too. The barrier stays in place until that turn starts (``_goal_continuation_is_current`` clears it), so
a sweep that dies before admitting is simply repeated.
"""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from typing import Any, Optional

logger = logging.getLogger("gateway.run")

# A wait that lifted longer ago than this is left dormant: old goals are not revived by an upgrade or a long outage.
MAX_MISSED_WAKE_S = 24 * 3600
# Session ends that are housekeeping, not the user leaving the conversation.
_RECLAIMED_END_REASONS = frozenset({None, "", "ws_orphan_reap", "idle_timeout", "lru_evict"})


def lifted_wait(state: Any, now: float) -> bool:
    """Whether *state* is an active goal whose wait barrier no longer holds. Read-only."""
    from hermes_cli.goals.manager import _MAX_BARRIER_WAIT_S, _pid_alive, _session_waiting

    if state is None or state.status != "active":
        return False
    since = state.waiting_since or 0.0
    if state.waiting_on_session is not None:
        lifted = not _session_waiting(state.waiting_on_session) or now - since > _MAX_BARRIER_WAIT_S
    elif state.waiting_on_pid is not None:
        lifted = not _pid_alive(state.waiting_on_pid) or now - since > _MAX_BARRIER_WAIT_S
    elif state.waiting_until:
        return 0 <= now - state.waiting_until <= MAX_MISSED_WAKE_S
    else:
        return False
    return lifted and now - since <= MAX_MISSED_WAKE_S


def drop_wait_on_stop(session_id: Optional[str]) -> None:
    """A messaging ``/stop`` also cancels the pending timed wake, even on an idle chat: the goal stays."""
    if not session_id:
        return
    try:
        from hermes_cli.goals import GoalManager

        GoalManager(session_id=session_id).stop_waiting()
    except Exception:  # health: allow BLE001 -- a Stop must never fail on goal bookkeeping
        logger.warning("goal wait not cancelled on stop for session %s", session_id, exc_info=True)


async def wake_lifted_goals(runner: Any, profile: Optional[str]) -> None:
    """Admit one continuation for every idle parked goal of the store in scope."""
    from hermes_cli.goals.manager import list_parked_goals

    now = time.time()
    for sid, state in await runner._run_in_executor_with_context(list_parked_goals):
        if not lifted_wait(state, now):
            continue
        try:
            await _wake_one(runner, sid, state, profile)
        except Exception:  # health: allow BLE001 -- one unwakeable goal must not stop the others; retried next sweep
            logger.warning("goal wake failed for session %s", sid, exc_info=True)


async def _wake_one(runner: Any, sid: str, state: Any, profile: Optional[str]) -> None:
    from agent.estop import check_paused
    from gateway.run_goals import goal_round_key
    from gateway.session_authorities import active_authority
    from gateway.session_automation import GOAL_WAKE, admit_route_wake, route_wake_identity
    from gateway.session_persistence import authority_persistence
    from gateway.session_viewer_automation import viewer_driven
    from hermes_cli.goals import GoalManager, count_active_delegations

    authority = active_authority(runner)
    if authority is None or (persistence := authority_persistence(authority)) is None:
        return
    if check_paused("goal", logger):
        return  # `hermes pause` leaves the wake due

    def locate():
        from hermes_cli.goals.manager import _get_session_db
        from persistence.core.identity import SessionId

        row = (db := _get_session_db()) and db.sessions.get(SessionId(sid))
        if row is None or row.end_reason not in _RECLAIMED_END_REASONS or getattr(row, "archived", False):
            return None
        store = getattr(runner, "session_store", None)
        entry = store.lookup_by_session_id(sid) if store is not None else None
        return row, entry

    found = await runner._run_in_executor_with_context(locate)
    if found is None:
        return
    row, entry = found
    if entry is None and row.source == "local":  # ended and not restored at boot: its chat is still its own
        from gateway.session_local_recovery import restore_local_session
        from persistence.core.errors import AuthorityRefusal

        with suppress(AuthorityRefusal):
            restore_local_session(authority, sid)
            entry = runner.session_store.lookup_by_session_id(sid)
    if entry is None or entry.suspended:
        return
    if (source := runner._restored_source(entry)) is None or viewer_driven(authority, source.chat_id):
        return  # the classic CLI viewer continues its own goal
    if profile and not getattr(source, "profile", None):
        source.profile = profile
    key = runner._session_key_for_source(source)
    adapter = runner._delivery_adapter_for(source)
    if adapter is None or key in runner._running_agents or count_active_delegations(sid):
        return  # busy, or a result is still owed: that turn's judgment picks the wait up
    rows = await asyncio.to_thread(persistence.admissions.list, session_id=authority.logical_owner(sid),
                                   pending_only=False)
    request_id = f"{goal_round_key(state)}:wait-{int(state.waiting_since * 1000)}"
    identity = route_wake_identity(runner, source, GOAL_WAKE, request_id)
    if any(r.request_id == identity or r.status in ("queued", "started", "unknown") for r in rows):
        return  # already launched for this wait, or other input goes first
    if rows and rows[-1].outcome in ("interrupted", "cancelled"):
        return  # a person stopped the latest turn: only their next message moves this goal again
    mgr = GoalManager(session_id=sid)
    prompt = mgr.next_continuation_prompt()
    if not prompt or mgr.state is None or goal_round_key(mgr.state) != goal_round_key(state) or mgr.state.waiting_since != state.waiting_since:
        return  # paused, cleared, replaced or re-parked while we looked
    if not runner._revived_sender_authorized(source, "goal", sid):
        return
    runner._prime_revived_route(adapter, source)
    if await admit_route_wake(runner, adapter, source, prompt, GOAL_WAKE, request_id=request_id):
        logger.info("goal wake: wait lifted, admitted one continuation for session %s (thread %s)", sid,
                    source.thread_id)
    await runner._publish_local_control(source)
