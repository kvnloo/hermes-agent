"""#156481 follow-up: the Desktop 429 refresh must not swap a managed worker's per-turn chain
for the worker's frozen creation-time snapshot."""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.error_classifier import FailoverReason, classify_api_error
from agent.turn_recovery import route_classified_error
from agent.turn_retry_state import TurnRetryState

from tests.agent.test_desktop_midturn_fallback import _RateLimitError, _agent, _desktop

NEWER = [{"provider": "deepseek", "model": "deepseek-chat"}]


def _route(agent, error, classified):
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
def test_worker_429_keeps_per_turn_chain_over_frozen_snapshot(snapshot_chain):
    snapshot = {} if snapshot_chain is None else {"fallback_providers": snapshot_chain}
    agent, error = _agent(), _RateLimitError()
    agent._fallback_chain = list(NEWER)
    agent._fallback_model = NEWER[0]
    classified = classify_api_error(error, provider=agent.provider, model=agent.model)
    assert classified.reason == FailoverReason.rate_limit
    with _desktop(), patch("agent.safe_worker_policy.worker_config_snapshot", return_value=snapshot):
        _route(agent, error, classified)
    assert agent._fallback_chain == NEWER


def test_ordinary_gui_policy_is_not_a_managed_worker_on_this_base():
    """Context for the RED above: an ordinary Desktop policy is refused as a managed worker."""
    from gateway.session_managed_worker import policy_if_managed
    from gateway.session_policy import SURFACES, LocalSessionPolicy

    policy = LocalSessionPolicy(
        source="gui", platform=SURFACES["gui"], cwd="/tmp", model=None, toolsets=(),
        config_json=json.dumps({"gateway": {"managed_workers": True}}),
        request_json=json.dumps({"provider": "custom", "base_url": "http://127.0.0.1:9/v1"}),
        terminal_json="{}",
    )
    with pytest.raises(Exception, match="unsupported_managed_policy"):
        policy_if_managed(policy)
