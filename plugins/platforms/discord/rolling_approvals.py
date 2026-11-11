"""Discord's single-message transport for rolling approval cards.

State, revisions and the decision queue live in ``gateway.rolling_approval_cards`` and
``tools.approval``; this module only renders one message (redacted full commands + once/deny
buttons) and gates button taps exactly as the legacy ``ExecApprovalView`` does.
"""
from __future__ import annotations

import logging
from functools import partial
from typing import Any

from gateway.platforms.base import SendResult
from gateway.rolling_approval_cards import RollingApprovalCards
from hermes_constants import hermes_home_key

logger = logging.getLogger(__name__)

_ZWSP = "\u200b"
_BUTTONS_PER_ROW_PAIRS = 2  # two items (4 buttons) per row; row 0 holds the "all" pair


def batches(adapter) -> RollingApprovalCards:
    state = getattr(adapter, "_rolling_approval_cards", None)
    if state is None:
        state = adapter._rolling_approval_cards = RollingApprovalCards(partial(publish, adapter))
    return state


async def deliver(adapter, chat_id, session_key, metadata, data, group_by, window_s, max_items):
    """True when a rolling card carries the request; False keeps the legacy single prompt."""
    # The legacy path owns the smart-denial warning (deny-only, no batch approval).
    if data.get("smart_denied") or not session_key:
        return False
    # Interactive prompts post into the thread when present, so the thread is the destination.
    from plugins.platforms.discord.adapter import _prompt_target_id
    target = str(_prompt_target_id(chat_id, metadata))
    # Group only inside one bot, profile and destination. Never a request-supplied lane/project id.
    route = target, "", hermes_home_key(), group_by
    return await batches(adapter).add(route, session_key, data, window_s=window_s, max_items=max_items)


def _inline(text: str) -> str:
    """One neutral line for the item title: no markdown, no pings, no fence breaks."""
    text = " ".join(str(text).split())[:300]
    for ch in ("\\", "*", "_", "`", "~", "|", ">", "#", "[", "]"):
        text = text.replace(ch, "\\" + ch)
    return text.replace("@", "@" + _ZWSP).replace("<", "<" + _ZWSP)


def _code(command: str) -> str:
    return "```bash\n" + command + "\n```"


def render(items, mention_content=None) -> str:
    if not items:
        return "No pending approvals in this batch."
    sections = ["⚠️ **Pending approvals**\nOnly approve commands you have reviewed."]
    for index, item in enumerate(items, start=1):
        details = "".join(f"**{name.title()}:** {_inline(value)}\n" for name, value in item.details)
        sections.append(f"**{index}. {_inline(item.summary)}**\n{details}{_code(item.command)}")
    text = "\n\n".join(sections)
    return f"{mention_content}\n{text}" if mention_content else text


def build_rolling_approval_view(discord, base):
    """Return ``RollingApprovalView`` on ``base`` (the adapter's shared ``_HermesView``)."""
    from plugins.platforms.discord.adapter_config_readers import _read_discord_prompt_timeout

    class RollingApprovalView(base):
        def __init__(self, adapter, destination: tuple, revision: str, count: int):
            super().__init__(adapter._allowed_user_ids, adapter._allowed_role_ids,
                             timeout=_read_discord_prompt_timeout())
            self.adapter, self.destination, self.revision = adapter, destination, revision
            self._add("Approve all once", "once", "all", discord.ButtonStyle.green, 0)
            self._add("Deny all", "deny", "all", discord.ButtonStyle.red, 0)
            for index in range(1, count + 1):
                row = 1 + (index - 1) // _BUTTONS_PER_ROW_PAIRS
                self._add(f"Approve {index} once", "once", str(index), discord.ButtonStyle.green, row)
                self._add(f"Deny {index}", "deny", str(index), discord.ButtonStyle.red, row)

        def _add(self, label, choice, selection, style, row):
            button = discord.ui.Button(label=label, style=style, row=row)

            async def callback(interaction):
                await self._answer(interaction, choice, selection)

            button.callback = callback
            self.add_item(button)

        def _check_auth(self, interaction) -> bool:
            """Legacy gate: base admission, plus admins only when require_admin is on (fail closed)."""
            if not super()._check_auth(interaction):
                return False
            from plugins.platforms.discord.adapter_config_readers import _resolve_exec_approval_admin_gate
            require_admin, admins = _resolve_exec_approval_admin_gate(getattr(self.adapter.config, "extra", None))
            if not require_admin:
                return True
            uid = str(getattr(getattr(interaction, "user", None), "id", "") or "")
            return bool(uid) and uid in {str(a).strip() for a in admins}

        async def _answer(self, interaction, choice, selection):
            from agent.i18n import t
            from plugins.platforms.discord.adapter import _unauthorized

            if not self._check_auth(interaction):
                return await interaction.response.send_message(_unauthorized(), ephemeral=True)
            message_id = getattr(getattr(interaction, "message", None), "id", None)
            channel_id = getattr(interaction, "channel_id", None)
            if message_id is None or channel_id is None or (str(channel_id), "") != self.destination:
                return await interaction.response.send_message(
                    t("platform.discord.approval.no_longer_pending"), ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            count = await batches(self.adapter).answer_after_receipt(
                self.destination, str(message_id), self.revision, choice, selection,
                actor_id=getattr(interaction.user, "id", None),
                extra=getattr(self.adapter.config, "extra", None) or {})
            await interaction.followup.send(
                f"Answered {count} request(s)." if count
                else "This card may still be updating. Check the latest card and retry.", ephemeral=True)

    return RollingApprovalView


async def publish(adapter, route, old_message, revision, items):
    """Send or edit the one card. None only when no network write was attempted."""
    import plugins.platforms.discord.adapter as module

    target = route[0]
    if not adapter._client or not module.DISCORD_AVAILABLE:
        return None
    mention_content = adapter._approval_mention_content()
    if any("```" in item.command for item in items):
        return None  # Never silently modify the command to fit a code fence.
    text = render(items, mention_content)
    if len(text) > adapter.MAX_MESSAGE_LENGTH:
        return None  # a command could not be shown whole: legacy prompt, never a truncated grant
    try:
        channel = await adapter._resolve_channel(target)
    except Exception:
        logger.debug("[Discord] rolling approval channel unavailable", exc_info=True)
        return None
    discord = module.discord
    view = None
    if items:
        view = module.RollingApprovalView(adapter, (target, ""), revision, len(items))
        view.live_auth, view.answer_extra = adapter._component_live_auth, getattr(adapter.config, "extra", None) or {}
        view.current_gates = adapter._current_gate_sets
    mentions = discord.AllowedMentions(users=bool(mention_content), roles=False, everyone=False, replied_user=False)
    views = adapter.__dict__.setdefault("_rolling_approval_views", {})
    if old_message:
        try:
            message = channel.get_partial_message(int(old_message))
            await message.edit(content=text, view=view, allowed_mentions=mentions)
        except discord.NotFound:
            if not items:
                raise
            # An explicit missing-message response is definitive. Other errors never resend.
        else:
            _swap_view(views, route, view, message)
            return SendResult(success=True, message_id=str(old_message))
    kwargs: dict[str, Any] = {"content": text, "allowed_mentions": mentions}
    if view is not None:
        kwargs["view"] = view
    sent = await channel.send(**kwargs)
    _swap_view(views, route, view, sent)
    return SendResult(success=True, message_id=str(sent.id))


def _swap_view(views, route, view, message):
    previous = views.pop(route, None)
    if previous is not None:
        previous.stop()
    if view is not None:
        view._message = message
        views[route] = view
