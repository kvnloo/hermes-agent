"""Retired profiles (removed/tombstoned after an update) must not keep the CLI warning forever."""

from __future__ import annotations

import pytest


@pytest.fixture
def fleet(monkeypatch):
    from hermes_cli import profiles, update_cmd, update_cmd_fleet as fleet, update_receipt

    monkeypatch.setattr(fleet, "_fleet_restart_obligation_armed", lambda: False)
    monkeypatch.setattr(fleet, "_current_checkout_sha", lambda: "head", raising=False)
    monkeypatch.setattr(update_cmd, "_current_checkout_sha", lambda: "head")
    monkeypatch.setattr(profiles, "profile_exists", lambda name: name in {"default", "work"})
    monkeypatch.setattr(update_receipt, "collect_fleet_versions",
                        lambda **kw: [{"profile": "default", "state": "current", "code_sha": "head"},
                                      {"profile": "work", "state": "current", "code_sha": "head"}])
    return fleet


def _receipt(*profiles_):
    return {"fleet": [{"profile": p, "state": "stale", "code_sha": "old"} for p in profiles_]}


@pytest.mark.parametrize("check", ["_update_owes_fleet_restart", "_pending_fleet_restart_needed"])
def test_only_retired_profiles_owed_settles(fleet, check):
    assert getattr(fleet, check)(receipt=_receipt("poteto", "tek"), pending_manual=[]) is False


@pytest.mark.parametrize("check", ["_update_owes_fleet_restart", "_pending_fleet_restart_needed"])
def test_retired_profile_does_not_block_live_coverage(fleet, check):
    assert getattr(fleet, check)(receipt=_receipt("default", "poteto"), pending_manual=[]) is False


def test_live_uncovered_profile_still_owed(fleet, monkeypatch):
    from hermes_cli import profiles

    monkeypatch.setattr(profiles, "profile_exists", lambda name: True)
    assert fleet._update_owes_fleet_restart(receipt=_receipt("default", "poteto"), pending_manual=[]) is True


def test_drop_retired_keeps_unmapped_identity(fleet):
    owed = {("gateway", "poteto"), ("gateway", "work"), ("gateway", "")}
    assert fleet._drop_retired_profiles(owed) == {("gateway", "work"), ("gateway", "")}
