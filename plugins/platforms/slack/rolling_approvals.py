"""Slack's Block Kit transport for rolling approvals.

One message per batch, edited in place. Only "once" and "deny" are offered; the command shown
is the complete (already redacted) text, so a card that cannot hold it fails closed to the
legacy single prompt.
"""
import re
from functools import partial
from html import escape

from gateway.platforms.base import SendResult
from gateway.rolling_approval_cards import RollingApprovalCards
from hermes_constants import hermes_home_key

ACTION_RE = re.compile(r"^hermes_rolling_(once|deny)_(all|[1-8])$")
_SECTION_CAP = 3000  # Slack section text cap; sanitize_blocks would silently clip a longer one


def batches(adapter):
    state = getattr(adapter, "_rolling_approval_cards", None)
    if state is None:
        state = adapter._rolling_approval_cards = RollingApprovalCards(partial(publish, adapter))
    return state


def _destination(adapter, chat_id, metadata):
    """(workspace, channel), thread: the exact place the card lands and its taps come from."""
    thread = adapter._resolve_thread_ts(None, metadata) or ""
    return (adapter._metadata_team_id(metadata), str(chat_id)), str(thread)


async def deliver(adapter, chat_id, session_key, metadata, data, group_by, window_s, max_items):
    # The legacy path owns the smart-denial warning.
    if data.get("smart_denied") or not adapter._app:
        return False
    chat_id = await adapter._dm_target(chat_id, metadata)
    destination, thread = _destination(adapter, chat_id, metadata)
    route = destination, thread, hermes_home_key(), group_by
    return await batches(adapter).add(route, session_key, data, window_s=window_s, max_items=max_items)


def render(revision, items):
    """(fallback text, blocks), or None when the whole command cannot be shown."""
    if not items:
        return "No pending approvals in this batch.", [
            {"type": "section", "text": {"type": "mrkdwn", "text": "No pending approvals in this batch."}}]

    def button(label, choice, selection, style):
        out = {"type": "button", "text": {"type": "plain_text", "text": label},
               "action_id": f"hermes_rolling_{choice}_{selection}", "value": revision}
        if style:
            out["style"] = style
        return out

    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text":
         ":warning: *Pending approvals*\nOnly approve commands you have reviewed."}},
        {"type": "actions", "elements": [button("Approve all once", "once", "all", "primary"),
                                         button("Deny all", "deny", "all", "danger")]}]
    for index, item in enumerate(items, start=1):
        if "```" in item.command:
            return None  # a fence cannot be escaped in mrkdwn; the legacy prompt handles this
        summary = " ".join(item.summary.split())[:300]
        details = "".join(f"\n{name.title()}: {' '.join(value.split())[:300]}" for name, value in item.details)
        command = f"```{escape(item.command, quote=False)}```"
        if len(command) > _SECTION_CAP:
            return None
        blocks.append({"type": "section", "text": {"type": "plain_text", "text": f"{index}. {summary}{details}"}})
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": command}})
        blocks.append({"type": "actions", "elements": [
            button(f"Approve {index} once", "once", str(index), "primary"),
            button(f"Deny {index}", "deny", str(index), "danger")]})
    return "Pending approvals", blocks


async def publish(adapter, route, old_message, revision, items):
    (team_id, chat_id), thread, *_ = route
    rendered = render(revision, items)
    if rendered is None or not adapter._app:
        return None  # no network operation took place; caller may use its legacy prompt
    text, blocks = rendered
    client = adapter._get_client(chat_id, team_id=team_id or None)
    if old_message:
        try:
            await client.chat_update(channel=chat_id, ts=str(old_message), text=text, blocks=blocks)
            return SendResult(success=True, message_id=str(old_message))
        except Exception as exc:
            # Only an explicit missing-message answer is definitive; anything else may have landed.
            if not items or "message_not_found" not in str(exc).lower():
                raise
    kwargs = {"channel": chat_id, "text": text, "blocks": blocks}
    if thread:  # no fallback to a different thread: taps must come from this exact destination
        kwargs["thread_ts"] = thread
    sent = await client.chat_postMessage(**kwargs)
    ts = (sent or {}).get("ts")
    if not ts:
        raise RuntimeError("Slack accepted a rolling approval card without returning its ts")
    return SendResult(success=True, message_id=str(ts))


async def answer(adapter, ack, body, action):
    started = await adapter._begin_interaction(ack, body, action, "approval")
    if started is None:  # unauthorized: same silent refusal as the legacy buttons
        return
    team_id, action_id, revision, message, msg_ts, channel_id, _user_name, user_id = started
    parsed = ACTION_RE.match(action_id or "")
    if not parsed or not msg_ts:
        return
    choice, selection = parsed.groups()
    thread = str(message.get("thread_ts") or "")
    cards = batches(adapter)
    count = 0
    # The card may be keyed without a team id while the click carries one (legacy does the same).
    for team in dict.fromkeys((str(team_id or ""), "")):
        count = await cards.answer_after_receipt(
            ((team, str(channel_id)), thread), str(msg_ts), revision, choice, selection,
            actor_id=user_id, extra=adapter.config.extra)
        if count:
            break
    if not count:
        await adapter._get_client(channel_id, team_id=team_id or None).chat_postEphemeral(
            channel=channel_id, user=user_id, thread_ts=thread or None,
            text="This approval card is out of date, still updating, or not yours to answer. Check the latest card.")
