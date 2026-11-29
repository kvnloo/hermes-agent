"""#156481 follow-up: the Desktop 429 refresh must not swap a managed worker's per-turn chain
for the worker's frozen creation-time snapshot, and a worker keeps the no-wait early end."""
import json
import os
from unittest.mock import patch

import pytest

from agent import safe_worker_policy
from agent.error_classifier import FailoverReason, classify_api_error
from agent.turn_api_error import settle_unrecovered_error
from agent.turn_retry_state import TurnRetryState

from tests.agent.test_desktop_midturn_fallback import _RateLimitError, _agent, _desktop

NEWER = [{"provider": "deepseek", "model": "deepseek-chat"}]


def _bind_snapshot(monkeypatch, snapshot):
    """Bind a worker snapshot the way the bootstrap does, through the real accessor."""
    policy = safe_worker_policy._SafeWorkerPolicy(os.getpid(), False, False, json.dumps(snapshot))
    monkeypatch.setattr(safe_worker_policy, "_policy", policy)
    assert safe_worker_policy.worker_config_snapshot() == snapshot


def _route(agent, error, classified):
    from types import SimpleNamespace

    from agent.turn_recovery import route_classified_error

    with patch(
        "agent.conversation_loop._ra",
        return_value=SimpleNamespace(_pool_may_recover_from_rate_limit=lambda pool: False),
    ), patch("agent.conversation_loop._arm_fallback_restart", lambda a, m, s, r: s):
        return route_classified_error(
            agent, error, classified, TurnRetryState(), error_msg=str(error).lower(), error_context={},
            recovered_with_pool=False, base_url=agent.base_url, model=agent.model,
            messages=[], api_messages=[], system_message=None, active_system_prompt=None,
            conversation_history=None, retry_count=1, max_retries=3, compression_attempts=0,
            max_compression_attempts=3, api_call_count=1, effective_task_id=None,
        )


@pytest.mark.parametrize("snapshot_chain", [
    None,  # no fallback at creation
    [{"provider": "openrouter", "model": "older/free"}],  # a different, older fallback
])
def test_worker_429_tries_per_turn_chain_not_frozen_snapshot(monkeypatch, snapshot_chain):
    _bind_snapshot(monkeypatch, {} if snapshot_chain is None else {"fallback_providers": snapshot_chain})
    agent, error = _agent(), _RateLimitError()
    agent._fallback_chain = list(NEWER)
    agent._fallback_model = NEWER[0]
    tried = []
    agent._try_activate_fallback = lambda **kw: tried.append(list(agent._fallback_chain)) or bool(agent._fallback_chain)
    classified = classify_api_error(error, provider=agent.provider, model=agent.model)
    assert classified.reason == FailoverReason.rate_limit
    with _desktop():
        verdict = _route(agent, error, classified)
    assert verdict.action == "break"
    assert tried == [NEWER]
    assert agent._fallback_chain == NEWER


def test_worker_429_without_fallback_still_ends_without_wait(monkeypatch):
    """The guard covers the refresh only: a worker with no usable fallback keeps d42f149's early end."""
    _bind_snapshot(monkeypatch, {})
    agent, error = _agent(), _RateLimitError()
    classified = classify_api_error(error, provider=agent.provider, model=agent.model)
    with _desktop(), patch(
        "agent.turn_api_error.interruptible_backoff_sleep",
        side_effect=AssertionError("unusable fallback must not back off"),
    ), patch("agent.turn_api_error.max_retries_exhausted_result", return_value={"failed": True}):
        verdict = settle_unrecovered_error(
            agent, api_error=error, classified=classified, _retry=TurnRetryState(),
            status_code=429, error_msg=str(error).lower(), error_context={},
            is_context_length_error=False, is_rate_limited=True, _is_zai_coding_overload=False,
            _provider=agent.provider, _base=agent.base_url, _model=agent.model,
            messages=[], api_messages=[], api_kwargs=None, active_system_prompt=None,
            conversation_history=None, approx_tokens=0, retry_count=1, max_retries=3,
            compression_attempts=0, api_call_count=1,
        )
    assert verdict.action == "return"
    assert verdict.result == {"failed": True}
