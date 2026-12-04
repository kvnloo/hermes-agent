"""1M-window defaults: unset threshold_tokens / proactive_prune_tokens get
absolute defaults on windows >= 512K; smaller windows and explicit values are untouched."""

from unittest.mock import patch

import pytest

from agent.context_compressor import ContextCompressor


_WINDOW = {"n": 0}


@pytest.fixture(autouse=True)
def _window():
    # The window resolves lazily, so the patch must outlive construction.
    with patch(
        "agent.context_compressor.get_model_context_length",
        side_effect=lambda *a, **k: _WINDOW["n"],
    ):
        yield


def _cc(window, **kw):
    _WINDOW["n"] = window
    return ContextCompressor(model="test", quiet_mode=True, threshold_percent=0.50, **kw)


def test_1m_window_defaults_apply():
    cc = _cc(1_000_000, proactive_prune_tokens=None)
    assert cc.threshold_tokens == 140_000
    assert cc._effective_proactive_prune_tokens() == 80_000


def test_small_window_unchanged():
    cc = _cc(200_000, proactive_prune_tokens=None)
    assert cc.threshold_tokens == 150_000  # 0.75 floor, no absolute default
    assert cc._effective_proactive_prune_tokens() == 0


def test_explicit_values_win_on_1m_window():
    cc = _cc(1_000_000, threshold_tokens_cap=300_000, proactive_prune_tokens=0)
    assert cc.threshold_tokens == 300_000
    assert cc._effective_proactive_prune_tokens() == 0
    cc = _cc(1_000_000, proactive_prune_tokens=48_000)
    assert cc._effective_proactive_prune_tokens() == 48_000


def test_prune_auto_default_triggers_only_above_80k():
    cc = _cc(1_000_000, proactive_prune_tokens=None)
    msgs = [{"role": "user", "content": "x"}]
    assert cc.prune_tool_results_only(msgs, current_tokens=79_999) == (msgs, 0)
