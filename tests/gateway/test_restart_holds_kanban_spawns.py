"""A pending restart-when-idle briefly holds new Kanban spawns.

12-01 01:20:41 CST: ``hermes gateway restart`` (SIGUSR1) put the default gateway in
restart-when-idle. The embedded dispatcher kept ticking and spawning managed workers into it
(1 -> 5 live in 30 min), so the gateway never went idle; 30 min later an agent "fixed" the stuck
restart with ``launchctl kickstart -k`` and 5 cards died.

Ready cards stay ready during the bounded hold. If the worker finishes in time, restart fires;
otherwise cards can spawn while the request remains pending.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    monkeypatch.setenv("HERMES_KANBAN_DISPATCH_IN_GATEWAY", "1")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name: True)
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda: "ok")
    kb.init_db()
    conn = kbc.connect()
    live = kb.create_task(conn, title="live worker", assignee="evolve")
    kb.claim_task(conn, live)
    ready = [kb.create_task(conn, title=f"ready {i}", assignee="evolve") for i in range(3)]
    conn.close()
    return live, ready


def _statuses(ids):
    conn = kbc.connect()
    try:
        return {tid: kb.get_task(conn, tid).status for tid in ids}
    finally:
        conn.close()


class _Runner:
    """The slice of GatewayRunner the dispatcher watcher and the restart wait read."""

    def __init__(self):
        from gateway.run import GatewayRunner
        self._cls = GatewayRunner
        self._running = True
        self._restart_requested = False
        self._draining = False
        self.live_workers = 1  # the one managed worker already running when the restart lands

    def __getattr__(self, name):
        # Borrow the real mixin methods (watcher, lock helpers, hold predicate) unbound.
        attr = getattr(self._cls, name)
        return attr.__get__(self, type(self)) if callable(attr) else attr


def _run_watcher(runner, monkeypatch, *, ticks: int, on_tick=None, before=None, after=None):
    """Drive the REAL embedded dispatcher watcher for ``ticks`` ticks, threads inlined."""
    import hermes_cli.config as cfg
    import gateway.kanban_watchers as kw

    monkeypatch.setattr(cfg, "load_config", lambda: {"kanban": {
        "dispatch_in_gateway": True, "dispatch_interval_seconds": 1, "auto_decompose": False}})
    spawned: list[str] = []

    def _spawn(task, workspace, *, board=None):
        spawned.append(task.id)
        runner.live_workers += 1
        return None

    monkeypatch.setattr(kbd, "_default_spawn", _spawn)
    count = {"tick": 0}
    yield_to_restart = asyncio.sleep

    async def _inline(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def _no_sleep(_s):
        return None

    async def _between(self, _interval):
        count["tick"] += 1
        if on_tick:
            on_tick(count["tick"])
        if count["tick"] >= ticks:
            self._running = False
        await yield_to_restart(0)

    monkeypatch.setattr(kw, "_to_thread_process_service", _inline)
    monkeypatch.setattr(kw.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(type(runner), "_sleep_between_ticks", _between, raising=False)
    async def _run():
        if before:
            await before()
        await runner._kanban_dispatcher_watcher()
        if after:
            await after()

    asyncio.run(_run())
    return spawned


def test_no_spawn_while_a_restart_waits_for_idle(board, monkeypatch):
    live, ready = board
    runner = _Runner()
    runner._restart_requested = True  # SIGUSR1 landed; restart-when-idle is waiting
    runner._kanban_spawn_gate().hold_for(120)
    spawned = _run_watcher(runner, monkeypatch, ticks=5)
    assert spawned == []
    assert set(_statuses(ready).values()) == {"ready"}
    assert runner.live_workers == 1


def test_the_same_tick_spawns_when_no_restart_is_pending(board, monkeypatch):
    """Control: the hold is the restart, not the fixture (the dispatcher does spawn here)."""
    _live, ready = board
    runner = _Runner()
    spawned = _run_watcher(runner, monkeypatch, ticks=1)
    assert sorted(spawned) == sorted(ready)


def test_dispatch_resumes_after_hold_with_restart_still_pending(board, monkeypatch):
    from gateway import restart_when_idle as rwi
    from gateway.kanban_spawn_gate import KanbanSpawnGate

    _live, ready = board
    runner = _Runner()
    now = [10.0]
    monkeypatch.setattr(runner, "_kanban_gate", KanbanSpawnGate(clock=lambda: now[0]), raising=False)
    monkeypatch.setattr(runner, "_awaitable_work_count", lambda: runner.live_workers)
    monkeypatch.setattr(runner, "_describe_active_work", lambda: [])
    monkeypatch.setattr(runner, "_scale_to_zero_status", lambda *a, **k: None)
    monkeypatch.setattr(rwi, "background_units", lambda _r: [])

    async def _request():
        assert rwi.request_restart(runner, detached=False, via_service=True)

    def _expire_after_first_tick(tick):
        if tick == 1:
            assert set(_statuses(ready).values()) == {"ready"}
            now[0] += rwi._KANBAN_HOLD_S

    async def _still_waiting():
        task = getattr(runner, "_restart_task")
        assert isinstance(task, asyncio.Task) and not task.done()
        assert not runner._draining

    spawned = _run_watcher(runner, monkeypatch, ticks=2, on_tick=_expire_after_first_tick,
                           before=_request, after=_still_waiting)
    assert sorted(spawned) == sorted(ready)
    assert runner._restart_requested and not runner._draining


def test_restart_fires_once_the_live_worker_exits(board, monkeypatch):
    """The incident shape end to end: restart requested with 1 live worker + 3 ready cards.
    The watcher ticks while the restart waits; the worker exits on tick 3; the wait sees idle."""
    from gateway import restart_when_idle as rwi

    _live, ready = board
    runner = _Runner()
    runner._restart_requested = True
    runner._kanban_spawn_gate().hold_for(120)

    def _worker_exits(tick):
        if tick == 3:
            runner.live_workers -= 1

    spawned = _run_watcher(runner, monkeypatch, ticks=6, on_tick=_worker_exits)
    assert spawned == []
    # The real restart wait: no live work and no background units left, so it returns idle (True)
    # instead of waiting for a force.
    runner._awaitable_work_count = lambda: runner.live_workers
    runner._describe_active_work = lambda: []
    runner._scale_to_zero_status = lambda *a, **k: None
    runner._restart_after_turn_timeout = 0.0
    monkeypatch.setattr(rwi, "background_units", lambda _r: [])
    assert asyncio.run(asyncio.wait_for(rwi.await_idle(runner), timeout=2.0)) is True
    assert set(_statuses(ready).values()) == {"ready"}
