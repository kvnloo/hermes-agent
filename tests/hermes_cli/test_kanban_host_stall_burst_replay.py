"""Replay of 12-03 11:49:33 (t_cdb9cef0): one host stall, three cards of three profiles, no gave_up.

macOS memory pressure (11:46:01-11:49:19) stalled the gateway owner loops: ``worker_receipt_timeout``
on saves, then ``Managed worker lost: managed_worker_failed``. The sweep booked t_5c125901 (poteto),
t_d9cfe8d6 (z0-judge) and t_7492f98e (matt) ``crashed`` with one fingerprint, took the systemic
branch (limit 1, sticky) and each was ``gave_up`` after ONE crash. The submitters' last line was
``Kanban owner refused: Kanban execution unknown; retained by owner``; matt's owner had recorded
``worker_lost``. Mixed evidence, one tick: all three go back to ``ready``, uncounted.
"""

from __future__ import annotations

import pytest

from hermes_cli import kanban_db_dispatch as kbd
from tests.hermes_cli.test_kanban_forced_restart_requeue import (  # noqa: F401  (fixture + helpers)
    _assert_requeued_infra, _owner_refused, board,
)


def _burst(board):
    for tid in ("t_5c125901", "t_d9cfe8d6"):
        _owner_refused(board, tid, "Kanban execution unknown; retained by owner")
    board.live_worker("t_7492f98e", worker_lost=True)


def test_the_1149_burst_requeues_all_three_cards_uncounted(board):
    _burst(board)
    board.tick()
    for tid in ("t_5c125901", "t_d9cfe8d6", "t_7492f98e"):
        _assert_requeued_infra(board, tid)
        assert board.state(tid)["status"] == "ready"


def test_the_burst_on_a_card_that_keeps_dying_still_reaches_the_breaker(board):
    """The allowance is bounded: past ``INFRA_REQUEUE_LIMIT`` the card's own crash counts again."""
    for _ in range(kbd.INFRA_REQUEUE_LIMIT):
        _burst(board)
        board.tick()
    for _ in range(kbd.DEFAULT_FAILURE_LIMIT):
        _burst(board)
        board.tick()
    assert board.state("t_7492f98e")["status"] == "blocked"
