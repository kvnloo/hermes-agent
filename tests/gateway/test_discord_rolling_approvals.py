"""Discord rolling approval cards: one message, revision-bound once/deny answers, legacy gates kept."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.discord import adapter as discord_adapter
from tools import approval
from tools.approval_gateway_wait import _ApprovalEntry

SESSION = "agent:main:discord:100"


class _Message:
    gate = None

    def __init__(self, mid, log):
        self.id, self.log = mid, log

    async def edit(self, **kwargs):
        self.log.append(("edit", kwargs))
        if self.gate is not None:
            await self.gate.wait()


class _Channel:
    def __init__(self):
        self.log = []
        self.message = _Message(42, self.log)

    async def send(self, **kwargs):
        self.log.append(("send", kwargs))
        return self.message

    def get_partial_message(self, mid):
        assert mid == 42
        return self.message


def _adapter(monkeypatch, *, extra=None, mentions=False):
    for name in ("DISCORD_ALLOW_ALL_USERS", "GATEWAY_ALLOW_ALL_USERS", "GATEWAY_ALLOWED_USERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DISCORD_APPROVAL_MENTIONS", "true" if mentions else "false")
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: {"approvals": {"batch": {"enabled": True}}})
    adapter = discord_adapter.DiscordAdapter(PlatformConfig(enabled=True, token="***", extra=extra or {}))
    adapter._allowed_user_ids, adapter._allowed_role_ids = {"1", "2"}, set()
    adapter._component_live_auth = lambda interaction: True
    # The suite stubs discord.py; give AllowedMentions real attributes so the payload is inspectable.
    monkeypatch.setattr(discord_adapter.discord, "AllowedMentions", lambda **kw: SimpleNamespace(**kw), raising=False)
    channel = _Channel()
    adapter._client = SimpleNamespace(get_channel=lambda _id: channel)
    return adapter, channel


def _queue(monkeypatch, *commands):
    entries = []
    for index, command in enumerate(commands):
        entry = _ApprovalEntry({"command": command, "request_id": f"r{index}", "description": f"why {index}"})
        entry.authority = {"requester_id": "1", "approvers": []}
        entries.append(entry)
    monkeypatch.setitem(approval._gateway_queues, SESSION, entries.copy())
    return entries


async def _deliver(adapter, entry, **extra):
    return await adapter.send_rolling_exec_approval("100", SESSION, {}, {**entry.data, **extra}, ("session", SESSION), 300, 8)


def _buttons(view):
    return {child.label: child for child in view.children}


def _interaction(user_id=1, *, channel_id=100, message_id=42):
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id, roles=[]), channel_id=channel_id, message=SimpleNamespace(id=message_id),
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()))


@pytest.mark.asyncio
@pytest.mark.parametrize("tap_before_receipt", [False, True])
async def test_one_message_is_edited_and_only_current_revision_answers(monkeypatch, tap_before_receipt):
    adapter, channel = _adapter(monkeypatch)
    entries = _queue(monkeypatch, "printf one", "printf two")
    assert await _deliver(adapter, entries[0])
    first = channel.log[0][1]
    stale_view = first["view"]
    channel.message.gate = asyncio.Event() if tap_before_receipt else None
    delivery = asyncio.create_task(_deliver(adapter, entries[1]))
    for _ in range(50):
        if len(channel.log) == 2:
            break
        await asyncio.sleep(0)
    kind, edited = channel.log[1]
    assert kind == "edit" and [k for k, _ in channel.log] == ["send", "edit"]
    assert "printf one" in edited["content"] and "printf two" in edited["content"]
    assert "session" not in " ".join(_buttons(edited["view"])).lower() and "always" not in " ".join(_buttons(edited["view"])).lower()
    assert set(_buttons(edited["view"])) == {"Approve all once", "Deny all", "Approve 1 once", "Deny 1",
                                             "Approve 2 once", "Deny 2"}

    stale = _interaction()
    await _buttons(stale_view)["Approve all once"].callback(stale)
    assert not any(entry.event.is_set() for entry in entries)

    tap = _interaction()
    task = asyncio.create_task(_buttons(edited["view"])["Approve all once"].callback(tap))
    await asyncio.sleep(0)
    premature = any(entry.event.is_set() for entry in entries)
    if channel.message.gate is not None:
        channel.message.gate.set()
    await asyncio.wait_for(delivery, 2)
    await asyncio.wait_for(task, 2)
    assert not (tap_before_receipt and premature)
    assert [entry.result for entry in entries] == ["once", "once"]
    assert "Answered 2" in tap.followup.send.await_args.args[0]


@pytest.mark.asyncio
async def test_single_item_deny_and_wrong_destination_or_message_do_nothing(monkeypatch):
    adapter, channel = _adapter(monkeypatch)
    entries = _queue(monkeypatch, "rm -rf build", "make")
    for entry in entries:
        assert await _deliver(adapter, entry)
    view = channel.log[-1][1]["view"]
    wrong_channel, wrong_message = _interaction(channel_id=999), _interaction(message_id=7)
    await _buttons(view)["Deny 1"].callback(wrong_channel)
    wrong_channel.response.send_message.assert_awaited_once()
    await _buttons(view)["Deny 1"].callback(wrong_message)
    assert "Answered" not in wrong_message.followup.send.await_args.args[0]
    assert not any(entry.event.is_set() for entry in entries)
    await _buttons(view)["Deny 1"].callback(_interaction())
    assert [entry.result for entry in entries] == ["deny", None]


@pytest.mark.asyncio
async def test_unadmitted_and_non_requester_clicks_are_refused(monkeypatch):
    adapter, channel = _adapter(monkeypatch)
    entries = _queue(monkeypatch, "make")
    await _deliver(adapter, entries[0])
    view = channel.log[-1][1]["view"]
    stranger = _interaction(user_id=3)
    await _buttons(view)["Approve all once"].callback(stranger)
    stranger.response.send_message.assert_awaited_once()
    other = _interaction(user_id=2)  # admitted, but not the requester and not an approval admin
    await _buttons(view)["Approve all once"].callback(other)
    assert not entries[0].event.is_set()
    assert "Answered 0" not in other.followup.send.await_args.args[0]


@pytest.mark.asyncio
async def test_require_admin_gate_is_kept_and_fails_closed(monkeypatch):
    adapter, channel = _adapter(monkeypatch, extra={"require_admin_for_exec_approval": True})
    entries = _queue(monkeypatch, "make")
    await _deliver(adapter, entries[0])
    view = channel.log[-1][1]["view"]
    click = _interaction(user_id=1)  # requester, but no admins configured: nobody may click
    await _buttons(view)["Approve all once"].callback(click)
    click.response.send_message.assert_awaited_once()
    assert not entries[0].event.is_set()
    adapter.config.extra["allow_admin_from"] = ["1"]
    click = _interaction(user_id=1)
    await _buttons(view)["Approve all once"].callback(click)
    assert entries[0].result == "once"


@pytest.mark.asyncio
async def test_mentions_are_kept_and_summary_cannot_ping(monkeypatch):
    adapter, channel = _adapter(monkeypatch, mentions=True)
    entries = _queue(monkeypatch, "make")
    await _deliver(adapter, entries[0], description="@everyone <@9> **x**")
    sent = channel.log[0][1]
    assert sent["content"].startswith("<@1> <@2>\n")
    assert sent["allowed_mentions"].users is True and sent["allowed_mentions"].everyone is False
    assert "<@9>" not in sent["content"] and "@everyone" not in sent["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["smart_denied", "oversize", "no_client", "no_session", "fence"])
async def test_legacy_prompt_is_used_when_the_card_cannot_be_safe(monkeypatch, case):
    adapter, channel = _adapter(monkeypatch)
    entries = _queue(monkeypatch, {"oversize": "x" * 3000, "fence": "printf '```'"}.get(case, "make"))
    extra = {"smart_denied": True} if case == "smart_denied" else {}
    if case == "no_client":
        adapter._client = None
    session = "" if case == "no_session" else SESSION
    sent = await adapter.send_rolling_exec_approval("100", session, {}, {**entries[0].data, **extra}, ("session", session), 300, 8)
    assert not sent
    assert channel.log == []


@pytest.mark.asyncio
async def test_ambiguous_send_failure_raises_instead_of_falling_back(monkeypatch):
    adapter, channel = _adapter(monkeypatch)
    entries = _queue(monkeypatch, "make")

    async def boom(**_kwargs):
        raise RuntimeError("timeout after request left")

    channel.send = boom
    with pytest.raises(RuntimeError):
        await _deliver(adapter, entries[0])


@pytest.mark.asyncio
async def test_threads_and_lane_ids_do_not_widen_the_route(monkeypatch):
    adapter, channel = _adapter(monkeypatch)
    entries = _queue(monkeypatch, "make", "make two")
    assert await adapter.send_rolling_exec_approval(
        "100", SESSION, {"thread_id": "100"}, {**entries[0].data, "lane": "shared"}, ("session", SESSION), 300, 8)
    assert await adapter.send_rolling_exec_approval(
        "100", "other-session", {"thread_id": "100"}, {**entries[1].data, "lane": "shared"}, ("session", "other-session"), 300, 8)
    assert [kind for kind, _ in channel.log] == ["send", "send"]  # a request-supplied lane never merges sessions
