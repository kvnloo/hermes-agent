"""A client-started ``--idle-exit`` gateway is an on-demand start, not a supervisor respawn: it never runs the
respawn-storm breaker, so a burst of scripted ``hermes chat -q`` calls is not held 10-320 s before serving."""
import pytest

import gateway.run as gateway_run
import hermes_cli.gateway as gateway_cli


class _ProcessExit(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


@pytest.fixture
def breaker_calls(monkeypatch):
    for name in ("_guard_official_docker_root_gateway", "_attach_to_host_gateway_or_guard",
                 "_guard_supervised_gateway_conflict", "_guard_existing_gateway_process_conflict",
                 "_apply_startup_watchdog_config"):
        monkeypatch.setattr(gateway_cli, name, lambda *a, **k: None)
    monkeypatch.setattr(gateway_cli, "supports_systemd_services", lambda *a, **k: False)
    monkeypatch.setattr(gateway_cli, "_stdin_is_tty", lambda: False)
    monkeypatch.setattr(gateway_cli, "_windows_console_window_attached", lambda: False)
    monkeypatch.setattr(gateway_cli, "_windows_gateway_breakaway_state", lambda: None)
    monkeypatch.setattr(gateway_cli, "_windows_gateway_should_absorb_console_controls", lambda: False)
    monkeypatch.setattr(gateway_cli, "_gateway_detached_env", lambda: False)
    monkeypatch.setattr(gateway_cli, "is_linux", lambda: False)
    monkeypatch.setattr(gateway_cli, "_make_exit_diag", lambda: (lambda *a, **k: None))
    monkeypatch.setattr(gateway_run, "_exit_after_graceful_shutdown",
                        lambda code: (_ for _ in ()).throw(_ProcessExit(code)))

    async def start_gateway(**_kwargs):
        return True

    monkeypatch.setattr(gateway_run, "start_gateway", start_gateway)
    calls = []
    monkeypatch.setattr(gateway_cli, "_respawn_storm_backoff", lambda: calls.append(True))
    return calls


def _run(**kwargs):
    try:
        gateway_cli.run_gateway(**kwargs)
    except (_ProcessExit, SystemExit):
        pass


def test_a_client_started_idle_exit_gateway_skips_the_respawn_storm_breaker(breaker_calls):
    _run(idle_exit=True)
    assert breaker_calls == []


def test_a_supervised_gateway_start_still_runs_the_breaker(breaker_calls):
    _run(idle_exit=False)
    assert breaker_calls == [True]
