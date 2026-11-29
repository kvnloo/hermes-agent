"""A 429 whose declared reset outlasts the retry cap must not spend capped waits on the primary.

Field shape: a subscription provider answers 429 with ``Retry-After`` ~12,000 s (a multi-hour
window) and a fallback on a different provider is configured. Every same-provider retry is capped
at ``RETRY_AFTER_CAP_S`` (600 s), so each retry lands inside the same closed window. The configured
fallback should be tried first, with no backoff wait spent on the primary.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from run_agent import AIAgent

PRIMARY = "glm-5.1"
FALLBACK = "fallback-model"


def _make_agent(fb_chain):
    with (
        patch("model_tools.get_tool_definitions", return_value=[]),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()),
    ):
        agent = AIAgent(
            api_key="primary-key-abcdef12",
            base_url="https://open.bigmodel.cn/api/coding/paas/v4",
            provider="zai",
            model=PRIMARY,
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
            fallback_model=fb_chain,
        )
        agent.client = MagicMock()
        return agent


def _mock_response(content: str):
    msg = SimpleNamespace(content=content, tool_calls=None)
    choice = SimpleNamespace(message=msg, finish_reason="stop")
    return SimpleNamespace(choices=[choice], model="fallback/model", usage=None)


class LongWindowRateLimit(Exception):
    status_code = 429

    def __init__(self, retry_after: str, *, in_body: bool = False):
        super().__init__("Error code: 429 - rate limit exceeded")
        error = {"message": "rate limit exceeded"}
        if in_body:
            error["retry_after"] = retry_after
            self.response = SimpleNamespace(headers={})
        else:
            self.response = SimpleNamespace(headers={"retry-after": retry_after})
        self.body = {"error": error}


def _run(retry_after: str, *, in_body: bool = False, with_fallback: bool = True):
    fb_chain = [{
        "provider": "openrouter",
        "model": FALLBACK,
        "base_url": "https://openrouter.ai/api/v1",
    }] if with_fallback else None
    agent = _make_agent(fb_chain)
    agent._api_max_retries = 3
    calls, waits = [], []

    def fake_api_call(api_kwargs):
        calls.append(agent.model)
        if agent.model == PRIMARY:
            raise LongWindowRateLimit(retry_after, in_body=in_body)
        return _mock_response("answered on fallback")

    def record_wait(agent_, wait_time, *a, **k):
        waits.append(wait_time)
        return None

    fb_client = MagicMock()
    fb_client.api_key = "fallback-key-abcdef12"
    fb_client.base_url = "https://openrouter.ai/api/v1"
    fb_client._custom_headers = None
    fb_client.default_headers = None

    with (
        patch.object(agent, "_interruptible_api_call", side_effect=fake_api_call),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
        patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()),
        patch("agent.agent_runtime_helpers.time.sleep"),
        patch("agent.turn_api_error.interruptible_backoff_sleep", side_effect=record_wait),
        patch("agent.auxiliary_client.resolve_provider_client", return_value=(fb_client, FALLBACK)),
        patch("hermes_cli.model_normalize.normalize_model_for_provider", side_effect=lambda m, p: m),
        patch("agent.model_metadata.get_model_context_length", return_value=200000),
    ):
        result = agent.run_conversation("hello")
    return result, calls, waits


def test_declared_reset_beyond_cap_falls_back_without_waiting():
    result, calls, waits = _run("12007")
    assert result["completed"] is True
    assert waits == [], f"capped waits spent inside a closed window: {waits}"
    assert calls == [PRIMARY, FALLBACK]


def test_declared_reset_just_beyond_cap_falls_back_without_waiting():
    result, calls, waits = _run("601")
    assert result["completed"] is True
    assert waits == []
    assert calls == [PRIMARY, FALLBACK]


def test_body_retry_after_beyond_cap_falls_back_without_waiting():
    """The body ``retry_after`` field is read by the same helper that sizes the wait."""
    result, calls, waits = _run("12007", in_body=True)
    assert result["completed"] is True
    assert waits == []
    assert calls == [PRIMARY, FALLBACK]


def test_declared_reset_at_the_cap_keeps_the_retry_window():
    """Boundary control: a reset equal to the cap is still reachable by a capped retry."""
    result, calls, waits = _run("600")
    assert result["completed"] is True
    assert waits == [600.0, 600.0, 600.0]
    assert calls == [PRIMARY] * 4 + [FALLBACK]


def test_short_declared_reset_still_retries_the_primary_first():
    """Control: a reset inside the cap keeps the PR's retry-before-fallback window."""
    result, calls, waits = _run("5")
    assert result["completed"] is True
    assert waits == [5.0, 5.0, 5.0]
    assert calls == [PRIMARY] * 4 + [FALLBACK]


def test_long_declared_reset_without_a_fallback_keeps_normal_retries():
    """No chain to move to: the add-on changes nothing, normal capped retries run."""
    result, calls, waits = _run("12007", with_fallback=False)
    assert calls and all(c == PRIMARY for c in calls)
    assert len(waits) == len(calls) - 1 and all(w == 600.0 for w in waits)
    assert result["completed"] is not True
