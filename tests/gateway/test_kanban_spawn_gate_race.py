"""A restart's idle check cannot pass between a kanban claim and its admission (t_730c3f59).

#867 snapshotted the hold once per tick on the event loop and then dispatched every board in a
thread, so a restart requested mid-tick could still be followed by claims, and the idle check had
nothing that counted a card between its spawn and its owner admission. The spawn gate makes the
two orderings exhaustive:

* a board that entered before the restart closed the gate is counted (in flight, then
  awaiting admission) until its worker is admitted here or the admission grace runs out;
* a board that enters after cannot claim (``max_spawn=0``).
"""
from __future__ import annotations

import asyncio
import threading

import pytest

from gateway.kanban_spawn_gate import KanbanSpawnGate


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_board_entered_before_close_holds_idle_until_its_spawn_is_admitted():
    gate = KanbanSpawnGate()
    entered, release = threading.Event(), threading.Event()
    admitted: set[str] = set()

    def _board():
        with gate.board() as tick:
            assert tick.allowed
            entered.set()
            release.wait(5)
            tick.spawned = ["t_new"]  # claimed + spawned after the restart was requested

    t = threading.Thread(target=_board)
    t.start()
    assert entered.wait(5)
    gate.close()  # the restart request lands while the board is mid-dispatch
    assert gate.busy(admitted.__contains__)  # in flight: idle cannot pass
    release.set()
    t.join(5)
    assert gate.busy(admitted.__contains__)  # spawned, not yet admitted: still not idle
    assert gate.pending(admitted.__contains__) == ["t_new"]
    admitted.add("t_new")  # the worker is now a managed worker here; active work holds it
    assert not gate.busy(admitted.__contains__)


def test_board_entering_after_close_cannot_claim():
    gate = KanbanSpawnGate()
    gate.close()
    with gate.board() as tick:
        assert tick.allowed is False
    assert not gate.busy()


def test_expired_hold_does_not_let_shutdown_overtake_a_new_claim():
    clock = Clock()
    gate = KanbanSpawnGate(clock=clock)
    gate.hold_for(120.0)
    with gate.board() as tick:
        assert not tick.allowed
    clock.t = 120.0
    assert not gate.busy()
    # A tick can start after the initial idle snapshot but before final close.
    with gate.board() as tick:
        assert tick.allowed
        assert not gate.close_if_idle(lambda _: False)
        tick.spawned = ["t_gap"]
    assert not gate.close_if_idle(lambda _: False)
    assert gate.close_if_idle(lambda task_id: task_id == "t_gap")
    with gate.board() as tick:
        assert not tick.allowed


def test_held_predicate_is_read_under_the_lock_per_board():
    gate = KanbanSpawnGate()
    draining = {"on": False}
    with gate.board(held=lambda: draining["on"]) as first:
        pass
    draining["on"] = True
    with gate.board(held=lambda: draining["on"]) as second:
        pass
    assert (first.allowed, second.allowed) == (True, False)


def test_unadmitted_spawn_stops_holding_after_the_grace():
    """A worker admitted by another gateway's owner never needs this one to stay up."""
    clock = Clock()
    gate = KanbanSpawnGate(admission_grace_s=60.0, clock=clock)
    with gate.board() as tick:
        tick.spawned = ["t_elsewhere"]
    gate.close()
    assert gate.busy()
    clock.t = 59.9
    assert gate.busy()
    clock.t = 60.0
    assert not gate.busy()


# --------------------------------------------------------------------------- with the real dispatcher

from tests.gateway.test_restart_holds_kanban_spawns import (  # noqa: E402
    _Runner, _run_watcher, _statuses, board,  # noqa: F401  (fixture)
)


def test_restart_requested_mid_tick_keeps_the_gateway_from_idling(board, monkeypatch):
    """The incident order: the tick thread is already claiming when SIGUSR1 lands. The first spawn
    happens to coincide with the restart request. The idle wait must not pass until that worker is
    admitted (before: nothing counted it; the gateway drained and the owner refused the worker)."""
    from gateway import restart_when_idle as rwi
    from hermes_cli import kanban_db_dispatch as kbd

    _live, ready = board
    first = {}

    def _spawn_then_restart(task, workspace, *, board=None):
        if not first:
            first["id"] = task.id
            # What request_restart does first, on the loop thread, while this thread dispatches.
            runner._restart_requested = True
            runner._kanban_spawn_gate().close()
        return None

    runner = _Runner()
    runner.live_workers = 0
    monkeypatch.setattr(kbd, "_default_spawn", _spawn_then_restart)
    import gateway.kanban_watchers as kw
    import hermes_cli.config as cfg
    monkeypatch.setattr(cfg, "load_config", lambda: {"kanban": {
        "dispatch_in_gateway": True, "dispatch_interval_seconds": 1, "auto_decompose": False}})

    async def _inline(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def _no_sleep(_s):
        return None

    async def _one_tick(self, _interval):
        self._running = False

    monkeypatch.setattr(kw, "_to_thread_process_service", _inline)
    monkeypatch.setattr(kw.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(type(runner), "_sleep_between_ticks", _one_tick, raising=False)
    asyncio.run(runner._kanban_dispatcher_watcher())

    runner._awaitable_work_count = lambda: 0
    monkeypatch.setattr(rwi, "delegation_units", lambda now: [])
    monkeypatch.setattr(rwi, "process_units", lambda r, now: [])
    monkeypatch.setattr(rwi, "queued_notice_units", lambda r: [])
    monkeypatch.setattr("gateway.kanban_spawn_gate.admitted_here", lambda r, t: False)
    assert set(_statuses(ready).values()) == {"running"}  # claimed by the in-flight board
    assert rwi._idle(runner) is False  # the claims made around the restart request are counted
    units = rwi.background_units(runner)
    assert any(u["kind"] == "kanban_spawn" for u in units), units
    monkeypatch.setattr("gateway.kanban_spawn_gate.admitted_here", lambda r, t: True)
    assert rwi._idle(runner) is True  # admitted: ordinary active-work accounting takes over
