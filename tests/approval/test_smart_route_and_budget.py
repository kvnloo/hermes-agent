"""Smart approval verdict: enough tokens for the word, and a paid lane unless the operator pinned one."""
from unittest.mock import MagicMock, patch

from approval import smart


def _resp(text):
    r = MagicMock()
    r.choices = [MagicMock()]
    r.choices[0].message.content = text
    return r


def test_default_route_is_paid_and_budget_fits_verdict():
    with patch("agent.auxiliary_task_config._get_auxiliary_task_config", return_value={"provider": "auto"}), \
         patch("agent.auxiliary_client.call_llm", return_value=_resp("APPROVE")) as call:
        assert smart._smart_approve("python3 -c 'print(1)'", "script execution via -c flag") == "approve"
    kw = call.call_args.kwargs
    assert kw["max_tokens"] >= 256
    assert kw["provider"] == "claude-subscription-directsdk-experimental"


def test_operator_pinned_route_is_kept():
    cfg = {"provider": "custom", "model": "x", "base_url": "http://h/v1"}
    with patch("agent.auxiliary_task_config._get_auxiliary_task_config", return_value=cfg):
        assert smart._verdict_route() == {}
