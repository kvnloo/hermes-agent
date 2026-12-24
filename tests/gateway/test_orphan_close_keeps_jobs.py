"""A chat whose window dropped stays open while one of its jobs still has to report back.

2026-12-24: three PR checks were killed because the chat that started them lost its viewer; the
grace timer ended the chat and ``reap_ended_session_jobs`` killed its jobs, so no result came."""
import asyncio
import subprocess
import sys

import pytest

from tests.fixtures.storage_read import session_row
from tests.gateway.test_local_session_orphan_end import _attach, _capture_timers, _create, _owner, _stored_close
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
        assert armed[-1][0] == 300.0 and sid in authority.orphan_closes
        assert proc.poll() is None and finalized == [] and _stored_close(authority.persistence, sid) is None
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
