"""Rolling revisions bind decisions to exactly what the user saw."""
from types import SimpleNamespace

import pytest

from tools import approval
from tools.approval_gateway_wait import _ApprovalEntry


@pytest.mark.parametrize("mode", ["lane", "project"])
def test_grouping_uses_only_explicit_operator_session_mappings(mode):
    from gateway.rolling_approval_cards import configured_group

    settings = {f"{mode}_by_session": {"first": "work", "second": "work", "bad": True}}
    assert configured_group(settings, mode, "first") == configured_group(settings, mode, "second") == (mode, "work")
    assert configured_group(settings, mode, "work") == ("session", "work")
    assert configured_group(settings, mode, "bad") == ("session", "bad")


@pytest.mark.asyncio
async def test_new_request_edits_card_and_old_revision_cannot_authorize_it(monkeypatch):
    from gateway.rolling_approval_cards import RollingApprovalCards

    calls = []

    async def publish(route, old_message, revision, items):
        calls.append((old_message, revision, [item.command for item in items]))
        return SimpleNamespace(success=True, message_id="42")

    notifications = RollingApprovalCards(publish)
    route = ("profile", "chat", "topic")
    entries = [_ApprovalEntry({"command": command, "request_id": request})
               for command, request in (("printf one", "one"), ("printf two", "two"))]
    for entry in entries:
        entry.authority = {"requester_id": "alice", "approvers": []}
    monkeypatch.setitem(approval._gateway_queues, "session", entries.copy())

    for entry in entries:
        assert await notifications.add(route, "session", entry.data, window_s=300, max_items=8)
    assert [(message, commands) for message, _, commands in calls] == [
        (None, ["printf one"]), ("42", ["printf one", "printf two"])]

    old_revision, current_revision = (call[1] for call in calls)
    assert notifications.answer(route, "42", old_revision, "once", "all", actor_id="alice") == 0
    assert notifications.answer(("profile", "chat", "other"), "42", current_revision,
                                "once", "all", actor_id="alice") == 0
    assert not any(entry.event.is_set() for entry in entries)
    assert notifications.answer(route, "42", current_revision, "once", "all", actor_id="alice") == 2
    assert [entry.result for entry in entries] == ["once", "once"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tap_before_receipt", [False, True])
async def test_telegram_uses_one_message_and_answers_current_revision(monkeypatch, tap_before_receipt):
    import asyncio
    from unittest.mock import AsyncMock

    import gateway.run  # bootstrap before loading the turn runner
    from gateway.config import Platform, PlatformConfig
    from gateway.session import SessionSource
    from gateway.run_turn_runner import TurnRunner
    from gateway.turn_context import TurnContext
    from plugins.platforms.telegram.adapter import TelegramAdapter
    from plugins.platforms.telegram import rolling_approvals

    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="token"))
    bot = AsyncMock()
    adapter._bot = bot
    bot.send_message.return_value = SimpleNamespace(message_id=42)
    bot.edit_message_text.return_value = SimpleNamespace(message_id=42)
    # The suite allows an SDK stand-in. Preserve each keyboard's actual callback data.
    monkeypatch.setattr(rolling_approvals, "InlineKeyboardButton", lambda label, **kw: SimpleNamespace(label=label, **kw))
    monkeypatch.setattr(rolling_approvals, "InlineKeyboardMarkup", lambda rows: SimpleNamespace(inline_keyboard=rows))
    adapter._is_callback_user_authorized = lambda *_a, **_kw: True
    monkeypatch.setattr("hermes_cli.config.load_config_readonly",
                        lambda: {"approvals": {"batch": {"enabled": True}}})
    ctx = TurnContext(session_key="session", _status_chat_id="100", _status_adapter_pinned=adapter,
                      _loop_for_step=asyncio.get_running_loop(),
                      source=SessionSource(platform=Platform.TELEGRAM, chat_id="100", chat_type="dm", user_id="1"))
    turn = TurnRunner(None, ctx)
    entries = [_ApprovalEntry({"command": f"printf '{item}'", "request_id": item}) for item in ("a", "b")]
    entries[1].data["command"] += "\nprintf done"
    entries[1].data["approval_summary"] = {"what": "Print a marker", "why": "Check output",
                                            "risk": "None expected", "undo": "Nothing changes"}
    for entry in entries:
        entry.authority = {"requester_id": "1", "approvers": []}
    monkeypatch.setitem(approval._gateway_queues, "session", entries.copy())
    await asyncio.to_thread(turn._render_approval_sync, entries[0].data, background=True)
    edit_started = asyncio.Event()
    release_edit = asyncio.Event()

    async def edit(**_kwargs):
        edit_started.set()
        if tap_before_receipt:
            await release_edit.wait()
        return SimpleNamespace(message_id=42)

    bot.edit_message_text.side_effect = edit
    delivery = asyncio.create_task(asyncio.to_thread(turn._render_approval_sync, entries[1].data, background=True))
    await asyncio.wait_for(edit_started.wait(), 2)

    assert bot.send_message.await_count == 1
    assert bot.edit_message_text.await_count == 1
    sent = bot.send_message.await_args.kwargs
    edited = bot.edit_message_text.await_args.kwargs
    assert edited["message_id"] == 42
    assert "printf" in edited["text"] and "&#x27;b&#x27;" in edited["text"]
    assert '<blockquote expandable>printf &#x27;b&#x27;\nprintf done</blockquote>' in edited["text"]
    for name, value in entries[1].data["approval_summary"].items():
        assert f"<b>{name.title()}:</b> {value}" in edited["text"]
    query = AsyncMock()
    query.message = SimpleNamespace(chat_id=100, message_id=42, chat=SimpleNamespace(type="private"))
    query.from_user = SimpleNamespace(id=1, first_name="Alice")
    if not tap_before_receipt:
        await delivery
    query.data = sent["reply_markup"].inline_keyboard[0][0].callback_data
    await adapter._handle_callback_query(SimpleNamespace(callback_query=query), None)
    stale_tap_changed_queue = any(entry.event.is_set() for entry in entries)
    query.data = edited["reply_markup"].inline_keyboard[0][0].callback_data
    tap = asyncio.create_task(adapter._handle_callback_query(SimpleNamespace(callback_query=query), None))
    await asyncio.sleep(0)
    premature_grant = any(entry.event.is_set() for entry in entries)
    release_edit.set()
    await asyncio.wait_for(delivery, 2)
    await asyncio.wait_for(tap, 2)
    assert [entry.result for entry in entries] == ["once", "once"]
    assert not stale_tap_changed_queue
    assert not tap_before_receipt or not premature_grant
