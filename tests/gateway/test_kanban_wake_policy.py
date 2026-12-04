"""Wake coalescing: only completion and true Kevin gates wake the chat."""

from types import SimpleNamespace

import pytest

from gateway.kanban_wake_policy import is_kevin_gate, wake_kinds


def _ev(kind, **payload):
    return SimpleNamespace(kind=kind, payload=payload or None)


def test_completion_wakes():
    assert wake_kinds([_ev("completed", summary="done")]) == {"completed"}


@pytest.mark.parametrize("kind", ["crashed", "timed_out", "status", "archived", "unblocked"])
def test_retries_and_bookkeeping_do_not_wake(kind):
    assert wake_kinds([_ev(kind)]) == set()


def test_retry_storm_with_final_completion_wakes_once_for_completion():
    events = [_ev("crashed"), _ev("timed_out"), _ev("crashed"), _ev("completed")]
    assert wake_kinds(events) == {"completed"}


@pytest.mark.parametrize(
    "reason",
    [
        "needs payment of $40 to renew the domain",
        "need Kevin's API key for the service",
        "requires sudo on groot",
        "delete outside sandbox: rm the Passport media dir",
        "push to main on the fork",
        "posting as Kevin on X",
        "copy >5GB of video to the NAS",
    ],
)
def test_each_kevin_gate_wakes(reason):
    assert wake_kinds([_ev("blocked", reason=reason)]) == {"blocked"}


@pytest.mark.parametrize(
    "reason", ["waiting on t_abc to finish", "rate limited, retry later", "", None]
)
def test_routine_block_does_not_wake(reason):
    assert wake_kinds([_ev("blocked", reason=reason)]) == set()


def test_explicit_human_block_kinds_wake():
    assert is_kevin_gate({"kind": "needs_input", "reason": "which color?"})
    assert is_kevin_gate({"kind": "capability", "reason": "no access"})
    assert not is_kevin_gate({"kind": "dependency", "reason": "waiting"})
    assert not is_kevin_gate({"kind": "transient", "reason": "flaky"})


def test_triage_gave_up_and_review_handoffs_still_wake():
    for kind in ("block_loop_detected", "gave_up", "review_requested", "changes_requested"):
        assert wake_kinds([_ev(kind)]) == {kind}
