"""A forced gateway restart names the kanban cards it interrupts before it acts (t_b5830724).

11-29 20:49:48 the pc gateway's force logged ``managed(session=local-00d6…, pid=25758)``, and the
default gateway's drain logged ``active_at_start=0``. Neither said which cards were about to die, so the
approval note "running agents stop and resume from their cards" could not be checked against anything.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from types import SimpleNamespace

import pytest

from gateway import restart_when_idle
from gateway.session_managed_worker import _kanban_card_of
from gateway.session_runtime_workers import kanban_cards, managed_worker_units


def _worker(pid, card=None, closed=False):
    w = SimpleNamespace(closed=threading.Event(), worker=(pid,), process=SimpleNamespace(pid=pid),
                        kanban_card=card)
    if closed:
        w.closed.set()
    return w


def test_a_card_attempt_row_records_its_card_and_a_chat_turn_does_not():
    card = {"board": "default", "task_id": "t_70de923d", "run_id": 2851}
    assert _kanban_card_of({"payload": {"text": "work kanban task t_70de923d", "kanban_card_v1": card}}) == card
    assert _kanban_card_of({"payload": {"text": "hi"}}) is None
    assert _kanban_card_of({"payload": {"kanban_card_v1": {"board": "default"}}}) is None


def test_managed_units_name_their_cards_and_skip_closed_workers():
    authority = SimpleNamespace(_managed_workers={
        "sess-a": _worker(19270, {"task_id": "t_70de923d"}),
        "sess-b": _worker(27750, {"task_id": "t_2e6dd108"}),
        "sess-chat": _worker(30000),
        "sess-done": _worker(30001, {"task_id": "t_closed"}, closed=True),
    })
    units = managed_worker_units(authority)
    assert [u.get("card") for u in units] == ["t_70de923d", "t_2e6dd108", None]
    assert kanban_cards(units + units) == ["t_70de923d", "t_2e6dd108"]


@pytest.mark.asyncio
async def test_a_force_names_the_cards_before_the_stop(caplog):
    units = [{"kind": "managed", "session": "sess-a", "pid": 19270, "card": "t_70de923d"},
             {"kind": "managed", "session": "sess-b", "pid": 27750, "card": "t_2e6dd108"},
             {"kind": "chat", "session": "agent:main", "pid": 1}]
    force = asyncio.Event()
    force.set()
    runner = SimpleNamespace(_restart_force_event=force, _describe_active_work=lambda: units,
                             _awaitable_work_count=lambda: 0)
    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        assert await restart_when_idle.await_idle(runner) is False
    text = caplog.text
    assert "interrupting 2 kanban card(s) [t_70de923d, t_2e6dd108]" in text
    assert "managed(card=t_70de923d, session=sess-a, pid=19270)" in text
