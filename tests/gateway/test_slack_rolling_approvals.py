"""Slack rolling approval cards: one edited Block Kit message, exact-revision answers, fail closed."""
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

if "slack_bolt" not in sys.modules:  # same SDK stand-in as test_slack_approval_buttons
    _bolt = MagicMock()
    _bolt.async_app.AsyncApp = MagicMock
    sys.modules.update({
        "slack_bolt": _bolt, "slack_bolt.async_app": _bolt.async_app,
        "slack_bolt.adapter": MagicMock(), "slack_bolt.adapter.socket_mode": MagicMock(),
        "slack_bolt.adapter.socket_mode.async_handler": SimpleNamespace(AsyncSocketModeHandler=MagicMock)})
    _sdk = MagicMock()
    _sdk.web.async_client.AsyncWebClient = MagicMock
    sys.modules.update({"slack_sdk": _sdk, "slack_sdk.web": _sdk.web,
                        "slack_sdk.web.async_client": _sdk.web.async_client})

from gateway.config import PlatformConfig
from plugins.platforms.slack.adapter import SlackAdapter
from tools import approval
from tools.approval_gateway_wait import _ApprovalEntry

SESSION = "agent:main:slack:group:C1:1111"
THREAD = "1111.0001"


def _adapter():
    adapter = SlackAdapter(PlatformConfig(enabled=True, token="x"))
    adapter._app = MagicMock()
    adapter._team_clients = {"T1": AsyncMock()}
    adapter._channel_team = {"C1": "T1"}
    client = adapter._team_clients["T1"]
    client.chat_postMessage = AsyncMock(return_value={"ts": "42.0"})
    client.chat_update = AsyncMock(return_value={"ok": True})
    return adapter, client


def _entries(monkeypatch, *commands, requester="U1"):
    entries = [_ApprovalEntry({"command": c, "request_id": f"r{i}"}) for i, c in enumerate(commands)]
    for entry in entries:
        entry.authority = {"requester_id": requester, "approvers": []}
    monkeypatch.setitem(approval._gateway_queues, SESSION, entries.copy())
    return entries


async def _add(adapter, entry, *, thread=THREAD, **extra):
    data = {**entry.data, "description": "why", **extra}
    return await adapter.send_rolling_exec_approval(
        "C1", SESSION, {"thread_id": thread, "scope_id": "T1"}, data, ("session", SESSION), 300, 8)


def _tap(adapter, blocks, label_or_id, *, user="U1", thread=THREAD, ts="42.0", channel="C1", revision=None):
    buttons = [b for blk in blocks if blk["type"] == "actions" for b in blk["elements"]]
    button = next(b for b in buttons if b["action_id"] == label_or_id)
    body = {"user": {"id": user, "name": "alice"}, "channel": {"id": channel}, "team": {"id": "T1"},
            "message": {"ts": ts, "thread_ts": thread, "blocks": blocks}}
    action = {"action_id": button["action_id"], "value": revision or button["value"]}
    return adapter._handle_rolling_approval_action(AsyncMock(), body, action)


@pytest.mark.asyncio
async def test_one_message_is_edited_and_only_current_revision_answers(monkeypatch):
    adapter, client = _adapter()
    adapter._is_interactive_user_authorized = lambda *_a, **_kw: True
    first, second = _entries(monkeypatch, "printf one", "printf 'two' && echo <b>")
    assert await _add(adapter, first) is True
    old_blocks = client.chat_postMessage.await_args.kwargs["blocks"]
    assert await _add(adapter, second) is True

    assert client.chat_postMessage.await_count == 1 and client.chat_update.await_count == 1
    assert client.chat_postMessage.await_args.kwargs["thread_ts"] == THREAD
    update = client.chat_update.await_args.kwargs
    assert update["ts"] == "42.0"
    shown = "\n".join(b["text"]["text"] for b in update["blocks"] if b["type"] == "section")
    assert "printf one" in shown and "printf 'two' &amp;&amp; echo &lt;b&gt;" in shown
    ids = {e["action_id"] for b in update["blocks"] if b["type"] == "actions" for e in b["elements"]}
    assert ids == {f"hermes_rolling_{c}_{s}" for c in ("once", "deny") for s in ("all", "1", "2")}
    assert not any("always" in i or "session" in i for i in ids)

    await _tap(adapter, old_blocks, "hermes_rolling_once_all")  # stale revision
    assert not any(e.event.is_set() for e in (first, second))
    await _tap(adapter, update["blocks"], "hermes_rolling_once_all", user="U2")  # not the requester
    await _tap(adapter, update["blocks"], "hermes_rolling_once_all", thread="9999.0")  # other thread
    await _tap(adapter, update["blocks"], "hermes_rolling_once_all", channel="C2")  # other channel
    await _tap(adapter, update["blocks"], "hermes_rolling_once_all", ts="43.0")  # other message
    assert not any(e.event.is_set() for e in (first, second))
    await _tap(adapter, update["blocks"], "hermes_rolling_once_2")
    assert (first.event.is_set(), second.result) == (False, "once")
    await _tap(adapter, update["blocks"], "hermes_rolling_deny_all")  # item 2 settled: all-or-none refuses
    assert first.result is None
    await _tap(adapter, update["blocks"], "hermes_rolling_deny_1")
    assert first.result == "deny" and second.result == "once"


@pytest.mark.asyncio
async def test_unauthorized_clicker_changes_nothing(monkeypatch):
    adapter, client = _adapter()
    adapter._is_interactive_user_authorized = lambda *_a, **_kw: False
    (entry,) = _entries(monkeypatch, "printf one")
    await _add(adapter, entry)
    await _tap(adapter, client.chat_postMessage.await_args.kwargs["blocks"], "hermes_rolling_once_all")
    assert not entry.event.is_set()


@pytest.mark.asyncio
async def test_unrenderable_or_smart_denied_requests_use_the_legacy_prompt(monkeypatch):
    adapter, client = _adapter()
    huge, fenced, smart = _entries(monkeypatch, "x" * 3000, "echo ```", "printf ok")
    assert await _add(adapter, huge) is False
    assert await _add(adapter, fenced) is False
    assert await _add(adapter, smart, smart_denied=True) is False
    client.chat_postMessage.assert_not_awaited()
    adapter._app = None
    assert await _add(adapter, smart) is False


@pytest.mark.asyncio
async def test_ambiguous_edit_error_never_posts_a_duplicate(monkeypatch):
    adapter, client = _adapter()
    first, second = _entries(monkeypatch, "printf one", "printf two")
    assert await _add(adapter, first) is True
    client.chat_update.side_effect = RuntimeError("timeout")
    with pytest.raises(RuntimeError):
        await _add(adapter, second)
    assert client.chat_postMessage.await_count == 1
    client.chat_update.side_effect = RuntimeError("message_not_found")  # definitive: resend in place
    assert await _add(adapter, second) is True
    assert client.chat_postMessage.await_count == 2
