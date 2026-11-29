"""Turn ownership of the consent-refusal latch (#160963 / PR #161030 review).

The ``consent_refused`` result flag must belong to the execution turn that hit the gate:

* a refusal followed by a synthetic user-role row in the SAME turn (out-of-band steer,
  iteration-limit summary request, plugin hook) still books 79;
* a refusal carried in from an EARLIER turn's history must not book 79 on a later
  clean turn;
* an authoritative interruption wins over a refusal in the same turn (130).

Each case goes through ``finalize_turn`` and then ``turn_exit_code(kanban_worker=True)``,
with the refusal row built by the real ``make_tool_result_message`` classifier.
"""

import json

from agent.status_output import StatusOutputMixin
from agent.tool_dispatch_helpers import make_tool_result_message
from agent.turn_finalizer import finalize_turn
from hermes_cli import kanban_db as kb
from hermes_cli.turn_exit import turn_exit_code

_REFUSAL = json.dumps({
    "output": "", "exit_code": -1, "status": "blocked",
    "error": "BLOCKED: User denied this command. The user has NOT consented to this action."})


class _StubBudget:
    used = 1
    max_total = 30
    remaining = 29


class _StubCompressor:
    last_prompt_tokens = 0


class _StubAgent(StatusOutputMixin):
    def __init__(self):
        self.max_iterations = 30
        self.iteration_budget = _StubBudget()
        self.context_compressor = _StubCompressor()
        self.model = "stub/model"
        self.provider = "stub"
        self.base_url = "http://stub"
        self.session_id = "sess-1"
        self.quiet_mode = True
        self.platform = "cli"
        self._interrupt_requested = False
        self._interrupt_message = None
        self._tool_guardrail_halt_decision = None
        self._response_was_previewed = False
        self._skill_nudge_interval = 0
        self._iters_since_skill = 0
        self._persist_user_message_idx = None
        for attr in (
            "session_input_tokens", "session_output_tokens", "session_cache_read_tokens",
            "session_cache_write_tokens", "session_reasoning_tokens", "session_prompt_tokens",
            "session_completion_tokens", "session_total_tokens", "session_estimated_cost_usd",
        ):
            setattr(self, attr, 0)
        self.session_cost_status = "ok"
        self.session_cost_source = "stub"

    def _save_trajectory(self, *a, **k):
        pass

    def _cleanup_task_resources(self, *a, **k):
        pass

    def _drop_trailing_empty_response_scaffolding(self, *a, **k):
        pass

    def _persist_session(self, *a, **k):
        pass

    def _emit_status(self, *a, **k):
        pass

    def _safe_print(self, *a, **k):
        pass

    def _handle_max_iterations(self, messages, n):
        return "summary"

    def _file_mutation_verifier_enabled(self):
        return False

    def _turn_completion_explainer_enabled(self):
        return False

    def _drain_pending_steer(self):
        return None

    def clear_interrupt(self):
        pass

    def _sync_external_memory_for_turn(self, **k):
        pass


def _tool_call(call_id, name="terminal"):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": call_id, "function": {"name": name, "arguments": "{}"}}]}


def _refusal_row(call_id):
    row = make_tool_result_message("terminal", _REFUSAL, call_id)
    assert row.get("_consent_refusal") is True  # the real classifier stamped it
    return row


def _finalize(agent, messages, *, history, user_message, interrupted=False,
              flush_baseline="history"):
    agent._persist_user_message_idx = len(history or [])
    # What turn entry records: the refusal-sequence watermark once the caller's history
    # (built before this turn) exists.
    agent._turn_entry_consent_seq = max(
        (m.get("_consent_refusal_seq") or 0 for m in (history or ())), default=0)
    return finalize_turn(
        agent,
        final_response="done",
        api_call_count=2,
        interrupted=interrupted,
        failed=False,
        messages=messages,
        conversation_history=history if flush_baseline == "history" else list(messages),
        effective_task_id="task-1",
        turn_id="turn-1",
        user_message=user_message,
        original_user_message=user_message,
        _should_review_memory=False,
        _turn_exit_reason="text_response(stop)",
    )


