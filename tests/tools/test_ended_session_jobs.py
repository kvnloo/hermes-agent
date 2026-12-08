"""A background job dies with the session that started it, unless it was persisted (#41225).

Managed-worker turns keep background jobs between turns and pass them to the next interpreter
only through ``processes.json``. Session teardown and restart recovery must reap unpersisted
jobs whose owning session has ended, while keeping ``persist_on_release``, live, continuation,
and unknown-session jobs alive.
"""

from __future__ import annotations

import json
import sys

import psutil
import pytest

from tests.waiting import wait_until

pytestmark = pytest.mark.platforms("linux", "macos")

_SERVER = f"{sys.executable} -m http.server 0 -b 127.0.0.1"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_session

    db = open_persistence(profile_scope(home=tmp_path))
    seed_session(db, "card-run", "kanban")
    db.sessions.end("card-run", "ws_orphan_reap")
    seed_session(db, "live-run", "kanban")
    seed_session(db, "compressed", "kanban")
    db.sessions.end("compressed", "compression")
    seed_session(db, "compressed-tip", "kanban", parent_session_id="compressed")
    db.close()
    return tmp_path


def _spawn(registry, monkeypatch, parent, **kwargs):
    monkeypatch.setenv("HERMES_SESSION_ID", parent)
    session = registry.spawn_local(_SERVER, task_id="default", owner_task_id=f"uuid-{parent}", **kwargs)
    monkeypatch.delenv("HERMES_SESSION_ID")
    assert session.parent_session_id == parent
    return session


def _identity(pid):
    return pid, psutil.Process(pid).create_time()


def _alive(identity):
    pid, created = identity
    try:
        proc = psutil.Process(pid)
        return proc.create_time() == created and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _result(home, proc_id):
    path = home / "logs" / "process-results" / f"{proc_id}.json"
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else None


def test_session_end_kills_its_unpersisted_jobs_only(home, monkeypatch):
    from terminal_backends.process_registry import ProcessRegistry

    registry = ProcessRegistry()
    ended = _spawn(registry, monkeypatch, "card-run")
    persisted = _spawn(registry, monkeypatch, "card-run", persist_on_release=True)
    live = _spawn(registry, monkeypatch, "live-run")
    compressed = _spawn(registry, monkeypatch, "compressed")
    jobs = {s.id: _identity(s.pid) for s in (ended, persisted, live, compressed)}
    try:
        assert registry.reap_ended_session_jobs() == 1
        wait_until(lambda: not _alive(jobs[ended.id]), timeout=15)
        row = _result(home, ended.id)
        assert row and row["termination_source"] == "agent_close", row
        for kept in (persisted, live, compressed):
            assert _alive(jobs[kept.id]), kept.parent_session_id
    finally:
        for s in (ended, persisted, live, compressed):
            registry.kill_process(s.id)


def test_reap_from_separate_registry_preserves_unadopted_checkpoint_entries(home, monkeypatch):
    """Selective reaping from another registry must keep live and persisted checkpoint entries on disk."""
    from terminal_backends.process_registry import ProcessRegistry

    predecessor = ProcessRegistry()
    ended = _spawn(predecessor, monkeypatch, "card-run")
    persisted = _spawn(predecessor, monkeypatch, "card-run", persist_on_release=True)
    live = _spawn(predecessor, monkeypatch, "live-run")
    jobs = {s.id: _identity(s.pid) for s in (ended, persisted, live)}
    predecessor._write_checkpoint()
    try:
        reaper = ProcessRegistry()
        assert reaper.reap_ended_session_jobs() == 1
        wait_until(lambda: not _alive(jobs[ended.id]), timeout=15)
        assert _alive(jobs[persisted.id]) and _alive(jobs[live.id])
        on_disk = [e["session_id"] for e in json.loads((home / "processes.json").read_text(encoding="utf-8-sig"))]
        assert ended.id not in on_disk
        assert on_disk.count(persisted.id) == 1
        assert on_disk.count(live.id) == 1
    finally:
        for _, (pid, _) in jobs.items():
            try:
                psutil.Process(pid).kill()
            except psutil.NoSuchProcess:
                pass


def test_restart_kills_ended_sessions_jobs_instead_of_adopting_them(home, monkeypatch):
    """Recovering from checkpoint must reap an ended session's unpersisted job instead of adopting it."""
    from terminal_backends.process_registry import ProcessRegistry

    predecessor = ProcessRegistry()
    ended = _spawn(predecessor, monkeypatch, "card-run")
    persisted = _spawn(predecessor, monkeypatch, "card-run", persist_on_release=True)
    live = _spawn(predecessor, monkeypatch, "live-run")
    jobs = {s.id: _identity(s.pid) for s in (ended, persisted, live)}
    predecessor._write_checkpoint()
    try:
        successor = ProcessRegistry()
        assert successor.recover_from_checkpoint() == 2
        wait_until(lambda: not _alive(jobs[ended.id]), timeout=15)
        assert successor.get(ended.id) is None or successor.get(ended.id).exited
        row = _result(home, ended.id)
        assert row and row["termination_source"] == "agent_close", row
        assert _alive(jobs[persisted.id]) and _alive(jobs[live.id])
        assert successor.get(persisted.id) is not None and successor.get(live.id) is not None
        on_disk = {e["session_id"] for e in json.loads((home / "processes.json").read_text(encoding="utf-8-sig"))}
        assert ended.id not in on_disk
    finally:
        for _, (pid, _) in jobs.items():
            try:
                psutil.Process(pid).kill()
            except psutil.NoSuchProcess:
                pass


def test_unknown_or_open_session_is_never_reaped(home, monkeypatch):
    """A job with no state row in this profile or no parent session id must never be reaped."""
    from terminal_backends.process_registry import ProcessRegistry

    registry = ProcessRegistry()
    foreign = _spawn(registry, monkeypatch, "other-profiles-session")
    registry_less = registry.spawn_local(_SERVER, task_id="default")
    ids = {s.id: _identity(s.pid) for s in (foreign, registry_less)}
    try:
        assert registry.reap_ended_session_jobs() == 0
        assert all(not registry.get(proc_id).exited for proc_id in ids)
        assert all(_alive(i) for i in ids.values())
    finally:
        for s in (foreign, registry_less):
            registry.kill_process(s.id)
