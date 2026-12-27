"""Signal-driven stops under launchd must fit the live ``ExitTimeOut``.

launchd's per-user (gui) domain clamps ``ExitTimeOut`` (measured 60s on
macOS 26: plist 215 -> live 60). A gateway configured with a longer
``restart_drain_timeout`` drains past that budget and is SIGKILLed mid
SQLite teardown — the unclean-exit half of the state.db corruption class.
The gateway therefore reads the live value at boot and caps only the
signal-driven stop drain (in-band SIGUSR1 restarts and --replace
takeovers are not launchd-timed and keep the configured drain).
"""

from __future__ import annotations

import asyncio
import signal
from types import SimpleNamespace

import pytest

from gateway.restart import (
    LAUNCHD_LABEL_ENV,
    LAUNCHD_STOP_CLEANUP_RESERVE_S,
    effective_stop_drain_timeout,
    effective_stop_watchdog_delay,
    is_gateway_supervisor_process,
    launchd_service_label,
    read_launchd_exit_timeout_s,
    resolve_launchd_capped_drain,
)
from gateway.shutdown_watchdog import resolve_shutdown_watchdog_delay

_CAPPED = 60.0 - LAUNCHD_STOP_CLEANUP_RESERVE_S


def test_capped_drain_fits_inside_launchd_budget_minus_reserve():
    # The incident shape: configured 180s, launchd clamps to 60s.
    assert resolve_launchd_capped_drain(180.0, 60.0) == _CAPPED
    # Never extends a short drain; no launchd budget leaves the configured drain alone.
    assert resolve_launchd_capped_drain(20.0, 60.0) == 20.0
    assert resolve_launchd_capped_drain(180.0, None) == 180.0


def _direct(label):
    """launchd's own job process: the label sits in XPC_SERVICE_NAME."""
    return {"XPC_SERVICE_NAME": label}


def _grandchild(label):
    """Under the generated plist the gateway is a grandchild of the stderr-timestamp wrapper: launchd
    stamps XPC_SERVICE_NAME only on the wrapper, the grandchild reads "0" and finds the job label only
    in the wrapper's HERMES_LAUNCHD_LABEL re-export."""
    return {"XPC_SERVICE_NAME": "0", LAUNCHD_LABEL_ENV: label}


@pytest.mark.parametrize(
    "platform, environ, expected",
    [
        ("darwin", _direct("ai.hermes.gateway"), _CAPPED),
        ("darwin", _grandchild("ai.hermes.gateway"), _CAPPED),
        # App-coalition label (IDE integrated terminal) is not our job: no budget, drain unchanged —
        # whichever variable carries it.
        ("darwin", _direct("application.com.example.ide.123"), 180.0),
        ("darwin", _grandchild("application.com.example.ide.123"), 180.0),
        # No label at all (foreground start, or a wrapper older than the forward) is not launchd-owned.
        ("darwin", {"XPC_SERVICE_NAME": "0"}, 180.0),
        # launchd is darwin-only (same predicate as control_socket): a leaked label elsewhere is ignored.
        ("linux", _direct("ai.hermes.gateway"), 180.0),
        ("linux", _grandchild("ai.hermes.gateway"), 180.0),
    ],
    ids=["darwin-direct", "darwin-grandchild", "darwin-direct-app", "darwin-grandchild-app",
         "darwin-unlabelled", "linux-direct", "linux-grandchild"],
)
def test_launchd_reader_yields_a_budget_only_for_hermes_jobs(platform, environ, expected):
    """End to end from the process environment to the stop drain: the reader sizes the drain to the
    live ExitTimeOut only for an ``ai.hermes`` job on darwin, seen directly or through the wrapper's
    re-export. Platform is data, not the host (the launchctl call is faked)."""
    fake_run = lambda *a, **k: SimpleNamespace(returncode=0, stdout="exit timeout = 60\n")
    budget = read_launchd_exit_timeout_s(environ=environ, uid=501, run=fake_run, platform=platform)
    assert resolve_launchd_capped_drain(180.0, budget) == expected


