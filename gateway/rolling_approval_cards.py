"""Rolling presentation state for request-bound messaging approvals.

The adapter owns one instance on its event loop. It supplies a destination key and
publishes an entire revision in one message; the decision queue remains in tools.approval.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass

from tools import approval

logger = logging.getLogger(__name__)


def maybe_render(turn, adapter, approval_data, command, description) -> bool:
    """Opt-in at the messaging notifier; don't alter the legacy path otherwise."""
    from concurrent.futures import TimeoutError

    from gateway.run import _redact_approval_command
    from hermes_cli.config import load_config_readonly

    if not callable(getattr(type(adapter), "send_rolling_exec_approval", None)):
        return False
    approvals = load_config_readonly().get("approvals")
    settings = approvals.get("batch") if isinstance(approvals, dict) else None
    if not isinstance(settings, dict) or settings.get("enabled") is not True:
        return False
    window = settings.get("window_s", 300)
    limit = settings.get("max_items", 8)
    grouping = settings.get("group_by", "session")
    if type(window) is not int or not 1 <= window <= 3600:
        window = 300
    if type(limit) is not int or not 1 <= limit <= 8:
        limit = 8
    if grouping not in ("session", "profile", "lane", "project"):
        grouping = "session"
    ctx = turn._ctx
    session_key = ctx.session_key or ""
    if not session_key:
        return False
    grouping = configured_group(settings, grouping, session_key)
    supplied = approval_data.get("approval_summary")
    summary = tuple(
        (name, _redact_approval_command(supplied[name]))
        for name in ("what", "why", "risk", "undo")
        if isinstance(supplied, dict) and isinstance(supplied.get(name), str) and supplied[name].strip()
    )
    data = {**approval_data, "command": command, "description": description, "display_summary": summary}
    future = turn._schedule(
        adapter.send_rolling_exec_approval(ctx._status_chat_id, session_key,
                                           ctx._status_thread_metadata or {}, data, grouping, window, limit),
        "Rolling exec approval delivery scheduling error",
    )
    if future is None:
        return False
    try:
        return future.result(timeout=15)
    except TimeoutError:
        # The send/edit may still land. Do not publish a duplicate single prompt.
        return True


def configured_group(settings, mode, session_key):
    """Only operator configuration can put two sessions in the same lane/project."""
    if mode == "profile":
        return "profile", ""
    if mode in ("lane", "project"):
        mapping = settings.get(f"{mode}_by_session")
        label = mapping.get(session_key) if isinstance(mapping, dict) else None
        if isinstance(label, str) and label.strip():
            return mode, label.strip()
    return "session", session_key


@dataclass(frozen=True)
class ApprovalCardItem:
    session_key: str
    request_id: str
    command: str
    summary: str
    details: tuple[tuple[str, str], ...] = ()

    @property
    def ref(self):
        return self.session_key, self.request_id


@dataclass(frozen=True)
class _Card:
    started: float
    message_id: str
    revision: str
    items: tuple[ApprovalCardItem, ...]


