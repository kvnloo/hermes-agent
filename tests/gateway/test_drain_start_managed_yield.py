"""t_b9436ad2: managed worker turns yield COOPERATIVELY at drain start, not at the timeout edge.

The stop drain waits on agents PLUS managed worker turns (``uncounted_runtime_work``), while the
timeout WARNING printed only ``_running_agents`` — so one held kanban/polling worker pinned every
restart to the full launchd-capped drain ("drain timed out after 50.1s with 0 active agent(s)",
five times on 2026-11-26), and the overrun left zero settle budget for the authority tasks.
``_stop_drain_active_work`` now sends the same cooperative Stop a user's Stop sends BEFORE the
wait loop, so a yielding worker settles in seconds and the drain exits clean (no timeout path,
``.clean_shutdown`` marker intact). In-process chat agents are untouched.
"""
import asyncio
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from gateway.run import GatewayRunner
from gateway.run_shutdown import GatewayShutdownMixin
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import storage_handle
from tests.gateway.restart_test_helpers import make_restart_runner


@pytest.mark.asyncio
async def test_cooperative_stop_is_sent_once_before_the_drain_loop(monkeypatch):
    runner, _adapter = make_restart_runner()
    runner.session_authority = SimpleNamespace(sessions={}, _managed_workers={})
    order = []

    def fake_stop(r, reason=None):
        order.append(("stop", reason))
        return 0

    async def fake_drain(timeout, cron_timeout=None):
        order.append(("drain", timeout))
        return {}, False

    monkeypatch.setattr("gateway.run_shutdown.stop_managed_turns", fake_stop)
    monkeypatch.setattr(runner, "_drain_active_agents", fake_drain)
    ctx = GatewayShutdownMixin._StopContext(deferred_count=lambda: 0)
    ctx.started_at = time.monotonic()

    await GatewayRunner._stop_drain_active_work(runner, 5.0, ctx)

    assert [kind for kind, _payload in order] == ["stop", "drain"]
    # The restart/shutdown reason rides the same Stop a user's Stop sends, so the turn settles
    # with the right cause and the card/session resumes instead of counting a failure.
    assert order[0][1] == runner._shutdown_interrupt_reason()


