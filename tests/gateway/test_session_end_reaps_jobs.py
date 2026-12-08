"""Gateway session-end finalization reaps unpersisted background jobs left by ended sessions.

Managed-worker turns keep background jobs alive between turns and pass them along only through
the process checkpoint, so AIAgent.close on the owner never matches them. Every gateway session
end runs ``_finalize_session_off_loop``; unpersisted jobs of ended sessions are reaped there
while ``persist_on_release`` jobs survive.
"""

from __future__ import annotations

import asyncio
import sys

import psutil
import pytest

from gateway.run import GatewayRunner
from tests.waiting import wait_until

pytestmark = pytest.mark.platforms("linux", "macos")


def _alive(pid: int, created: float) -> bool:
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
    kept = process_registry.spawn_local(
        server, task_id="default", owner_task_id="worker-turn-uuid", persist_on_release=True
    )
    monkeypatch.delenv("HERMES_SESSION_ID")
    created = {s.id: psutil.Process(s.pid).create_time() for s in (job, kept)}
    try:
        runner = object.__new__(GatewayRunner)
        asyncio.run(
            runner._finalize_session_off_loop(
                session_id="card-run", platform="kanban", reason="ws_orphan_reap"
            )
        )
        wait_until(lambda: process_registry.get(job.id).exited, timeout=15)
        assert process_registry.get(job.id).termination_source == "agent_close"
        wait_until(lambda: not _alive(job.pid, created[job.id]), timeout=15)
        assert not process_registry.get(kept.id).exited
        assert _alive(kept.pid, created[kept.id])
    finally:
        for s in (job, kept):
            process_registry.kill_process(s.id)


def test_tui_teardown_reaps_ended_session_jobs_unless_lease_taken_over(monkeypatch):
    from terminal_backends.process_registry import process_registry
    from tui_gateway.server import _teardown_session

    calls: list[int] = []
    monkeypatch.setattr(process_registry, "reap_ended_session_jobs", lambda: calls.append(1) or 0)

    _teardown_session({"session_key": "tui-taken-over", "_lease_taken_over": True})
    assert calls == []

    _teardown_session({"session_key": "tui-closed"})
    assert calls == [1]
