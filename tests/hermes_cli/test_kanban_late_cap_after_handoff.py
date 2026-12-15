"""A budget cap that fires after the worker handed its card off must not undo the handoff."""

import logging

from agent.turn_finalizer import _record_kanban_budget_exhausted
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


def test_late_budget_cap_leaves_a_review_handoff_alone():
    kb.init_db()
    with kbc.connect_closing() as conn:
        # max_retries=1: one charged failure trips the breaker.
        tid = kb.create_task(conn, title="Hand off", assignee="worker", max_retries=1)
        run_id = kb.claim_task(conn, tid).current_run_id
        assert kb.request_review(conn, tid, summary="Ready for review", expected_run_id=run_id)
        card, events = kb.get_task(conn, tid), kb.list_events(conn, tid)

        _record_kanban_budget_exhausted(tid, 4, 4, logging.getLogger(__name__))

        assert kb.get_task(conn, tid) == card
        assert card.status == "review"
        assert kb.list_events(conn, tid) == events
