from contextlib import contextmanager
from types import SimpleNamespace

import pytest


def test_failed_standby_never_contacts_old_gateway(tmp_path, monkeypatch):
    from hermes_cli import gateway_handoff

    @contextmanager
    def bad_boot(_home, _pid):
        raise gateway_handoff.StandbyError("successor exited before it was ready")
        yield

    def unexpected_request(*args, **kwargs):
        pytest.fail("restart request sent after failed standby")

    monkeypatch.setattr(gateway_handoff, "start_standby", bad_boot)
    monkeypatch.setattr(gateway_handoff, "query_gateway_control", unexpected_request)

    with pytest.raises(gateway_handoff.StandbyError, match="exited"):
        gateway_handoff.restart_with_standby(
            tmp_path, gateway_handoff.RestartHandoff.HANDOFF,
            {"pid": 123, "warm_handoff": True},
        )


def test_supervised_restart_discards_standby_before_returning(tmp_path, monkeypatch):
    from hermes_cli import gateway_handoff

    stages = []

    @contextmanager
    def standby(home, old_pid):
        assert home == tmp_path
        assert old_pid == 123
        stages.append("ready")
        yield SimpleNamespace(), 456
        stages.append("discarded")

    monkeypatch.setattr(gateway_handoff, "start_standby", standby)

    assert not gateway_handoff.restart_with_standby(
        tmp_path, gateway_handoff.RestartHandoff.HANDOFF, {"pid": 123, "launch_supervisor": "systemd"},
    )
    assert stages == ["ready", "discarded"]


def test_update_defers_only_opted_in_mapped_gateways(tmp_path, monkeypatch):
    from hermes_cli import gateway, update_fleet_scope
    from hermes_cli.gateway_handoff import defer_update_pauses

    opted, default = (tmp_path / name for name in ("opted", "default"))
    for home in (opted, default):
        home.mkdir()
    (opted / "config.yaml").write_text("gateway:\n  restart_handoff: handoff\n", encoding="utf-8")
    monkeypatch.setattr(update_fleet_scope, "update_scope_homes", lambda: {opted, default})
    monkeypatch.setattr(gateway, "find_profile_gateway_processes", lambda: [SimpleNamespace(pid=123)])
    manual = {"home": str(opted), "pid": 123}
    unmapped = {"home": str(opted), "pid": 124}
    off = {"home": str(default), "pid": 125}
    unit = {"home": str(opted), "pid": 126, "unit": "hermes-gateway-test.service"}

    assert defer_update_pauses([unit], [], [manual, unmapped, off]) == ([], [], [unmapped, off])


def test_update_replays_promoted_named_gateway_as_normal_run(monkeypatch):
    import psutil

    from hermes_cli.gateway import _capture_gateway_argv

    replay = ["python", "-m", "gateway.run", "--profile", "work"]
    one_time_args = ["--standby", "f" * 32, "123"]
    argv = [*replay[:3], *one_time_args, *replay[3:]]
    monkeypatch.setattr(psutil, "Process", lambda _pid: SimpleNamespace(cmdline=lambda: argv))

    assert _capture_gateway_argv(456) == replay
