import os
import threading
from types import SimpleNamespace

import pytest

from tests.waiting import wait_until


def test_default_restart_mode_is_off(tmp_path):
    from gateway.standby import RestartHandoff, restart_handoff_mode

    assert restart_handoff_mode(tmp_path) is RestartHandoff.OFF
    (tmp_path / "config.yaml").write_text("gateway:\n  restart_handoff: handoff\n", encoding="utf-8")
    assert restart_handoff_mode(tmp_path) is RestartHandoff.HANDOFF


def test_ready_successor_requests_restart_without_relaunch(tmp_path, monkeypatch):
    from gateway.standby import StandbyTicket, accept_standby
    from gateway.status import get_process_start_time

    ticket = StandbyTicket.create(tmp_path)
    ticket.publish_ready(os.getpid(), get_process_start_time(os.getpid()))
    requested = []
    runner = SimpleNamespace(
        _restart_task_started=False, _draining=False, _stop_task=None,
        request_restart=lambda **kwargs: requested.append(kwargs) or True,
    )
    monkeypatch.setattr("gateway.standby.manual_handoff_supported", lambda _runner: True)

    assert accept_standby(runner, tmp_path, ticket.token, os.getpid())
    assert requested == [dict(detached=False, via_service=False)]
    assert not ticket.ready.exists()
    assert ticket.committed.exists()
    assert not accept_standby(runner, tmp_path, ticket.token, os.getpid())


@pytest.mark.platforms("posix")
def test_waiting_standby_cannot_reserve_an_owned_home(tmp_path):
    from gateway.runtime_ownership import ProfileOwnership, reserve_waiting_out_transient_holders
    from gateway.status import get_process_start_time

    first = ProfileOwnership()
    first.reserve([tmp_path])
    cancel = threading.Event()
    granting = threading.Event()
    failure = []

    class WaitingOwner(ProfileOwnership):
        def reserve(self, homes, **kwargs):
            granting.set()
            return super().reserve(homes, **kwargs)

    successor = WaitingOwner()

    def reserve():
        try:
            reserve_waiting_out_transient_holders(
                successor, [tmp_path], wait_s=5, cancel=cancel,
                predecessor=(os.getpid(), get_process_start_time(os.getpid())),
            )
        except Exception as exc:
            failure.append(exc)

    thread = threading.Thread(target=reserve, daemon=True)
    thread.start()
    try:
        assert granting.wait(5)
        assert first.owns(tmp_path)
        assert not successor.owns(tmp_path)
        first.close()
        wait_until(lambda: successor.owns(tmp_path) or failure, timeout=5)
        assert not failure
        assert successor.owns(tmp_path)
    finally:
        cancel.set()
        thread.join(5)
        first.close()
        successor.close()
