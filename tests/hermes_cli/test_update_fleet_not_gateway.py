"""A non-gateway status writer (z0live ``hermes_host.py``) never holds the fleet-restart warning open.

An API-only host that embeds ``APIServerAdapter`` stamps its profile's ``gateway_state.json``; the
fleet probe classifies it as an ``external``/``not_gateway`` row. Such a row is not owed a restart
and never vouches for its profile's gateway either, so a genuinely down gateway still warns.
"""

from hermes_cli import update_cmd_fleet as fleet
from hermes_cli import update_receipt

HEAD = "a" * 40
LIVE = [
    {"profile": "default", "pid": 1, "state": "current", "code_sha": HEAD},
    {"profile": "pc", "pid": 2, "state": "current", "code_sha": HEAD},
    {"profile": "tek", "pid": 3, "state": "external", "code_sha": None, "not_gateway": True},
]


def test_receipt_does_not_owe_a_not_gateway_row():
    receipt = {"plan": {"runtimes": [{"kind": "gateway", "profile": "default"}]}, "fleet": LIVE}
    assert fleet._receipt_owed_gateways(receipt, []) == {("gateway", "default"), ("gateway", "pc")}


def test_not_gateway_row_never_covers_its_profile():
    assert fleet._fleet_covered_gateways(LIVE) == {("gateway", "default"), ("gateway", "pc")}


def test_live_fleet_with_api_only_host_discharges_receipt(monkeypatch):
    monkeypatch.setattr(update_receipt, "collect_fleet_versions", lambda **k: LIVE)
    receipt = {"plan": {"runtimes": [{"kind": "gateway", "profile": "default"}]}, "fleet": LIVE}
    owed = fleet._receipt_owed_gateways(receipt, [])
    assert fleet._live_fleet_covers_receipt(HEAD, receipt, owed) is True


def test_down_gateway_behind_a_non_gateway_writer_still_owed(monkeypatch):
    monkeypatch.setattr(update_receipt, "collect_fleet_versions", lambda **k: LIVE)
    receipt = {"plan": {"runtimes": [{"kind": "gateway", "profile": "tek"}]}, "fleet": []}
    owed = fleet._receipt_owed_gateways(receipt, [])
    assert owed == {("gateway", "tek")}
    assert fleet._live_fleet_covers_receipt(HEAD, receipt, owed) is False
