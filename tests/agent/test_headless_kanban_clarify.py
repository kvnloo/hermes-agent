"""A dispatcher-owned kanban worker has nobody to answer ``clarify`` (H3 census: 17 headless calls, p50 914 s
each, 4.4 h of wall). ``kanban.worker_clarify: false`` drops it for those sessions only; the default keeps it."""
from dataclasses import replace

import pytest


def _policy(tmp_path, source):
    from gateway.session_policy import build_policy

    policy = build_policy({"source": "cli", "cwd": str(tmp_path), "model": "m"}, {})
    return replace(policy, source=source) if source != "cli" else policy


def _names(policy, config):
    from gateway.session_local_inventory import _policy_tools
    from gateway.session_policy import policy_scope

    with policy_scope(policy):
        return {t["function"]["name"] for t in _policy_tools(policy, config)[1]}


OPT_IN = {"kanban": {"worker_clarify": False}}


@pytest.fixture(autouse=True)
def _interactive(monkeypatch):
    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)


def test_opted_in_kanban_worker_is_not_offered_clarify(tmp_path):
    assert "clarify" not in _names(_policy(tmp_path, "kanban"), OPT_IN)


def test_default_kanban_worker_keeps_clarify(tmp_path):
    """Default Hermes behaviour is unchanged unless opted in."""
    assert "clarify" in _names(_policy(tmp_path, "kanban"), {})
    assert "clarify" in _names(_policy(tmp_path, "kanban"), {"kanban": {"worker_clarify": True}})


def test_opt_in_leaves_interactive_sessions_alone(tmp_path):
    assert "clarify" in _names(_policy(tmp_path, "cli"), OPT_IN)


def test_rule_reads_the_frozen_policy_for_the_agent_build(tmp_path):
    """The agent's own tool build (agent_init._load_tools) asks the turn's frozen policy, and caches the answer."""
    import json

    from agent.oneshot_footprint import agent_is_headless, is_headless_kanban_session
    from gateway.session_policy import policy_scope

    kanban = _policy(tmp_path, "kanban")
    opted = replace(kanban, config_json=json.dumps({**json.loads(kanban.config_json), **OPT_IN}))
    with policy_scope(opted):
        assert is_headless_kanban_session()
        agent = type("A", (), {})()
        assert agent_is_headless(agent)
    assert agent_is_headless(agent)  # frozen: outside the scope it still answers the same
    with policy_scope(kanban):
        assert not is_headless_kanban_session()
    assert not is_headless_kanban_session()  # no policy: standalone / messaging turn


def test_session_disabled_toolsets_headless_flag():
    from toolsets import session_disabled_toolsets

    assert "clarify" in (session_disabled_toolsets(None, "cli", headless=True) or [])
    assert "clarify" not in (session_disabled_toolsets(None, "cli") or [])
    both = session_disabled_toolsets(["clarify"], "cli", oneshot=True, headless=True)
    assert both.count("clarify") == 1
