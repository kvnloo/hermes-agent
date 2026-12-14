"""Conformance tests for fail-closed MCP session recovery on MCPError(CONNECTION_CLOSED).

Covers NousResearch/hermes-agent#108215 (building on #108222) and trycua/cua#3507
Section 5 transport-loss invariants:
1. Lazy classification works even when ``cua_backend_session`` was imported before
   ``mcp`` was installed (no stale module-level ``_McpError = None`` cache).
2. Read-only replay-safe tools (``list_windows``) reconnect once and replay cleanly
   after both idle EOF and mid-call lost-response termination.
3. Mutating tools (``click``, ``type_text``) reconnect, fire transport-reset cache
   invalidation, return fail-closed ``transport_outcome_unknown`` with
   ``next_step="fresh_state"``, and NEVER replay the uncertain mutation.
4. Subsequent reads immediately succeed on the recovered session without manual
   caller stop/start.
5. Application/protocol ``MCPError`` codes (``INVALID_PARAMS``, ``INTERNAL_ERROR``)
   and non-MCP ``RuntimeError("Connection closed")`` are NOT misclassified.
6. Dead embedded daemons are revived via ``ensure_alive()`` before proxy reconnect.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import subprocess
import threading
from typing import Any, cast
from unittest.mock import Mock, patch

import anyio
import anyio.lowlevel
import pytest

from tools.computer_use import cua_backend, cua_backend_driver
from tools.computer_use.cua_backend_session import (
    _AsyncBridge,
    _CuaDriverSession,
    _is_mcp_connection_closed,
)


class _MemoryMcpPeer:
    def __init__(self) -> None:
        self.starts = 0
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.drop_next_call = False
        self.send: Any = None

    @asynccontextmanager
    async def stdio_client(self, params: Any):
        from mcp.shared.message import SessionMessage
        from mcp.types import JSONRPCResponse

        self.starts += 1
        send, read = anyio.create_memory_object_stream(16)
        write, receive = anyio.create_memory_object_stream(16)
        self.send = send

        async def serve() -> None:
            async with receive:
                async for envelope in receive:
                    request = envelope.message
                    if not hasattr(request, "id"):
                        continue
                    if request.method == "initialize":
                        result: dict[str, Any] = {
                            "protocolVersion": request.params["protocolVersion"],
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "transfer-a-peer", "version": "1"},
                        }
                    elif request.method == "tools/list":
                        result = {
                            "tools": [
                                {"name": name, "inputSchema": {"type": "object"}}
                                for name in ("list_windows", "click", "type_text", "start_session")
                            ]
                        }
                    elif request.method == "tools/call":
                        self.calls.append((request.params["name"], dict(request.params["arguments"])))
                        if self.drop_next_call:
                            # Action reached receiver/driver, then transport died before reply.
                            self.drop_next_call = False
                            await send.aclose()
                            continue
                        result = {"content": [], "isError": False}
                    else:
                        raise AssertionError(f"Unexpected MCP method: {request.method}")
                    await send.send(
                        SessionMessage(
                            JSONRPCResponse(jsonrpc="2.0", id=request.id, result=result)
                        )
                    )

        async with anyio.create_task_group() as group:
            group.start_soon(serve)
            try:
                yield read, write
            finally:
                group.cancel_scope.cancel()
                await send.aclose()
                await write.aclose()

    async def inject_idle_eof(self, session: _CuaDriverSession) -> None:
        assert self.send is not None
        await self.send.aclose()
        with anyio.fail_after(2):
            while not getattr(session._session, "_dispatcher", None) or not session._session._dispatcher._closed:
                await anyio.lowlevel.checkpoint()
        assert session._started
        assert session._lifecycle_future is not None and not session._lifecycle_future.done()


@pytest.fixture
def memory_session(monkeypatch: pytest.MonkeyPatch):
    pytest.importorskip("mcp")
    from terminal_backends import local

    def forbidden_spawn(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Native subprocesses are forbidden in memory-only conformance tests")

    peer = _MemoryMcpPeer()
    monkeypatch.setattr(subprocess, "Popen", forbidden_spawn)
    monkeypatch.setattr(cua_backend_driver, "resolve_cua_driver_cmd", lambda: "memory-only")
    monkeypatch.setattr(cua_backend_driver, "_resolve_mcp_invocation", lambda cmd: (cmd, []))
    monkeypatch.setattr(cua_backend, "cua_driver_child_env", dict)
    monkeypatch.setattr(local, "_sanitize_subprocess_env", lambda env: {})
    monkeypatch.setattr("mcp.client.stdio.stdio_client", peer.stdio_client)

    bridge = _AsyncBridge()
    session = _CuaDriverSession(bridge)
    resets: list[str] = []
    session.set_transport_reset_callback(lambda: resets.append("reset"))
    try:
        session.start()
        yield session, peer, resets
    finally:
        session.stop()
        bridge.stop()


@pytest.mark.parametrize("tool_name,args", [
    ("list_windows", {}),
    ("click", {"x": 10, "y": 20}),
    ("type_text", {"text": "wxy"}),
])
@pytest.mark.parametrize("eof_during_call", [False, True], ids=["idle-eof", "lost-response"])
def test_connection_closed_recovers_reads_and_never_replays_mutations(
    memory_session, tool_name: str, args: dict[str, Any], eof_during_call: bool
) -> None:
    session, peer, resets = memory_session
    label = {"session": "transfer-a-session"}
    session.call_tool("start_session", label)

    if eof_during_call:
        peer.drop_next_call = True
    else:
        session._bridge.run(peer.inject_idle_eof(session))

    result = session.call_tool(tool_name, args)

    expected_calls: list[tuple[str, dict[str, Any]]] = [("start_session", label)]
    if eof_during_call:
        expected_calls.append((tool_name, args))
    expected_calls.append(("start_session", label))

    if tool_name == "list_windows":
        assert result["isError"] is False
        expected_calls.append((tool_name, args))
    else:
        assert result["isError"] is True
        assert result["structuredContent"]["code"] == "transport_outcome_unknown"
        assert result["structuredContent"]["next_step"] == "fresh_state"

    assert peer.calls == expected_calls
    assert peer.starts == 2
    assert resets == ["reset"]

    # Subsequent read immediately succeeds on the recovered session without manual restart.
    follow_up = session.call_tool("list_windows", {})
    assert follow_up["isError"] is False
    assert peer.calls == expected_calls + [("list_windows", {})]
    assert peer.starts == 2


def test_only_mcp_connection_closed_is_classified_as_closed_session() -> None:
    mcp_exc = pytest.importorskip("mcp.shared.exceptions")
    mcp_types = pytest.importorskip("mcp.types")

    closed = mcp_exc.MCPError(code=mcp_types.CONNECTION_CLOSED, message="Connection closed")
    invalid = mcp_exc.MCPError(code=mcp_types.INVALID_PARAMS, message="Connection closed")
    internal = mcp_exc.MCPError(code=-32603, message="Connection closed")

    assert _is_mcp_connection_closed(closed) is True
    assert _CuaDriverSession._is_closed_session_error(closed) is True
    assert _CuaDriverSession._is_closed_session_error(invalid) is False
    assert _CuaDriverSession._is_closed_session_error(internal) is False
    assert _CuaDriverSession._is_closed_session_error(RuntimeError("Connection closed")) is False


def test_lazy_mcp_import_classifies_after_initial_absence(monkeypatch: pytest.MonkeyPatch) -> None:
    """If ``cua_backend_session`` was imported before ``ensure_import('computer-use')``
    installed ``mcp``, lazy resolution must still classify ``MCPError(CONNECTION_CLOSED)``
    once ``mcp`` becomes importable (no stale module-level ``_McpError = None`` cache)."""
    import builtins
    import importlib
    import sys

    pytest.importorskip("mcp.shared.exceptions")

    real_import = builtins.__import__
    block_mcp = True

    def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        if block_mcp and (name == "mcp" or name.startswith("mcp.") or name.startswith("mcp_types")):
            raise ImportError(f"blocked {name}")
        return real_import(name, globals, locals, fromlist, level)

    with monkeypatch.context() as ctx:
        ctx.setattr(builtins, "__import__", guarded_import)
        for mod_name in list(sys.modules):
            if mod_name == "mcp" or mod_name.startswith("mcp.") or mod_name.startswith("mcp_types"):
                ctx.delitem(sys.modules, mod_name, raising=False)
        mod = importlib.reload(sys.modules["tools.computer_use.cua_backend_session"])
        # While mcp is absent, non-MCP errors safely return False without crashing.
        assert mod._CuaDriverSession._is_closed_session_error(RuntimeError("Connection closed")) is False
        # Simulate lazy install completing: mcp becomes importable and raises MCPError.
        block_mcp = False
        import mcp.shared.exceptions as fresh_mcp_exc
        import mcp.types as fresh_mcp_types

        closed = fresh_mcp_exc.MCPError(
            code=fresh_mcp_types.CONNECTION_CLOSED, message="Connection closed"
        )
        assert mod._CuaDriverSession._is_closed_session_error(closed) is True


def test_embedded_daemon_revived_before_proxy_reconnect() -> None:
    daemon = cua_backend._EmbeddedCuaDaemon("cua-driver", "unrestricted")
    daemon._process, daemon._running = Mock(), True
    calls: list[str] = []
    with (
        patch.object(daemon, "stop", side_effect=lambda: calls.append("stop")),
        patch.object(daemon, "start", side_effect=lambda: calls.append("start")),
    ):
        daemon._process.poll.return_value = None
        assert daemon.ensure_alive() is False
        assert calls == []
        daemon._process.poll.return_value = daemon._process.returncode = -9
        assert daemon.ensure_alive() is True
    assert calls == ["stop", "start"]

    order: list[str] = []
    mock_daemon = Mock()
    mock_daemon.ensure_alive.side_effect = lambda: order.append("daemon")
    session = cast(Any, _CuaDriverSession.__new__(_CuaDriverSession))
    session._embedded_daemon = mock_daemon
    session._lock = threading.Lock()
    session._started = True
    session._declared_session_id = None
    session._stop_lifecycle_locked = lambda: order.append("stop")
    session._start_lifecycle_locked = lambda: order.append("start")
    session._recreate_session("list_windows", 5.0, "reconnect during %s")
    assert order == ["stop", "daemon", "start"]