def test_forwarded_label_marks_grandchild_supervised_for_every_reader():
    """One seam: the restart route and the control-socket declaration see the same launchd identity
    the drain cap does, so a grandchild is not 'manual' to one reader and 'launchd' to another."""
    grandchild_env = _grandchild("ai.hermes.gateway")
    assert launchd_service_label(grandchild_env, platform="darwin") == "ai.hermes.gateway"
    assert is_gateway_supervisor_process(grandchild_env) is True
    assert is_gateway_supervisor_process({"XPC_SERVICE_NAME": "0"}) is False
    assert is_gateway_supervisor_process(_grandchild("application.com.x.1")) is False


def _runner(*, drain: float, launchd: float | None, by_signal: bool):
    return SimpleNamespace(
        _restart_drain_timeout=drain, _launchd_exit_timeout_s=launchd, _stop_requested_by_signal=by_signal,
    )


def test_effective_drain_capped_only_for_signal_stops_under_launchd():
    signal_stop = _runner(drain=180.0, launchd=60.0, by_signal=True)
    assert effective_stop_drain_timeout(signal_stop) == _CAPPED
    # In-band restart (SIGUSR1 → after-turn → stop()) is not launchd-timed.
    assert effective_stop_drain_timeout(_runner(drain=180.0, launchd=60.0, by_signal=False)) == 180.0
    # Not launchd-owned (systemd, s6, foreground): configured drain stands.
    assert effective_stop_drain_timeout(_runner(drain=180.0, launchd=None, by_signal=True)) == 180.0
    # The thread watchdog (drain + grace) must also fire before launchd's SIGKILL.
    leash = resolve_shutdown_watchdog_delay(effective_stop_drain_timeout(signal_stop))
    assert effective_stop_watchdog_delay(signal_stop, leash) < 60.0 < leash


@pytest.mark.parametrize("takeover", [False, True])
def test_sigterm_handler_marks_stop_as_signal_driven_unless_planned_takeover(monkeypatch, takeover):
    import gateway.run as run_mod
    import gateway.shutdown_forensics as forensics
    from gateway import status

    monkeypatch.setattr(status, "consume_takeover_marker_for_self", lambda: takeover)
    monkeypatch.setattr(status, "consume_planned_stop_marker_for_self", lambda: False)
    monkeypatch.setattr(forensics, "snapshot_shutdown_context", lambda *a, **k: None)
    monkeypatch.setattr(run_mod.asyncio, "create_task", lambda coro: coro.close())
    runner = _runner(drain=180.0, launchd=60.0, by_signal=False)
    runner.stop = lambda: asyncio.sleep(0)
    run_mod._start_gateway_make_shutdown_signal_handler(runner, [False])(signal.SIGTERM)
    assert runner._stop_requested_by_signal is (not takeover)
    assert effective_stop_drain_timeout(runner) == (180.0 if takeover else _CAPPED)


