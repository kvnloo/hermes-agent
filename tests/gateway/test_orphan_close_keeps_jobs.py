"""A chat whose window dropped stays open while one of its jobs still has to report back.

2026-12-24: three PR checks were killed because the chat that started them lost its viewer; the
grace timer ended the chat and ``reap_ended_session_jobs`` killed its jobs, so no result came."""
import asyncio
import subprocess
import sys

import pytest

from tests.fixtures.storage_read import session_row
from tests.gateway.test_local_session_orphan_end import (
    _attach, _capture_timers, _create, _owner, _stale_rows, _stored_close,
)
from tests.waiting import async_wait_until


@pytest.fixture
def jobs(tmp_path):
    """Start real processes and record them where a managed worker's jobs are found: the checkpoint."""
    from terminal_backends.process_registry import ProcessRegistry, ProcessSession
    started = []

    def start(session_id, **fields):
        proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], start_new_session=True)
        started.append(proc)
        worker = ProcessRegistry()
        job = ProcessSession(id=f'proc_{proc.pid}', command='sleep', pid=proc.pid, task_id='t',
                             parent_session_id=session_id, **{'notify_on_complete': True, **fields})
        worker._running[job.id] = job
        worker._write_checkpoint()
        return proc
    yield start
    for proc in started:
        proc.kill()
        proc.wait()


async def _drop(tmp_path, monkeypatch):
    armed = _capture_timers(monkeypatch)
    authority, finalized = await _owner(tmp_path, monkeypatch)
    sid = _create(authority).session_id
    viewer, _ = await _attach(authority, sid)
    return armed, authority, finalized, sid, viewer


@pytest.mark.asyncio
async def test_a_dropped_chat_waits_for_its_job_then_ends(tmp_path, monkeypatch, jobs):
    armed, authority, finalized, sid, viewer = await _drop(tmp_path, monkeypatch)
    proc = jobs(sid)
    await viewer.close()
    for fired in range(2):  # it holds for as long as the job runs, not for one extra grace
        armed[-1][1]()
        await async_wait_until(lambda: len(armed) == fired + 2)
        assert armed[-1][0] == 300.0 and sid in authority.orphan_closes and authority.pending_closes == {}
        assert proc.poll() is None and finalized == []
        await async_wait_until(lambda: _stored_close(authority.persistence, sid) is None)
        assert session_row(authority.persistence, sid)['ended_at'] is None

    proc.kill()
    proc.wait()
    armed[-1][1]()
    await async_wait_until(lambda: finalized == ['ws_orphan_reap'])
    assert session_row(authority.persistence, sid)['end_reason'] == 'ws_orphan_reap'
    assert sid not in authority.orphan_closes


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['silent job', 'persisted job', 'other chat', 'kanban card'])
async def test_a_job_that_does_not_need_the_chat_never_holds_it_open(tmp_path, monkeypatch, jobs, case):
    armed, authority, finalized, sid, viewer = await _drop(tmp_path, monkeypatch)
    jobs('someone-else' if case == 'other chat' else sid,
         notify_on_complete=case != 'silent job', persist_on_release=case == 'persisted job')
    if case == 'kanban card':
        from tests.fixtures.storage_holder import raw_holder
        raw_holder(authority.persistence)._conn.execute("UPDATE sessions SET source='kanban' WHERE id=?", (sid,))
    await viewer.close()
    armed[-1][1]()
    await async_wait_until(lambda: finalized == ['ws_orphan_reap'])
    assert session_row(authority.persistence, sid)['end_reason'] == 'ws_orphan_reap'


@pytest.mark.asyncio
async def test_a_viewer_back_during_the_job_check_cancels_the_close(tmp_path, monkeypatch, jobs):
    import gateway.session_viewer_close as viewer_close
    armed, authority, finalized, sid, viewer = await _drop(tmp_path, monkeypatch)
    loop, checking, go = asyncio.get_running_loop(), asyncio.Event(), asyncio.Event()

    def check(_authority, _session_id):
        loop.call_soon_threadsafe(checking.set)
        asyncio.run_coroutine_threadsafe(go.wait(), loop).result(10)
        return False
    monkeypatch.setattr(viewer_close, '_awaits_job', check)
    await viewer.close()
    armed[-1][1]()
    await asyncio.wait_for(checking.wait(), 10)
    await _attach(authority, sid)
    go.set()
    from gateway.session_runtime_workers import mutation_tasks
    await asyncio.gather(*mutation_tasks(authority))
    assert authority.pending_closes == {} and authority.orphan_closes == {} and finalized == []
    assert session_row(authority.persistence, sid)['ended_at'] is None


