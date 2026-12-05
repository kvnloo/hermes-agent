"""Behaviour of the combined pre_llm_call context budget.

Each hook is already capped on its own (``max_chars``). These tests pin the
turn-level contract: everything the hooks inject *together* stays under
``max_total_chars``, nothing is silently dropped (overflow is saved to disk
and pointed at), and under-budget turns are byte-for-byte unchanged.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from tools import hook_output_spill as hos


@pytest.fixture
def cfg(tmp_path):
    return {
        "enabled": True,
        "max_chars": 10_000,
        "max_total_chars": 300,
        "preview_head": 20,
        "preview_tail": 20,
        "directory": str(tmp_path),
    }


def _saved_text(tmp_path: Path) -> str:
    return "".join(p.read_text() for p in tmp_path.rglob("*.txt"))


def test_under_budget_context_is_joined_unchanged(cfg):
    results = [{"context": "alpha"}, None, "beta", {"context": ""}, {"other": 1}]

    assert hos.compose_hook_context(results, session_id="s", config=cfg) == "alpha\n\nbeta"


def test_no_results_inject_nothing(cfg):
    assert hos.compose_hook_context([None, {}, "  "], session_id="s", config=cfg) == ""


def test_combined_context_never_exceeds_total_budget(cfg, tmp_path):
    results = [{"context": f"hook{i} " + "x" * 120} for i in range(6)]

    out = hos.compose_hook_context(results, session_id="s", config=cfg)

    assert len(out) <= cfg["max_total_chars"]


def test_overflow_is_saved_not_dropped(cfg, tmp_path):
    results = [{"context": f"hook{i} " + "x" * 120} for i in range(6)]

    out = hos.compose_hook_context(results, session_id="s", config=cfg)

    saved = _saved_text(tmp_path)
    for i in range(6):
        assert f"hook{i} " in out or f"hook{i} " in saved
    assert str(tmp_path) in out  # model is told where the rest went


def test_small_later_hook_survives_a_big_earlier_one(cfg):
    results = [{"context": "BIG " + "y" * 400}, {"context": "small-but-important"}]

    out = hos.compose_hook_context(results, session_id="s", config=cfg)

    assert "small-but-important" in out
    assert len(out) <= cfg["max_total_chars"]


def test_default_total_budget_is_tighter_than_per_hook_cap():
    with patch("hermes_cli.config.load_config", return_value={}):
        resolved = hos.get_spill_config()

    assert 0 < resolved["max_total_chars"] < resolved["max_chars"]


def test_total_budget_is_configurable():
    conf = {"hooks": {"output_spill": {"max_total_chars": 5000}}}
    with patch("hermes_cli.config.load_config", return_value=conf):
        assert hos.get_spill_config()["max_total_chars"] == 5000


def test_disabled_spill_leaves_context_alone(cfg):
    cfg["enabled"] = False
    results = [{"context": "z" * 1000}]

    assert hos.compose_hook_context(results, session_id="s", config=cfg) == "z" * 1000


def test_spill_write_failure_still_bounded(cfg):
    cfg["directory"] = "/dev/null/cannot-exist"
    results = [{"context": "q" * 1000}, {"context": "keep"}]

    out = hos.compose_hook_context(results, session_id="s", config=cfg)

    assert len(out) <= cfg["max_total_chars"]
    assert "keep" in out


def test_internal_error_keeps_context_bounded_not_lost(cfg):
    # A broken spill dir resolver must neither drop every hook's context
    # (the turn still needs it) nor let it through uncapped.
    results = [{"context": "keep-me " + "x" * 50}, {"context": "y" * 5000}]
    with patch.object(hos, "_resolve_spill_dir", side_effect=RuntimeError("boom")):
        out = hos.compose_hook_context(results, session_id="s", config=cfg)

    assert out.startswith("keep-me")
    assert len(out) <= cfg["max_total_chars"]