def test_launchd_drain_settle_and_tail_budget_fit_inside_exit_timeout():
    """#177186: drain (chat or cron floor) + interrupt unwind + authority settle + post-settle tail
    + watchdog dump margin must all fit inside launchd's live 60s ExitTimeOut."""
    from gateway.restart import (
        CRON_DRAIN_CLEANUP_RESERVE_S,
        DEFAULT_GATEWAY_POST_INTERRUPT_GRACE_TIMEOUT,
        LAUNCHD_STOP_SETTLE_RESERVE_S,
        LAUNCHD_STOP_TAIL_RESERVE_S,
        LAUNCHD_WATCHDOG_DUMP_MARGIN_S,
        effective_stop_cron_cleanup_reserve,
        effective_stop_tail_reserve,
        resolve_cron_drain_budget,
    )
    from gateway.run_runtime import STOP_TAIL_RESERVE_SECONDS

    for configured_drain, configured_cron in [(600.0, 30.0), (180.0, 30.0), (0.0, 30.0)]:
        runner = _runner(drain=configured_drain, launchd=60.0, by_signal=True)
        drain = effective_stop_drain_timeout(runner)
        leash = effective_stop_watchdog_delay(runner, resolve_shutdown_watchdog_delay(drain))
        cron_reserve = effective_stop_cron_cleanup_reserve(runner)
        cron_drain = resolve_cron_drain_budget(
            drain, configured_cron, watchdog_delay=leash, elapsed=0.0, cleanup_reserve_s=cron_reserve,
        )
        worst_drain = max(drain, cron_drain)
        tail = effective_stop_tail_reserve(runner, STOP_TAIL_RESERVE_SECONDS)

        assert leash == pytest.approx(60.0 - LAUNCHD_WATCHDOG_DUMP_MARGIN_S)
        assert tail >= LAUNCHD_STOP_TAIL_RESERVE_S
        settle_available = leash - worst_drain - DEFAULT_GATEWAY_POST_INTERRUPT_GRACE_TIMEOUT - tail
        assert settle_available >= LAUNCHD_STOP_SETTLE_RESERVE_S
        total = worst_drain + DEFAULT_GATEWAY_POST_INTERRUPT_GRACE_TIMEOUT + LAUNCHD_STOP_SETTLE_RESERVE_S + tail
        assert total <= leash < 60.0
        assert total + LAUNCHD_WATCHDOG_DUMP_MARGIN_S <= 60.0

    # Small live ExitTimeOut clamps drain cleanly to 0 without going negative.
    assert resolve_launchd_capped_drain(180.0, 20.0) == 0.0

    # Non-launchd and in-band (SIGUSR1) stops keep the supervisor-agnostic reserves untouched.
    for non_timed in (
        _runner(drain=180.0, launchd=None, by_signal=True),
        _runner(drain=180.0, launchd=60.0, by_signal=False),
    ):
        assert effective_stop_cron_cleanup_reserve(non_timed) == CRON_DRAIN_CLEANUP_RESERVE_S
        assert effective_stop_tail_reserve(non_timed, STOP_TAIL_RESERVE_SECONDS) == STOP_TAIL_RESERVE_SECONDS


@pytest.mark.asyncio
async def test_launchd_settle_preserves_full_tail_reserve_for_hung_authority_turn():
    """Under a launchd signal-driven stop, settle_gateway_runtime must hold back
    LAUNCHD_STOP_TAIL_RESERVE_S (not only 10s) so a hung authority turn cannot starve teardown."""
    import time
    from gateway.run_runtime import STOP_TAIL_RESERVE_SECONDS, settle_gateway_runtime

    # 14s remaining leash is above the 10s default tail reserve (would wait 4s) but below the 15s launchd tail.
    assert 14.0 > STOP_TAIL_RESERVE_SECONDS
    runner = _runner(drain=0.0, launchd=60.0, by_signal=True)
    never = asyncio.Event()
    turn = asyncio.create_task(never.wait())
    live = SimpleNamespace(task=turn, route="r", event_stream=SimpleNamespace(execution={"execution_generation": 1}))
    runner.session_authority = SimpleNamespace(
        profile_id="default", sessions={"s": live}, _managed_workers={}, adopted={}, pending_stops={},
        runner=runner,
    )
    started = time.monotonic()
    try:
        await asyncio.wait_for(settle_gateway_runtime(runner, budget=14.0), timeout=3.0)
    finally:
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
    assert time.monotonic() - started < 1.0