def test_refusal_then_synthetic_user_row_in_the_same_turn_books_79():
    """An in-turn injected user row (steer / iteration-limit request / hook) must not
    hide the refusal that came before it in the same turn."""
    messages = [
        {"role": "user", "content": "deploy the change"},
        _tool_call("c1"),
        _refusal_row("c1"),
        {"role": "user", "content": "[out-of-band steer] wrap up and report"},
        {"role": "assistant", "content": "done"},
    ]
    result = _finalize(_StubAgent(), messages, history=None, user_message="deploy the change")
    assert result["consent_refused"] is True
    assert turn_exit_code(result, kanban_worker=True) == kb.KANBAN_NEEDS_INPUT_EXIT_CODE


def test_refusal_from_an_earlier_turn_does_not_book_79_on_a_clean_turn():
    """The in-memory history handed to the next turn still carries the stamped row; the
    later clean turn must exit 0."""
    history = [
        {"role": "user", "content": "deploy the change"},
        _tool_call("c1"),
        _refusal_row("c1"),
        {"role": "assistant", "content": "blocked at the gate"},
    ]
    messages = list(history) + [
        {"role": "user", "content": "now just read the README"},
        _tool_call("c2", "read_file"),
        make_tool_result_message("read_file", "README contents", "c2"),
        {"role": "assistant", "content": "done"},
    ]
    result = _finalize(_StubAgent(), messages, history=history,
                       user_message="now just read the README")
    assert result["consent_refused"] is False
    assert turn_exit_code(result, kanban_worker=True) == 0


def test_same_turn_refusal_survives_in_place_compaction_rebinding_the_baseline():
    """In-place compaction rebinds ``conversation_history`` to the flush baseline
    (``list(messages)``), which includes this turn's rows: the latch must not read it as
    "earlier turns" and drop this turn's refusal."""
    messages = [
        {"role": "user", "content": "deploy the change"},
        _tool_call("c1"),
        _refusal_row("c1"),
        {"role": "assistant", "content": "done"},
    ]
    result = _finalize(_StubAgent(), messages, history=None, user_message="deploy the change",
                       flush_baseline="compacted")
    assert result["consent_refused"] is True
    assert turn_exit_code(result, kanban_worker=True) == kb.KANBAN_NEEDS_INPUT_EXIT_CODE


def test_only_refusal_rows_advance_the_watermark():
    from agent.tool_dispatch_helpers import consent_refusal_watermark, refused_since
    before = consent_refusal_watermark()
    clean = make_tool_result_message("read_file", "README contents", "c2")
    assert consent_refusal_watermark() == before and "_consent_refusal_seq" not in clean
    refusal = _refusal_row("c1")
    assert refusal["_consent_refusal_seq"] == consent_refusal_watermark() > before
    assert refused_since([clean, refusal], before)
    assert not refused_since([clean, refusal], consent_refusal_watermark())
    assert not refused_since(None, 0)


def test_a_refusal_row_stamped_by_another_process_never_counts():
    """The counter restarts in every process, so a stamped row handed over from another
    process (JSON history from a client, an export) would compare as new. This turn's
    tool loop builds its rows in this process; a foreign row is carried by definition."""
    from agent.tool_dispatch_helpers import refused_since
    foreign = {**_refusal_row("c1"), "_consent_refusal_proc": "another-process",
               "_consent_refusal_seq": 10 ** 9}
    assert not refused_since([foreign], 0)


def test_a_malformed_stamp_does_not_raise_or_count():
    from agent.tool_dispatch_helpers import refused_since
    for bad in ("7", None, True, 3.5, object()):
        row = dict(_refusal_row("c1"))
        row["_consent_refusal_seq"] = bad
        assert not refused_since([row], 0)


def test_watermark_is_consumed_so_a_skipped_prologue_counts_every_refusal():
    """A stale watermark from an earlier turn must not outlive its turn: if the next
    turn's prologue did not run, the finalizer falls back to counting every stamped row."""
    agent = _StubAgent()
    messages = [{"role": "user", "content": "deploy the change"}, _tool_call("c1"),
                _refusal_row("c1"), {"role": "assistant", "content": "done"}]
    first = _finalize(agent, messages, history=None, user_message="deploy the change")
    assert first["consent_refused"] is True
    assert getattr(agent, "_turn_entry_consent_seq", None) is None


def _wired_agent():
    """One agent object that goes through the real turn prologue AND the real finalizer, so
    the turn-entry snapshot is recorded by ``build_turn_context`` itself, not by the test."""
    from tests.agent.test_turn_context import _FakeAgent

    class _Wired(_StubAgent, _FakeAgent):
        def __init__(self):
            _FakeAgent.__init__(self)
            _StubAgent.__init__(self)

    return _Wired()


