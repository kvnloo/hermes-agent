"""Which 400s count as rate limiting. Regression for #166986."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent.error_classifier import FailoverReason, classify_api_error


class _BadRequest(Exception):
    def __init__(self, body, headers=None):
        super().__init__(f"Error code: 400 - {body}")
        self.status_code = 400
        self.body = body
        if headers:
            self.response = SimpleNamespace(headers=headers)


def test_400_generic_rejection_with_inner_rate_limit_code_is_not_rate_limit():
    """An inner ``code: rate_limit_exceeded`` beside a generic "Request rejected" is a
    client error, not throttling: no rotation, no replay of the same 400."""
    body = {"error": {"message": "Request rejected", "type": "server_error", "code": "rate_limit_exceeded"}}
    result = classify_api_error(_BadRequest(body), provider="custom")
    assert result.reason != FailoverReason.rate_limit
    assert result.retryable is False


def test_400_inner_rate_limit_code_with_retry_after_header_stays_rate_limit():
    body = {"error": {"message": "Request rejected", "code": "rate_limit_exceeded"}}
    result = classify_api_error(_BadRequest(body, {"retry-after": "30"}), provider="custom")
    assert result.reason == FailoverReason.rate_limit


@pytest.mark.parametrize("raw", ['{"error":{"message":"Rate limit exceeded"}}', "Too many requests"])
def test_400_openrouter_wrapped_upstream_rate_limit_stays_rate_limit(raw):
    """OpenRouter states the upstream's throttling in ``metadata.raw``, not in ``message``."""
    body = {"error": {"message": "Provider returned error", "code": 400,
                      "metadata": {"raw": raw, "provider_name": "Upstream"}}}
    result = classify_api_error(_BadRequest(body), provider="openrouter")
    assert result.reason == FailoverReason.rate_limit