@pytest.mark.asyncio
async def test_a_yielding_managed_worker_lets_the_drain_finish_early(tmp_path, monkeypatch):
    """Real child, real control pipe: the child exits at its first stdin frame — the Stop sent at
    drain start reaches it, the count drops, and the wait returns clean in seconds. Before the
    fix the same wait held the FULL budget (the stop only flew after the timeout)."""
    from gateway.session_managed_worker import ManagedWorker

    seen = tmp_path / "controls"
    child = subprocess.Popen(  # noqa: ASYNC220 - Popen returns immediately; the drain drives the child
        [sys.executable, "-c",
         'import sys; open(sys.argv[1], "wb").write(sys.stdin.buffer.readline()); sys.exit(0)',
         str(seen)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    worker = ManagedWorker(child)
    worker.writer.start()
    runner, _adapter = make_restart_runner()
    runner.session_authority = SimpleNamespace(sessions={}, _managed_workers={"s": worker})
    # The owner loop normally closes a worker whose child exited; this double models that with the
    # child's own liveness — exactly the count the drain loop polls.
    monkeypatch.setattr("gateway.session_runtime_workers.uncounted_runtime_work",
                        lambda runner: 1 if child.poll() is None else 0)
    try:
        ctx = GatewayShutdownMixin._StopContext(deferred_count=lambda: 0)
        ctx.started_at = time.monotonic()
        started = time.monotonic()
        await GatewayRunner._stop_drain_active_work(runner, 30.0, ctx)
        waited = time.monotonic() - started
        assert ctx.timed_out is False
        assert waited < 10.0, f"held-managed-turn regression: drain pinned {waited:.1f}s of 30s"
        assert seen.read_bytes() == b'{"type":"stop"}\n'
    finally:
        await asyncio.to_thread(child.wait, 10)
        await asyncio.to_thread(worker.close)


# A managed turn that finishes by itself ~1.5s after its bootstrap, unless a Stop reaches it first.
_FINISHING_CHILD = """import json, os, queue, sys, threading, psutil
from hermes_cli.process_identity import worker_birth
me = psutil.Process()
out = os.fdopen(os.dup(sys.stdout.fileno()), 'wb', buffering=0)
def send(frame):
    out.write((json.dumps(frame) + '\\n').encode())
frames = queue.Queue()
threading.Thread(target=lambda: [frames.put(json.loads(l)) for l in sys.stdin.buffer], daemon=True).start()
send({'type': 'hello', 'pid': me.pid, 'birth': worker_birth(me), 'ancestors': [p.pid for p in me.parents()[:3]]})
frames.get()  # bootstrap
try:
    stopped = frames.get(timeout=1.5) == {'type': 'stop'}
except queue.Empty:
    stopped = False
send({'type': 'result', 'result': {'final_response': '' if stopped else 'done',
                                   'interrupted': stopped, 'completed': not stopped}})
while frames.get() != {'type': 'finish'}:
    pass
send({'type': 'finished'})
"""


@pytest.mark.platforms("linux")
@pytest.mark.usefixtures("authority_cwd_in_tmp")
def test_restart_when_idle_lets_a_running_managed_turn_finish(tmp_path, monkeypatch):
    """``updating.md``: live work is never interrupted on a timer, only a forced restart stops it.
    A stopped admission settles ``interrupted`` and is never replayed, so asking for a restart
    must not cost a healthy Bot Chat / card turn its answer."""
    from gateway import session_managed_worker as managed
    from gateway.restart_when_idle import await_idle
    from gateway.session_authority import LiveSession, SessionAuthority, admission_row
    from gateway.session_contract import SessionActor, SessionRef, Submission
    from gateway.session_policy import build_policy
    from persistence_assembly import open_persistence, profile_scope

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    runner, _adapter = make_restart_runner()
    runner._restart_requested = True
    db = storage_handle(tmp_path)
    seed_session(db, 's', 'test')
    authority = SessionAuthority(runner, profile_id='owned', instance_id='i',
                                 epoch=db.runtime.begin_epoch(instance_id='i'),
                                 persistence=open_persistence(profile_scope(home=tmp_path)))
    runner.session_authority = authority
    live = authority.sessions['s'] = LiveSession(
        SimpleNamespace(platform=None, user_id='human', chat_id='c', profile=None), 'route')
    actor = SessionActor('human', 'owned', frozenset({'session:submit', 'session:control'}), 'cli')
    ref = SessionRef('owned', 's')

    class Child(subprocess.Popen):
        def __init__(self, args, **kw):
            super().__init__([sys.executable, '-c', _FINISHING_CHILD], **kw)
    monkeypatch.setattr(managed.subprocess, 'Popen', Child)
    monkeypatch.setattr(runner, "_scale_to_zero_status", lambda *a, **k: None)
    monkeypatch.setattr(runner, "_describe_active_work", list)
    policy = build_policy({'cwd': str(tmp_path), 'model': 'm'}, {}, profile_terminal=False)

    async def scenario():
        await authority.submit(actor, Submission('turn', ref, {'text': 'hello'}, 'queue'))
        row = admission_row(db.admissions.claim(epoch=authority.epoch, session_id='s'))
        authority._stamp_claim(ref, live, row)
        task = asyncio.create_task(managed.execute_managed(authority, ref, row, policy))
        async with asyncio.timeout(60):
            while not getattr(authority, '_managed_workers', None):
                await asyncio.sleep(0.01)
            waiter = asyncio.create_task(await_idle(runner))
            response = await task
            assert await waiter is True
        return row, response

    with db:
        row, response = asyncio.run(scenario())
    result = authority.pending_results[row['admission_id']]['result']
    assert response == 'done' and not result['interrupted'], result
