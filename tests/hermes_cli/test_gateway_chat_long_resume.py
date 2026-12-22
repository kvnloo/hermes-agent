"""A quiet ``--resume`` on a long chat must submit its prompt.

``session.resume`` carried the whole transcript, so a chat past the client's frame cap closed the socket
with 1009 before ``prompt.submit``. Real: ``connect_gateway``'s socket and ``GatewayClient``. The owner is
a loopback server that answers as the real one does: the transcript unless ``omit_messages`` is set.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from websockets.asyncio.server import serve

from hermes_cli import gateway_chat, gateway_chat_view, gateway_client


async def _run(monkeypatch, *, quiet, transcript):
    seen, attached = [], []

    async def owner(ws):
        async for raw in ws:
            request = json.loads(raw)
            params = request.get("params") or {}
            seen.append((request["method"], params))
            result = {}
            if request["method"] == "session.resume":
                result = {"session_id": "long", "stored_session_id": "long",
                          "messages": [] if params.get("omit_messages") is True else transcript}
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}))

    class View:
        def __init__(self, client, snapshot, **_):
            attached.append(snapshot)

        async def run(self, query, *, oneshot):
            return 0

    monkeypatch.setattr(gateway_chat_view, "GatewayChatView", View)
    monkeypatch.setattr(gateway_client, "_session_ticket", lambda *_a, **_k: "ticket")
    async with serve(owner, "127.0.0.1", 0, subprotocols=[gateway_client.GATEWAY_WS_PROTOCOL]) as server:
        port = server.sockets[0].getsockname()[1]
        endpoint = SimpleNamespace(api_origin=f"http://127.0.0.1:{port}")
        connect = gateway_client.connect_gateway
        monkeypatch.setattr(gateway_chat, "connect_gateway", lambda **_: connect(endpoint))
        args = SimpleNamespace(query="hello", quiet=quiet, resume="long")
        code = await asyncio.wait_for(gateway_chat.run_gateway_chat(args), 60)
    return code, attached, [params for method, params in seen if method == "session.resume"]


@pytest.mark.asyncio
async def test_quiet_resume_leaves_the_transcript_on_the_owner(monkeypatch):
    transcript = [{"role": "tool", "content": "x" * 1024 * 1024} for _ in range(65)]
    code, attached, resumes = await _run(monkeypatch, quiet=True, transcript=transcript)
    assert code == 0 and attached[0]["messages"] == []
    assert resumes == [{"session_id": "long", "omit_messages": True}]


@pytest.mark.asyncio
async def test_a_printing_resume_still_gets_a_ten_mib_transcript(monkeypatch, capsys):
    transcript = [{"role": "tool", "content": "x" * 1024 * 1024} for _ in range(10)]
    transcript.append({"role": "user", "content": "earlier prompt"})
    code, attached, resumes = await _run(monkeypatch, quiet=False, transcript=transcript)
    assert code == 0 and len(attached[0]["messages"]) == 11
    assert resumes == [{"session_id": "long"}]
    assert "user: earlier prompt" in capsys.readouterr().out
