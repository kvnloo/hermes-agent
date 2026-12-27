"""A background job dies with the session that started it, unless it was persisted (#41225).

A kanban card's turns run in managed workers that keep their jobs between turns (``retire_agent``
skips ``close``); the jobs reach the next interpreter only through ``processes.json``. The owner's
session teardown and the gateway's restart recovery never matched those jobs, so a card's
``python3 -m http.server`` outlived its session for hours and a restarted gateway re-adopted it.
Real processes, a real checkpoint file and a real state.db.
"""
import json
import subprocess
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
    db.sessions.end("card-run", "ws_orphan_reap")      # the card's session ended
    seed_session(db, "live-run", "kanban")             # another card still running
    seed_session(db, "compressed", "kanban")
    db.sessions.end("compressed", "compression")
    seed_session(db, "compressed-tip", "kanban", parent_session_id="compressed")  # its live continuation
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
    return json.loads(path.read_text()) if path.exists() else None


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


def test_restart_kills_ended_sessions_jobs_instead_of_adopting_them(home, monkeypatch):
    """The predecessor (a managed worker, or the gateway before its restart) left the jobs in the
    checkpoint; the recovering host must not re-adopt an ended session's non-persisted job."""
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
        on_disk = {e["session_id"] for e in json.loads((home / "processes.json").read_text())}
        assert ended.id not in on_disk
    finally:
        for proc_id, (pid, _) in jobs.items():
            try:
                psutil.Process(pid).kill()
            except psutil.NoSuchProcess:
                pass


def test_unknown_or_open_session_is_never_reaped(home, monkeypatch):
    """No state row (another profile's job in the process-global table) or no session id at all:
    nothing proves the owner ended, so the job stays."""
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


def test_a_handed_off_job_lives_and_dies_with_the_session_it_was_handed_to(home, monkeypatch):
    """A subagent's session ends when it finishes; the job it handed over is its parent's from then on,
    also for another interpreter that only has the checkpoint."""
    from persistence_assembly import open_persistence, profile_scope
    from terminal_backends.process_registry import ProcessRegistry
    registry = ProcessRegistry()
    job = _spawn(registry, monkeypatch, "card-run")
    identity = _identity(job.pid)
    try:
        assert registry.transfer_ownership(
            job.id, from_owner="uuid-card-run", to_owner="parent", to_task_id="parent",
            to_session_key="live-run", to_parent_session_id="live-run") is job
        assert registry.reap_ended_session_jobs() == 0
        assert ProcessRegistry().reap_ended_session_jobs() == 0
        assert _alive(identity)
        db = open_persistence(profile_scope(home=home))
        db.sessions.end("live-run", "ws_orphan_reap")
        db.close()
        assert registry.reap_ended_session_jobs() == 1
        wait_until(lambda: not _alive(identity), timeout=15)
    finally:
        registry.kill_process(job.id)