@pytest.mark.asyncio
async def test_a_job_started_by_a_turn_that_outlived_the_grace_keeps_the_chat(tmp_path, monkeypatch, jobs):
    """The grace runs out mid-turn with no job yet; the turn then starts one and ends."""
    import gateway.session_finite as finite
    armed, authority, finalized, sid, viewer = await _drop(tmp_path, monkeypatch)
    db, started, release = authority.persistence, asyncio.Event(), asyncio.Event()
    procs = []

    async def execute(authority, ref, row):
        started.set()
        await release.wait()
        procs.append(jobs(sid))
        return 'started it; I will report back'
    monkeypatch.setattr(finite, 'execute_finite_admission', execute)
    db.admissions.admit(epoch=authority.epoch, principal_id=authority.sessions[sid].source.user_id,
                        session_id=sid, request_id='r1', payload={'text': 'long turn'})
    from gateway.session_contract import SessionRef
    authority._schedule(SessionRef(authority.profile_id, sid))
    await asyncio.wait_for(started.wait(), 10)
    await viewer.close()
    armed[-1][1]()
    await async_wait_until(lambda: _stored_close(db, sid) is not None)
    release.set()
    await async_wait_until(lambda: len(armed) == 2 or finalized)
    assert finalized == [] and procs[0].poll() is None and sid in authority.orphan_closes
    assert session_row(db, sid)['ended_at'] is None


@pytest.mark.asyncio
async def test_the_startup_close_keeps_a_chat_whose_job_outlived_a_crash(tmp_path, monkeypatch, jobs):
    from gateway.session_viewer_close import arm_startup_orphan_closes
    armed = _capture_timers(monkeypatch)
    _stale_rows(monkeypatch)
    authority, finalized = await _owner(tmp_path, monkeypatch)
    sid = _create(authority).session_id
    jobs(sid)
    arm_startup_orphan_closes(authority, [sid])
    armed[-1][1]()
    await async_wait_until(lambda: len(armed) == 2 or finalized)
    assert finalized == [] and session_row(authority.persistence, sid)['ended_at'] is None


@pytest.mark.asyncio
async def test_never_end_set_while_a_job_holds_the_chat_leaves_both_alone(tmp_path, monkeypatch, jobs):
    armed, authority, finalized, sid, viewer = await _drop(tmp_path, monkeypatch)
    proc = jobs(sid)
    await viewer.close()
    (tmp_path / 'config.yaml').write_text('sessions: {orphan_end_grace_s: 0}\n')
    armed[-1][1]()
    from gateway.session_runtime_workers import mutation_tasks
    await asyncio.gather(*mutation_tasks(authority))
    assert len(armed) == 1 and finalized == [] and proc.poll() is None
    assert authority.pending_closes == {} and _stored_close(authority.persistence, sid) is None
    assert session_row(authority.persistence, sid)['ended_at'] is None


@pytest.mark.asyncio
async def test_jobs_that_cannot_be_read_keep_the_chat(tmp_path, monkeypatch, caplog):
    armed, _authority, finalized, sid, viewer = await _drop(tmp_path, monkeypatch)
    (tmp_path / 'processes.json').write_text('{not json')
    await viewer.close()
    armed[-1][1]()
    await async_wait_until(lambda: len(armed) == 2 or finalized)
    assert finalized == [] and f'Could not read the jobs of {sid}' in caplog.text


def test_a_watch_holds_the_chat_until_it_fires():
    from terminal_backends.process_registry import ProcessRegistry, ProcessSession
    registry = ProcessRegistry()
    job = ProcessSession(id='proc_w', command='serve', task_id='t', parent_session_id='s', watch_patterns=['ready'])
    registry._running[job.id] = job
    assert registry.session_awaits_job({'s'})
    registry._check_watch_patterns(job, 'ready\n')
    assert not registry.session_awaits_job({'s'})


@pytest.mark.parametrize('ask', [{'notify_on_complete': True}, {'watch_patterns': ['ready']}])
def test_the_saved_job_records_what_it_owes(tmp_path, monkeypatch, ask):
    """A gateway that crashes right after the spawn must still know the job reports back."""
    import json
    from terminal_backends.process_registry import process_registry
    from tools.terminal_tool import terminal_tool
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('TERMINAL_ENV', 'local')
    reply = json.loads(terminal_tool(command='sleep 60', background=True, **ask))
    try:
        saved = {entry['session_id']: entry for entry in json.loads((tmp_path / 'processes.json').read_text())}
        assert {key: saved[reply['session_id']][key] for key in ask} == ask
    finally:
        process_registry.kill_process(reply['session_id'])
