"""A parked /goal wakes once when its wait lifts, into the chat thread that owns it."""
import time

import pytest

from gateway.platforms.event import MessageEvent
from gateway.run_goal_wake import drop_wait_on_stop, wake_lifted_goals
from gateway.session_identity import replace_source
from hermes_cli.goals import GoalManager
from hermes_constants import get_hermes_home
from hermes_cli.goals import manager as goals
from tests.gateway.test_automation_compression_media import _admit_human, _discord_owner


async def _parked(tmp_path, monkeypatch, *, lifted=True):
    runner, _, authority, source = await _discord_owner(tmp_path, monkeypatch)
    source = replace_source(source, thread_id="99")
    sid = (await _admit_human(runner, authority, MessageEvent(text="human", source=source, message_id="h"))).ref.session_id
    goals._DB_CACHE.clear()
    mgr = GoalManager(sid)
    mgr.set("finish the report")
    mgr.wait_for_seconds(600, reason="cooldown")
    if lifted:
        _expire(sid, 60)

    async def executor(fn, *args):
        return fn(*args)

    async def publish(_source):
        return None

    runner._run_in_executor_with_context = executor
    runner._publish_local_control = publish
    runner._running_agents = {}
    runner._revived_sender_authorized = lambda *_a: True
    turn = authority.persistence.admissions.claim(epoch=authority.epoch, session_id=sid)  # the chat goes idle
    authority.persistence.admissions.settle(epoch=authority.epoch, admission_id=turn.admission_id,
                                            generation=turn.generation, outcome="completed")
    return runner, authority, sid, source


def _expire(sid, ago):
    mgr = GoalManager(sid)
    mgr.state.waiting_until = time.time() - ago
    mgr._save()


def _rows(authority, sid):
    return authority.persistence.admissions.list(session_id=authority.logical_owner(sid), pending_only=False)


def _wakes(authority, sid):
    return [r for r in _rows(authority, sid) if "goal-continuation" in r.request_id]


@pytest.mark.asyncio
async def test_a_lifted_wait_wakes_the_owning_thread_exactly_once(tmp_path, monkeypatch):
    runner, authority, sid, _ = await _parked(tmp_path, monkeypatch)
    try:
        await wake_lifted_goals(runner, None)
        await wake_lifted_goals(runner, None)
        (wake,) = _wakes(authority, sid)
        assert wake.payload["native_text_v1"]["source"]["thread_id"] == "99"
        assert "finish the report" in wake.payload["text"]
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_only_a_due_timed_wait_holds_an_idle_gateway(tmp_path, monkeypatch):
    from gateway.run_idle_gates import profile_has_due_goal_wait, profile_has_parked_goal

    runner, _, sid, _ = await _parked(tmp_path, monkeypatch, lifted=False)
    try:
        home = get_hermes_home()
        assert profile_has_due_goal_wait(home) and profile_has_parked_goal(home)
        _expire(sid, 60)
        assert not profile_has_due_goal_wait(home) and profile_has_parked_goal(home)
        GoalManager(sid).pause()
        assert not profile_has_parked_goal(home)
    finally:
        runner.session_store.close_all_db_handles()


async def _stale(runner, authority, sid, source, monkeypatch):
    _expire(sid, 3 * 86400)


async def _not_due(*_):
    return None


async def _paused(runner, authority, sid, source, monkeypatch):
    GoalManager(sid).pause()


async def _stopped(runner, authority, sid, source, monkeypatch):
    drop_wait_on_stop(sid)
    assert GoalManager(sid).is_active()


async def _interrupted(runner, authority, sid, source, monkeypatch):
    """The person pressed Stop on a later turn while the goal was parked."""
    await _admit_human(runner, authority, MessageEvent(text="again", source=source, message_id="h2"))
    turn = authority.persistence.admissions.claim(epoch=authority.epoch, session_id=sid)
    authority.persistence.admissions.settle(epoch=authority.epoch, admission_id=turn.admission_id,
                                            generation=turn.generation, outcome="interrupted")


async def _cleared(runner, authority, sid, source, monkeypatch):
    GoalManager(sid).clear()


async def _busy(runner, authority, sid, source, monkeypatch):
    runner._running_agents[runner._session_key_for_source(source)] = object()


async def _delegation(runner, authority, sid, source, monkeypatch):
    monkeypatch.setattr("hermes_cli.goals.count_active_delegations", lambda _sid: 1)


async def _replaced(runner, authority, sid, source, monkeypatch):
    GoalManager(sid).set("a different goal")


async def _cli_viewer(runner, authority, sid, source, monkeypatch):
    """A classic CLI attached to this chat continues its own goal."""
    monkeypatch.setattr("gateway.session_viewer_automation.viewer_driven", lambda *_a: True)


BLOCKERS = {f.__name__[1:]: f for f in (_not_due, _stale, _paused, _stopped, _interrupted, _cleared, _busy,
                                        _delegation, _replaced, _cli_viewer)}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(BLOCKERS))
async def test_nothing_launches(tmp_path, monkeypatch, case):
    runner, authority, sid, source = await _parked(tmp_path, monkeypatch, lifted=case != "not_due")
    try:
        await BLOCKERS[case](runner, authority, sid, source, monkeypatch)
        await wake_lifted_goals(runner, None)
        assert _wakes(authority, sid) == []
    finally:
        runner.session_store.close_all_db_handles()