class RollingApprovalCards:
    def __init__(self, publish):
        self._publish = publish
        self._cards: dict[tuple, _Card] = {}
        self._publishing: dict[tuple, tuple[str, asyncio.Event]] = {}
        self._lock = asyncio.Lock()
        self._refresh_tasks: set[asyncio.Task] = set()

    async def add(self, route: tuple, session_key: str, data: dict, *, window_s: int, max_items: int) -> bool:
        """True when a full command was delivered; False permits the normal single prompt.

        The publisher returns None only when it knows no new revision was delivered.
        Ambiguous results raise instead of permitting duplicate delivery via fallback.
        """
        request_id = data.get("request_id")
        command = data.get("command")
        if not request_id or not command:
            return False
        item = ApprovalCardItem(
            session_key, request_id, command, data.get("description") or command, data.get("display_summary", ()),
        )
        async with self._lock:
            return await self._add_locked(route, item, window_s, max_items)

    async def _add_locked(self, route, item, window_s, max_items) -> bool:
        now = time.monotonic()
        card = self._cards.get(route)
        started = card.started if card else now
        live = self._live_items(card.items) if card else ()
        if live and (now - started >= window_s or len(live) >= max_items):
            return False
        if item.ref in (existing.ref for existing in live):
            return True
        revision, items = uuid.uuid4().hex, (*live, item)
        if not await self._publish_revision(route, card, revision, items, started if live else now):
            return False
        self._observe_settle(route, item)
        return True

    async def _publish_revision(self, route, card, revision, items, started):
        receipt = asyncio.Event()
        self._publishing[route] = (revision, receipt)
        try:
            result = await self._publish(route, card.message_id if card else None, revision, items)
            if not getattr(result, "success", False) or not result.message_id:
                return False
            if items:
                self._cards[route] = _Card(started, str(result.message_id), revision, items)
                for entry in items:
                    approval.restrict_gateway_approval_card_to_deny(*entry.ref, restricted=False)
            return True
        finally:
            self._publishing.pop(route)
            receipt.set()

    def _observe_settle(self, route, item):
        loop = asyncio.get_running_loop()

        def schedule(_reason=None):
            if not loop.is_closed():
                loop.call_soon_threadsafe(self._spawn_refresh, route)

        if not approval.observe_gateway_settle(item.session_key, item.request_id, schedule):
            schedule()

    def _spawn_refresh(self, route):
        task = asyncio.create_task(self._refresh(route))
        self._refresh_tasks.add(task)
        task.add_done_callback(self._refresh_tasks.discard)

    async def _refresh(self, route):
        async with self._lock:
            card = self._cards.get(route)
            if card is None:
                return
            items = self._live_items(card.items)
            if items == card.items:
                return
            revision = uuid.uuid4().hex
            try:
                await self._publish_revision(route, card, revision, items, card.started)
            except Exception:
                logger.debug("Could not refresh rolling approval card", exc_info=True)
            if not items:
                self._cards.pop(route, None)

    @staticmethod
    def _live_items(items):
        ids = {}
        for item in items:
            if item.session_key not in ids:
                ids[item.session_key] = {data["request_id"] for data in approval.list_gateway_approvals(item.session_key)}
        return tuple(item for item in items if item.request_id in ids[item.session_key])

    def answer_message(self, destination, message_id, revision, choice, selection, *, actor_id, **authority):
        """A platform callback knows the message destination, not the internal group key."""
        for route, card in self._cards.items():
            if route[:2] == destination and card.message_id == message_id and card.revision == revision:
                return self.answer(route, message_id, revision, choice, selection, actor_id=actor_id, **authority)
        return 0

    async def answer_after_receipt(self, destination, message_id, revision, choice, selection, *, actor_id, **authority):
        """Wait briefly for this revision, then check its confirmed destination and message ID."""
        for route, (publishing_revision, receipt) in self._publishing.items():
            if route[:2] == destination and revision == publishing_revision:
                break
        else:
            receipt = None
        if receipt is not None:
            try:
                await asyncio.wait_for(receipt.wait(), timeout=2)
            except TimeoutError:
                return 0
        return self.answer_message(destination, message_id, revision, choice, selection,
                                   actor_id=actor_id, **authority)

    def answer(self, route, message_id, revision, choice, selection, *, actor_id, **authority):
        """Answer a current revision from the same route and message, not the live queue."""
        card = self._cards.get(route)
        if route in self._publishing or card is None or card.message_id != message_id or card.revision != revision:
            return 0
        if selection == "all":
            items = card.items
        elif selection in {str(i) for i in range(1, len(card.items) + 1)}:
            items = (card.items[int(selection) - 1],)
        else:
            return 0
        return approval.resolve_gateway_approval_snapshot(
            tuple(item.ref for item in items), choice, actor_id=actor_id, **authority)
