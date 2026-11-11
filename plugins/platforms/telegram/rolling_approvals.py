"""Telegram's atomic text + keyboard transport for rolling approvals."""
from functools import partial
from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest

from gateway.platforms.base import SendResult, utf16_len
from gateway.rolling_approval_cards import RollingApprovalCards
from hermes_constants import hermes_home_key


def batches(adapter):
    state = getattr(adapter, "_rolling_approval_cards", None)
    if state is None:
        state = adapter._rolling_approval_cards = RollingApprovalCards(partial(publish, adapter))
    return state


async def deliver(adapter, chat_id, session_key, metadata, data, group_by, window_s, max_items):
    # The legacy path owns direct-message topics and the smart-denial warning.
    if metadata.get("direct_messages_topic_id") is not None or data.get("smart_denied"):
        return False
    # Keep grouping inside a single bot, profile and destination, even in profile mode.
    topic = adapter._metadata_thread_id(metadata)
    route = str(chat_id), str(topic or ""), hermes_home_key(), group_by
    return await batches(adapter).add(route, session_key, data, window_s=window_s, max_items=max_items)


def render(revision, items):
    if not items:
        return "No pending approvals in this batch.", InlineKeyboardMarkup([])
    sections = ["<b>Pending approvals</b>\nOnly approve commands you have reviewed."]
    rows = [[InlineKeyboardButton("Approve all once", callback_data=f"eb:{revision}:once:all"),
             InlineKeyboardButton("Deny all", callback_data=f"eb:{revision}:deny:all")]]
    for index, item in enumerate(items, start=1):
        summary = " ".join(item.summary.split())[:300]
        details = "".join(f"<b>{name.title()}:</b> {escape(' '.join(value.split())[:300])}\n"
                          for name, value in item.details)
        # Telegram can collapse a multiline quote, while keeping the full command on-card.
        if "\n" in item.command:
            command = f"<blockquote expandable>{escape(item.command)}</blockquote>"
        else:
            command = f"<pre>{escape(item.command)}</pre>"
        sections.append(f"<b>{index}. {escape(summary)}</b>\n{details}{command}")
        rows.append([InlineKeyboardButton(f"Approve {index} once", callback_data=f"eb:{revision}:once:{index}"),
                     InlineKeyboardButton(f"Deny {index}", callback_data=f"eb:{revision}:deny:{index}")])
    return "\n\n".join(sections), InlineKeyboardMarkup(rows)


async def publish(adapter, route, old_message, revision, items):
    chat_id, topic, *_ = route
    text, keyboard = render(revision, items)
    if utf16_len(text) > adapter.MAX_MESSAGE_LENGTH or not adapter._bot:
        return None  # no network operation took place; caller may use its legacy prompt
    adapter._hold_chat_outbound_slot(chat_id)
    fields = dict(chat_id=int(chat_id), text=text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
    if old_message:
        try:
            await adapter._bot.edit_message_text(message_id=int(old_message), **fields)
            return SendResult(success=True, message_id=old_message)
        except BadRequest as exc:
            if not items or "message to edit not found" not in str(exc).lower():
                raise
            # An explicit missing-message response is definitive. Network errors never resend.
    if topic:
        fields["message_thread_id"] = int(topic)
    # No fallback to a different thread: the callback must arrive from this exact destination.
    sent = await adapter._bot.send_message(**fields)
    return SendResult(success=True, message_id=str(sent.message_id))


async def answer(adapter, query, data, cb):
    from plugins.platforms.telegram.adapter import _unauthorized, answer_callback

    if not await adapter._callback_authorized(query, cb, _unauthorized()):
        return
    parts = data.split(":")
    message_id = getattr(query.message, "message_id", None)
    if len(parts) != 4 or message_id is None:
        return await answer_callback(query, "This approval card is no longer active.")
    _, revision, choice, selection = parts
    count = await batches(adapter).answer_after_receipt(
        (str(cb["chat_id"]), str(cb["thread_id"] or "")), str(message_id), revision, choice, selection,
        actor_id=getattr(query.from_user, "id", None), extra=adapter.config.extra,
    )
    if count:
        adapter.resume_typing_for_chat(str(cb["chat_id"]))
    return await answer_callback(query, f"Answered {count} request(s)." if count else "This card may still be updating. Check the latest card and retry.")