@pytest.mark.asyncio
async def test_launchd_quiesce_and_status_flush_clamp_to_watchdog_leash(monkeypatch):
    """Executor quiesce, delegation ledger wait, and terminal status flush must clamp to the
    launchd watchdog leash (58s), not the unclamped drain+grace delay or raw ExitTimeOut (60s)."""
    import time
    import gateway.run as gw_mod
    import gateway.status as status_mod
    from gateway.run_shutdown import GatewayShutdownMixin

    runner = SimpleNamespace(
        _restart_drain_timeout=600.0,
        _launchd_exit_timeout_s=60.0,
        _stop_requested_by_signal=True,
        _restart_requested=False,
        _signal_initiated_shutdown=False,
        _exit_reason="sigterm",
        _active_cron_job_count=lambda: 0,
        _active_api_worker_count=lambda: 0,
        _update_runtime_status=lambda *a, **k: None,
        _session_db=None,
        session_store=None,
        _profile_stores={},
        _profile_session_dbs={},
    )
    ctx = GatewayShutdownMixin._StopContext(deferred_count=lambda: 0)
    # 57.5s elapsed: 0.5s left before the 58s watchdog leash, 2.5s before raw ExitTimeOut (60s).
    ctx.started_at = time.monotonic() - 57.5

    seen = {}

    def fake_shutdown_executor(self, *, drain_timeout):
        seen["exec_drain"] = drain_timeout
        return 0

    def fake_ledger_ops(wait_budget):
        seen["ledger_budget"] = wait_budget
        return 0

    async def fake_flush(*, timeout=2.0):
        seen["flush_timeout"] = timeout
        return True

    monkeypatch.setattr(gw_mod.GatewayRunner, "_shutdown_executor", fake_shutdown_executor)
    monkeypatch.setattr(gw_mod.GatewayRunner, "_delegation_ledger_ops_live", staticmethod(fake_ledger_ops))
    monkeypatch.setattr(status_mod, "flush_runtime_status_async", fake_flush)

    eff_drain = effective_stop_drain_timeout(runner)
    gw_mod.GatewayRunner._stop_quiesce_and_close_session_dbs(runner, eff_drain, ctx)
    await gw_mod.GatewayRunner._stop_persist_exit_state(runner, ctx)

    assert seen["exec_drain"] == 0.0
    assert seen["ledger_budget"] <= 0.0
    assert seen["flush_timeout"] <= 0.6


def test_boot_loader_warns_when_cron_or_restart_drain_exceeds_launchd_budget(monkeypatch, caplog):
    """Boot log reports the full derived launchd budget once and warns on shipped cron_drain_timeout=30s."""
    import logging
    import gateway.run_config_loaders as loaders_mod

    monkeypatch.setattr(loaders_mod, "launchd_service_label", lambda: "ai.hermes.gateway")
    monkeypatch.setattr(loaders_mod, "read_launchd_exit_timeout_s", lambda label: 60.0)

    with caplog.at_level(logging.INFO, logger="gateway.run"):
        res = loaders_mod.GatewayConfigLoadersMixin._load_launchd_exit_timeout(0.0, 30.0)
    assert res == 60.0
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "cron_drain_timeout=30s" in warnings[0]
    assert "23s" in warnings[0] and "58s" in warnings[0]

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="gateway.run"):
        res = loaders_mod.GatewayConfigLoadersMixin._load_launchd_exit_timeout(10.0, 15.0)
    assert res == 60.0
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.asyncio
async def test_stop_drain_active_work_caps_cron_drain_under_launchd(monkeypatch):
    """End-to-end wiring: _stop_drain_active_work passes the launchd post-drain reserve into
    resolve_cron_drain_budget so shipped cron_drain_timeout=30s caps to <=23s under launchd."""
    import time
    import gateway.run as gw_mod
    from gateway.run_shutdown import GatewayShutdownMixin

    seen = {}

    async def fake_drain(timeout, cron_timeout):
        seen["timeout"] = timeout
        seen["cron_timeout"] = cron_timeout
        return [], False

    async def fake_pre_mark(self, _label):
        return []

    runner = SimpleNamespace(
        _restart_drain_timeout=0.0,
        _cron_drain_timeout=30.0,
        _launchd_exit_timeout_s=60.0,
        _stop_requested_by_signal=True,
        _active_cron_job_count=lambda: 2,
        _active_api_run_count=lambda: 0,
        _running_agent_count=lambda: 0,
        _running_agents={},
        _drain_active_agents=fake_drain,
    )
    ctx = GatewayShutdownMixin._StopContext(deferred_count=lambda: 0)
    ctx.started_at = time.monotonic() - 1.8
    monkeypatch.setattr(gw_mod.GatewayRunner, "_mark_running_sessions_resume_pending", fake_pre_mark)

    await gw_mod.GatewayRunner._stop_drain_active_work(runner, 0.0, ctx)
    assert seen["timeout"] == 0.0
    # 58s leash - 1.8s elapsed - 35s launchd post-drain reserve ~= 21.2s (< 23s, well below 30s)
    assert 20.0 <= seen["cron_timeout"] <= 21.5
