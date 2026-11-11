"""launchd plist refresh must not report success unless a reload helper took the reload (#12866).

Since t_730c3f59 the reload is asynchronous (the serialized handoff helper does it), so "success" is
"a helper owns it". A helper that could not start is reported as deferred, the old plist is put
back, and nothing is stopped."""
import subprocess
from unittest.mock import MagicMock

from hermes_cli import gateway as gw
from hermes_cli import gateway_launchd_handoff as handoff
from hermes_cli import gateway_service_owner


def _stale_plist(tmp_path, monkeypatch, *, helper_starts: bool):
    plist_path = tmp_path / "com.hermes.plist"
    plist_path.write_text("<old/>", encoding="utf-8")
    monkeypatch.setattr(gw, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(gw, "get_launchd_plist_path", lambda: plist_path)
    monkeypatch.setattr(gw, "launchd_plist_is_current", lambda: False)
    monkeypatch.setattr(gw, "generate_launchd_plist", lambda: "<new/>")
    monkeypatch.setattr(gw, "_prepare_service_launcher", lambda: None)
    monkeypatch.setattr(gateway_service_owner, "refuse_temp_home_service_write", lambda *a: False)
    monkeypatch.setattr("hermes_cli.gateway_service_owner.definition_belongs_to_home", lambda *a: True)
    monkeypatch.setattr(gw, "get_launchd_label", lambda: "com.hermes.agent")
    monkeypatch.setattr(gw, "_launchd_domain", lambda: "gui/501")
    monkeypatch.setattr(gw, "_append_launchd_reload_log", lambda msg: None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: MagicMock(returncode=0))

    def _launch(*, label, nonce):
        if not helper_starts:
            return False
        marker = handoff.read_marker(tmp_path)
        marker.update(state="waiting", helper_pid=1, helper_birth=1.0)
        handoff._atomic_write_json(handoff.marker_path(tmp_path), marker)
        return True

    monkeypatch.setattr(gw, "_launch_reload_helper", _launch)
    return plist_path


def test_refresh_reports_registration_outcome(tmp_path, monkeypatch, capsys):
    plist = _stale_plist(tmp_path, monkeypatch, helper_starts=False)
    assert gw.refresh_launchd_plist_if_needed() is False
    assert "Updated" not in capsys.readouterr().out
    assert plist.read_text() == "<old/>"

    plist = _stale_plist(tmp_path, monkeypatch, helper_starts=True)
    assert gw.refresh_launchd_plist_if_needed() is True
    assert "Updated" in capsys.readouterr().out
    assert plist.read_text() == "<new/>"
