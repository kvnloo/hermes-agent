"""A restart that is only waiting for idle must not turn a running gateway's platform start into an
instant stop.

The platform reconcile starts or restarts a primary-profile adapter through boot's connect path
(``_hot_start_primary_platforms`` -> ``_start_connect_pending``). That path aborts "startup" when
``startup_should_abort`` is true, and a pending restart (SIGUSR1, ``/restart``) set
``_restart_requested`` the moment it was asked for. So editing a platform's settings while a graceful
restart waited for live work called ``stop(restart=True)`` at once: the idle wait was skipped and every
live turn was interrupted. Boot itself must still abort on a pending restart, and a serving gateway must
still abort on a real stop (the wait's end sets ``_draining``; ``stop()`` sets ``_stop_task``).
"""
import asyncio
import types

import pytest

from gateway.config import Platform


def _runner(tmp_path, monkeypatch, *, running, restart_pending, draining=False):
    from gateway.config import load_gateway_config
    from gateway.run import GatewayRunner

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("platforms: {}\n", encoding="utf-8")
    runner = GatewayRunner(load_gateway_config())
    runner._running = running
    runner._restart_requested = restart_pending
    runner._restart_task_started = restart_pending
    runner._draining = draining
    runner.stops = []
    runner.torn_down = []

    async def stop(*, restart=False, detached_restart=False, service_restart=False):
        runner.stops.append(restart)

    async def connect(adapter, platform):
        await asyncio.sleep(0)
        return True

    async def teardown(adapter, platform):
        runner.torn_down.append(platform)

    runner.stop = stop
    runner._connect_initial_adapter_with_timeout = connect
    runner._startup_teardown_adapter = teardown
    runner._update_platform_runtime_status = lambda *a, **k: None
    return runner


def _connect_discord(runner):
    adapter = types.SimpleNamespace()
    raw = asyncio.run(runner._start_connect_pending([(Platform.DISCORD, object(), adapter)]))
    return raw, adapter


def test_a_pending_restart_does_not_stop_a_serving_gateway_when_a_platform_starts(tmp_path, monkeypatch):
    runner = _runner(tmp_path, monkeypatch, running=True, restart_pending=True)
    raw, adapter = _connect_discord(runner)
    assert runner.stops == [], "a merely pending restart stopped the gateway, skipping the idle wait"
    assert raw is not None and raw[0][3] == "ok" and raw[0][1] is adapter
    assert runner.torn_down == []


def _assert_aborted(runner, raw):
    assert runner.stops == [True], runner.stops
    assert runner.torn_down == [Platform.DISCORD]
    assert raw is None or [row[3] for row in raw] == ["aborted"], raw


def test_a_pending_restart_still_aborts_boot(tmp_path, monkeypatch):
    runner = _runner(tmp_path, monkeypatch, running=False, restart_pending=True)
    raw, _adapter = _connect_discord(runner)
    _assert_aborted(runner, raw)


def test_a_serving_gateway_still_aborts_once_the_restart_wait_has_ended(tmp_path, monkeypatch):
    runner = _runner(tmp_path, monkeypatch, running=True, restart_pending=True, draining=True)
    raw, _adapter = _connect_discord(runner)
    _assert_aborted(runner, raw)


@pytest.mark.parametrize("flag", ["_stop_requested_by_signal", "_planned_takeover_shutdown"])
def test_a_serving_gateway_still_aborts_on_a_real_stop(tmp_path, monkeypatch, flag):
    from gateway.run_common import startup_should_abort
    runner = _runner(tmp_path, monkeypatch, running=True, restart_pending=False)
    assert startup_should_abort(runner) is False
    setattr(runner, flag, True)
    assert startup_should_abort(runner) is True


def test_the_stop_survives_cancelling_the_platform_start_that_saw_the_wait_end(tmp_path, monkeypatch):
    """A hot start still connecting when the idle wait ends calls ``stop()`` from a background task,
    which ``stop()`` then cancels: the service restart must still finish with its exit code."""
    from gateway import restart_when_idle
    from gateway.run import GatewayRunner

    runner = _runner(tmp_path, monkeypatch, running=True, restart_pending=False)
    runner.stop = types.MethodType(GatewayRunner.stop, runner)
    work = [1]
    runner._awaitable_work_count = lambda: work[0]

    async def scenario():
        connecting = asyncio.Event()

        async def connect(adapter, platform):
            connecting.set()
            await asyncio.Event().wait()

        runner._connect_initial_adapter_with_timeout = connect
        restart_when_idle.request_restart(runner, detached=False, via_service=True)
        runner._retain_background_task(asyncio.create_task(
            runner._start_connect_pending([(Platform.DISCORD, object(), types.SimpleNamespace())])))
        await connecting.wait()
        work[0] = 0
        await asyncio.wait_for(asyncio.wait([runner._restart_task]), timeout=30)
        assert not runner._restart_task.cancelled(), "the stop was cancelled part-way"
        assert runner._exit_code == 75

    asyncio.run(scenario())
