"""The interrupted-response checkpoint must not duplicate or balloon context.

``_apply_active_turn_redirect`` tells the model its reply was cut off. That
context rides on every later API call (it is persisted in the correction's
``api_content`` sidecar), so it must carry the visible draft at most once and
stay bounded no matter how long the interrupted draft was.
"""

from __future__ import annotations

from agent.conversation_loop import _apply_active_turn_redirect
from agent.turn_context import substitute_api_content
from tests.run_agent.test_steer import _bare_agent


def _wire(messages):
    out = []
    for m in messages:
        api = dict(m)
        substitute_api_content(api)
        out.append(str(api.get("content") or ""))
    return "\n".join(out)


def _tool_tail():
    return [
        {"role": "user", "content": "start"},
        {"role": "assistant", "tool_calls": [{"id": "a"}]},
        {"role": "tool", "content": "out", "tool_call_id": "a"},
    ]


def test_visible_draft_reaches_the_model_exactly_once():
    agent = _bare_agent()
    agent._current_streamed_assistant_text = "DRAFT-SENTINEL partial answer"
    messages = _tool_tail()

    _apply_active_turn_redirect(agent, messages, "New direction.")

    assert _wire(messages).count("DRAFT-SENTINEL") == 1
    assert "[This response was interrupted by a user correction.]" in messages[-1]["api_content"]


def test_checkpoint_bytes_are_bounded_for_long_drafts():
    agent = _bare_agent()
    long_draft = "word " * 2000 + "LAST-WORDS"
    agent._current_streamed_assistant_text = long_draft
    messages = [
        {"role": "user", "content": "start"},
        {"role": "assistant", "content": "committed"},
    ]

    _apply_active_turn_redirect(agent, messages, "Stop.")

    sidecar = messages[-1]["api_content"]
    injected = len(sidecar) - len(messages[-1]["content"])
    assert injected <= 600
    assert "LAST-WORDS" in sidecar  # the cut-off point is what matters
    assert sidecar.endswith("Stop.")


def test_bound_is_in_bytes_for_multibyte_drafts():
    # A real tek draft of box-drawing art (3 bytes per char) injected 708 B
    # under a 400-char bound; the rot budget is counted in UTF-8 bytes.
    agent = _bare_agent()
    agent._current_streamed_assistant_text = "─" * 3000 + " é LAST"
    messages = [
        {"role": "user", "content": "start"},
        {"role": "assistant", "content": "committed"},
    ]

    _apply_active_turn_redirect(agent, messages, "Stop.")

    sidecar = messages[-1]["api_content"]
    injected = len(sidecar.encode()) - len(messages[-1]["content"].encode())
    assert injected <= 600
    assert "é LAST" in sidecar
    sidecar.encode("utf-8")  # never split a code point
