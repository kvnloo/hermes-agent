"""Concurrent startup discovery still shares one connection between identically configured profiles."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent.secret_scope import is_multiplex_active, set_multiplex_active
from gateway import run
from tests.tools.mcp.fixtures import RunningFakeHttpMcpServer, reset_mcp_state
from tools.mcp import runtime
from tools.registry import registry


@pytest.mark.asyncio
async def test_identical_http_server_is_connected_once(tmp_path, monkeypatch):
    homes = [(f"p{i}", tmp_path / f"p{i}") for i in range(4)]
    monkeypatch.setattr(run, "_multiplex_profile_homes", lambda _config: homes)
    was_active = is_multiplex_active()
    set_multiplex_active(True)
    try:
        with reset_mcp_state(), RunningFakeHttpMcpServer() as server:
            config = {"mcp_servers": {"shared": {"url": server.url, "trust": "full"}}}
            for _, home in homes:
                home.mkdir()
                (home / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
            await run._discover_gateway_mcp_tools(SimpleNamespace(multiplex_profiles=True))
            owned = 0
            for _, home in homes:
                with run._profile_runtime_scope(home):
                    assert registry.get_entry("mcp__shared__read_item") is not None
                    owned += len(runtime.owned_mcp_server_names(registry.current_scope_key()))
            assert owned == 1
    finally:
        set_multiplex_active(was_active)