def _turn_through_the_real_prologue(agent, history, user_message, tail, *, mid_turn=None):
    from unittest.mock import patch

    from tests.agent.test_turn_context import _build

    with patch("agent.auxiliary_client.set_runtime_main", lambda *a, **k: None):
        ctx = _build(agent, conversation_history=history, user_message=user_message)
    # The turn's own rows are built AFTER turn entry, as the tool loop builds them.
    messages = ctx.messages + tail()
    if mid_turn is not None:
        messages = mid_turn(messages)
    return finalize_turn(
        agent, final_response="done", api_call_count=2, interrupted=False, failed=False,
        messages=messages, conversation_history=history, effective_task_id="task-1",
        turn_id="turn-1", user_message=user_message, original_user_message=user_message,
        _should_review_memory=False, _turn_exit_reason="text_response(stop)")


def test_real_turn_entry_wiring_drops_an_earlier_turns_refusal():
    """Same as the earlier-turn case, but the carried rows come from build_turn_context."""
    history = [
        {"role": "user", "content": "deploy the change"},
        _tool_call("c1"),
        _refusal_row("c1"),
        {"role": "assistant", "content": "blocked at the gate"},
    ]
    agent = _wired_agent()
    result = _turn_through_the_real_prologue(agent, history, "now just read the README", lambda: [
        _tool_call("c2", "read_file"),
        make_tool_result_message("read_file", "README contents", "c2"),
        {"role": "assistant", "content": "done"},
    ])
    assert result["consent_refused"] is False
    assert turn_exit_code(result, kanban_worker=True) == 0


def test_real_turn_entry_wiring_keeps_this_turns_refusal_after_a_clean_history():
    history = [
        {"role": "user", "content": "read the README"},
        {"role": "assistant", "content": "done"},
    ]
    agent = _wired_agent()
    result = _turn_through_the_real_prologue(agent, history, "deploy the change", lambda: [
        _tool_call("c1"),
        _refusal_row("c1"),
        {"role": "user", "content": "[out-of-band steer] wrap up and report"},
        {"role": "assistant", "content": "done"},
    ])
    assert result["consent_refused"] is True
    assert turn_exit_code(result, kanban_worker=True) == kb.KANBAN_NEEDS_INPUT_EXIT_CODE


def _compressor_copy(messages):
    """The row-copy shape mid-turn compaction applies before it rewrites tool bodies
    (``ContextCompressor._prune_old_tool_results``: ``[m.copy() for m in messages]``;
    ``{**msg, "content": ...}`` in the dedupe/demote passes). Every row, carried ones
    included, comes back as a NEW dict with the same keys."""
    return [m.copy() for m in messages]


def test_earlier_turns_refusal_copied_by_mid_turn_compaction_does_not_book_79():
    history = [
        {"role": "user", "content": "deploy the change"},
        _tool_call("c1"),
        _refusal_row("c1"),
        {"role": "assistant", "content": "blocked at the gate"},
    ]
    agent = _wired_agent()
    result = _turn_through_the_real_prologue(agent, history, "now just read the README", lambda: [
        _tool_call("c2", "read_file"),
        make_tool_result_message("read_file", "README contents", "c2"),
        {"role": "assistant", "content": "done"},
    ], mid_turn=_compressor_copy)
    assert result["consent_refused"] is False
    assert turn_exit_code(result, kanban_worker=True) == 0


def test_this_turns_refusal_copied_by_mid_turn_compaction_still_books_79():
    history = [
        {"role": "user", "content": "read the README"},
        {"role": "assistant", "content": "done"},
    ]
    agent = _wired_agent()
    result = _turn_through_the_real_prologue(agent, history, "deploy the change", lambda: [
        _tool_call("c1"),
        _refusal_row("c1"),
        {"role": "assistant", "content": "done"},
    ], mid_turn=_compressor_copy)
    assert result["consent_refused"] is True
    assert turn_exit_code(result, kanban_worker=True) == kb.KANBAN_NEEDS_INPUT_EXIT_CODE


def test_authoritative_interruption_beats_a_same_turn_refusal():
    messages = [
        {"role": "user", "content": "deploy the change"},
        _tool_call("c1"),
        _refusal_row("c1"),
    ]
    result = _finalize(_StubAgent(), messages, history=None,
                       user_message="deploy the change", interrupted=True)
    assert turn_exit_code(result, kanban_worker=True) == 130
