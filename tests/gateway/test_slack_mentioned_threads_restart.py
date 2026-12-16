"""Mentioned-thread wake state survives an adapter restart, per profile."""

from unittest.mock import MagicMock

import pytest

from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from tests.gateway.test_slack_approval_buttons import _make_adapter


def _boot(home, store):
    """Build a Slack adapter in the runner's order: constructed in scope, store injected afterwards."""
    token = set_hermes_home_override(str(home))
    try:
        adapter = _make_adapter()
    finally:
        reset_hermes_home_override(token)
    adapter.set_session_store(store)
    return adapter


@pytest.mark.asyncio
async def test_restart_keeps_each_profiles_own_mentioned_threads(tmp_path):
    # One runner-wide store, shared by every profile's adapter (gateway.sessions_dir here).
    store = MagicMock(sessions_dir=tmp_path / "gateway-sessions")
    home_a, home_b = tmp_path / "a", tmp_path / "b"

    _boot(home_a, store)._register_mentioned_thread("100.000", team_id="T1")
    _boot(home_b, store)._register_mentioned_thread("200.000", team_id="T1")

    async def woken(home):
        adapter = _boot(home, store)
        return [
            ts
            for ts in ("100.000", "200.000")
            if await adapter._should_wake_on_unmentioned_message(
                ts, "C1", "U1", False, team_id="T1"
            )
        ]

    assert await woken(home_a) == ["100.000"]
    assert await woken(home_b) == ["200.000"]
