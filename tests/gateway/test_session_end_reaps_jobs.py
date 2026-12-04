"""The gateway's session-end finalize kills the jobs an ended session left running.

A kanban card's turns run in managed workers that keep their background jobs between turns, so no
agent close on the owner ever matched them: a card's dev server outlived its session for 13 h
(ledger ``kanban-worker-bg-proc-outlives-card``). Every gateway session end (viewer close,
``/new``, expiry, shutdown) runs ``_finalize_session_off_loop``; that is where they now die.
Real processes, real registry, real state.db.
"""
import asyncio
import sys

import psutil
import pytest

from gateway.run import GatewayRunner
from tests.waiting import wait_until

pytestmark = pytest.mark.platforms("linux", "macos")


def _alive(pid, created):
    try:
        proc = psutil.Process(pid)
        return proc.create_time() == created and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def test_finalize_off_loop_kills_the_ended_sessions_unpersisted_jobs(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_session
    db = open_persistence(profile_scope(home=tmp_path))
    seed_session(db, "card-run", "kanban")
    db.sessions.end("card-run", "ws_orphan_reap")
    db.close()
    from hermes_cli import lifecycle
    monkeypatch.setattr(lifecycle, "finalize_session", lambda **kwargs: [])
    from terminal_backends.process_registry import process_registry

    monkeypatch.setenv("HERMES_SESSION_ID", "card-run")
    server = f"{sys.executable} -m http.server 0 -b 127.0.0.1"
    job = process_registry.spawn_local(server, task_id="default", owner_task_id="worker-turn-uuid")
    kept = process_registry.spawn_local(server, task_id="default", owner_task_id="worker-turn-uuid",
                                        persist_on_release=True)
    monkeypatch.delenv("HERMES_SESSION_ID")
    created = {s.id: psutil.Process(s.pid).create_time() for s in (job, kept)}
    try:
        runner = object.__new__(GatewayRunner)
        asyncio.run(runner._finalize_session_off_loop(session_id="card-run", platform="kanban",
                                                      reason="ws_orphan_reap"))
        wait_until(lambda: process_registry.get(job.id).exited, timeout=15)
        assert process_registry.get(job.id).termination_source == "agent_close"
        wait_until(lambda: not _alive(job.pid, created[job.id]), timeout=15)
        assert not process_registry.get(kept.id).exited
        assert _alive(kept.pid, created[kept.id])
    finally:
        for s in (job, kept):
            process_registry.kill_process(s.id)
