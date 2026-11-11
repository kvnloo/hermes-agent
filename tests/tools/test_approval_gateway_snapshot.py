"""A batch decision applies only to exact, still-answerable entries."""
import pytest

from tools import approval
from tools.approval_gateway_wait import _ApprovalEntry


@pytest.fixture
def pending(monkeypatch):
    entries = [_ApprovalEntry({"request_id": rid, "command": f"printf '{rid}'"})
               for rid in ("first", "second", "later")]
    for entry in entries:
        entry.authority = {"requester_id": "alice", "approvers": []}
        entry.card_deny_only = False
    monkeypatch.setitem(approval._gateway_queues, "session", list(entries))
    return entries


def test_batch_once_leaves_later_request_pending(pending):
    count = approval.resolve_gateway_approval_snapshot(
        (("session", "first"), ("session", "second")), "once", actor_id="alice")
    assert count == 2
    assert [entry.result for entry in pending] == ["once", "once", None]
    assert [entry.event.is_set() for entry in pending] == [True, True, False]


@pytest.mark.parametrize("blocked", ["missing", "not_shown", "other_requester", "permanent", "duplicate"])
def test_batch_preflights_every_entry_before_releasing_any(pending, blocked):
    first, second, later = pending
    refs = (("session", "first"), ("session", "second"))
    choice = "once"
    if blocked in {"missing", "not_shown", "other_requester"}:
        mutations = {
            "missing": lambda: approval.withdraw_gateway_approval("session", "second", "request expired"),
            "not_shown": lambda: setattr(second, "card_deny_only", True),
            "other_requester": lambda: second.authority.update(requester_id="bob"),
        }
        mutations[blocked]()
    if blocked == "permanent":
        choice = "always"
    if blocked == "duplicate":
        refs = (refs[0], refs[0])
    assert approval.resolve_gateway_approval_snapshot(refs, choice, actor_id="alice") == 0
    assert not first.event.is_set()
    assert not later.event.is_set()
    assert [entry.result for entry in pending] == [None, None, None]


def test_batch_deny_does_not_need_whole_command(pending):
    pending[1].card_deny_only = True
    count = approval.resolve_gateway_approval_snapshot(
        (("session", "first"), ("session", "second")), "deny", actor_id="alice")
    assert count == 2
    assert [entry.result for entry in pending] == ["deny", "deny", None]
