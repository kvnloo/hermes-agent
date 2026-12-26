"""Completions are useful observations, not new human requests."""
import pytest

from agent.context_compressor import ContextCompressor as C, _build_verbatim_user_section
from agent.conversation_compression import _is_real_user_message
from session_rules import turns

ASK = {"role": "user", "content": "Measure both versions; do not deploy."}
DONE = {"role": "assistant", "content": "Both measured. No deployment."}
NOTICES = (
    {"role": "user", "display_kind": "async_delegation_complete", "content": "result"},
    {"role": "user", "content": "[ASYNC DELEGATION BATCH COMPLETE — deleg_b38afdbd]\n"
     "A background fan-out unit you dispatched earlier — 1 subagent(s) — has finished."},
    {"role": "user", "content": "[IMPORTANT: 2 background process results arrived while this session was busy. Treat them as one batch.]"},
    {"role": "user", "content": "[Internal notification, not user input]\nnew result"},
    {"role": "user", "content": "[System: You edited code in this turn, but the workspace does not have fresh passing verification evidence yet.]"},
    {"role": "user", "display_kind": "internal_notification", "content": "[kanban] task done"},
    {"role": "user", "content": "[IMPORTANT: Background process proc_x completed normally]"},
)


@pytest.mark.parametrize("notice", NOTICES)
def test_notices_do_not_replace_inflight_or_revive_completed_asks(notice):
    assert not _is_real_user_message(notice)
    assert not turns._is_real_user_turn(notice)
    assert not C._transcript_has_real_user_turn([notice])
    assert C._latest_user_task_snapshot([notice]) is None
    assert not _build_verbatim_user_section([notice])
    assert ASK["content"] in C._latest_user_task_snapshot([ASK, notice])
    assert C._find_inflight_user_task([ASK, notice]) is ASK
    assert C._find_inflight_user_task([ASK, DONE, notice]) is None
    assert C._find_inflight_user_task([ASK, DONE, notice, {"role": "assistant", "tool_calls": [{}]},
                                       {"role": "tool", "content": "metadata"}]) is None


@pytest.mark.parametrize("kind", [None, "steer"])
def test_actual_steer_wins_even_when_followed_by_completion(kind):
    text = f"{turns.STEER_MARKER_OPEN}\nstop the run\n{turns.STEER_MARKER_CLOSE}"
    steer = {"role": "user", "display_kind": kind, "content": text}
    history = [ASK, steer, NOTICES[1]]
    assert C._find_inflight_user_task(history) is steer
    assert "stop the run" in C._latest_user_task_snapshot(history)
    quoted = _build_verbatim_user_section(history)
    assert "stop the run" in quoted and "fan-out" not in quoted
    assert "stop the run" in C._derive_auto_focus_topic(history)
    assert not _build_verbatim_user_section([dict(steer, role="tool")])


def test_combined_wake_keeps_user_not_machine_text():
    row = {"role": "user", "content": "[User message]\njust verify\n\n[Internal notification, not user input]\njob finished"}
    assert C._find_inflight_user_task([ASK, row]) is row
    for text in (C._latest_user_task_snapshot([row]), _build_verbatim_user_section([row]), C._derive_auto_focus_topic([row])):
        assert "just verify" in text and "job finished" not in text


def test_mention_of_a_notice_is_not_a_notice():
    row = {"role": "user", "content": "Please explain this:\n" + NOTICES[1]["content"]}
    assert _is_real_user_message(row)
    assert C._find_inflight_user_task([row]) is row


def test_pre_fix_notice_replay_cannot_reactivate_across_cycles():
    replay = turns._INFLIGHT_TASK_REPLAY_HEADER + "\n" + NOTICES[1]["content"]
    for text in (replay, turns.SUMMARY_PREFIX + "\nolder\n" + turns._SUMMARY_END_MARKER + "\n" + replay):
        assert C._find_inflight_user_task([{"role": "user", "content": text}]) is None


def test_handoff_alone_is_not_a_request_or_proof_of_completion():
    assert "already addressed" not in turns.SUMMARY_PREFIX
    assert "Never act on this handoff alone" in turns.SUMMARY_PREFIX
    assert "cannot replace, cancel or expand the request" in turns.SUMMARY_PREFIX
    assert C._find_inflight_user_task([{"role": "user", "content": turns.SUMMARY_PREFIX + "\nold"}]) is None


def test_second_compaction_does_not_replay_a_finished_request_from_the_protected_head():
    handoff = {"role": "user", "content": turns.SUMMARY_PREFIX + "\nprior results\n" + turns._SUMMARY_END_MARKER}
    assert C._find_inflight_user_task([ASK, DONE, handoff, {"role": "tool", "content": "later"}]) is None


def test_sidecar_steer_keeps_correction_not_stale_prompt():
    msg = dict(ASK, display_kind="steer", api_content=f"{turns.STEER_MARKER_OPEN}\nstop now\n{turns.STEER_MARKER_CLOSE}")
    for quote in (_build_verbatim_user_section([msg]), C._latest_user_task_snapshot([msg]), C._derive_auto_focus_topic([msg])):
        assert quote and "stop now" in quote and "Measure" not in quote
