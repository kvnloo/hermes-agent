"""The gateway's half of the launchd reload handoff (t_730c3f59).

While a claimed reload handoff waits for the label to go quiet, a launchd-supervised gateway of the
home parks: its service restart exits 0 instead of 75, so ``KeepAlive`` (``SuccessfulExit=false``)
does not revive the old definition, and a successor started anyway leaves before admitting any
work. Outside a waiting handoff, or under a dead helper, nothing changes.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from unittest.mock import AsyncMock, patch

import pytest

from gateway.restart import GATEWAY_SERVICE_RESTART_EXIT_CODE
from hermes_cli import gateway_launchd_handoff as handoff
from tests.gateway.restart_test_helpers import make_restart_runner


def _waiting_marker(home, *, helper_alive: bool):
    from gateway.status import get_process_start_time
    pid = os.getpid() if helper_alive else 999_999
    birth = float(get_process_start_time(os.getpid()) or 0.0) if helper_alive else 1.0
    handoff._atomic_write_json(handoff.marker_path(home), {
        "nonce": "n", "state": "waiting", "label": "ai.hermes.gateway", "domain": "gui/501",
        "plist": str(home / "x.plist"), "helper_pid": pid, "helper_birth": birth})


@pytest.fixture
def supervised(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_SUPERVISED_CHILD", "1")
    monkeypatch.setattr(sys, "platform", "darwin")
    return tmp_path


def test_parks_only_under_a_live_claimed_helper_and_only_when_supervised(supervised, monkeypatch):
    from gateway.run_shutdown import _parks_for_launchd_reload
    assert _parks_for_launchd_reload() is False  # no handoff
    _waiting_marker(supervised, helper_alive=False)
    assert _parks_for_launchd_reload() is False  # a dead helper never parks anything
    _waiting_marker(supervised, helper_alive=True)
    assert _parks_for_launchd_reload() is True
    monkeypatch.delenv("HERMES_SUPERVISED_CHILD")
    assert _parks_for_launchd_reload() is False  # a foreground `gateway run` is not launchd's


@pytest.mark.asyncio
async def test_service_restart_exits_0_while_a_handoff_waits(supervised, monkeypatch):
    _waiting_marker(supervised, helper_alive=True)
    runner, adapter = make_restart_runner()
    adapter.disconnect = AsyncMock()
    runner._restart_requested = True
    runner._restart_via_service = True
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("no helper spawn"))
    with patch("gateway.status.remove_pid_file"), patch("gateway.status.publish_runtime_status"):
        await runner.stop()
    assert runner._exit_code == 0


@pytest.mark.asyncio
async def test_service_restart_still_exits_75_without_a_handoff(supervised, monkeypatch):
    runner, adapter = make_restart_runner()
    adapter.disconnect = AsyncMock()
    runner._restart_requested = True
    runner._restart_via_service = True
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("no helper spawn"))
    with patch("gateway.status.remove_pid_file"), patch("gateway.status.publish_runtime_status"):
        await runner.stop()
    assert runner._exit_code == GATEWAY_SERVICE_RESTART_EXIT_CODE


def test_a_revived_successor_parks_before_it_admits_anything(monkeypatch):
    """The startup check runs before config load, platforms, the dispatcher or the owner socket."""
    import gateway.run_shutdown as rs
    from gateway import run_bootstrap

    monkeypatch.setattr(rs, "_parks_for_launchd_reload", lambda: True)
    monkeypatch.setattr("gateway.run.load_gateway_config_for_runner",
                        lambda *a, **k: pytest.fail("parked start must not load config"))
    with pytest.raises(SystemExit) as exc:
        asyncio.run(run_bootstrap._start_gateway_runtime())
    assert exc.value.code == 0
