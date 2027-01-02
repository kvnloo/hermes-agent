"""Regression tests for local disk-space/quota OSError classification (#91815, salvage #91835).

Verifies that ENOSPC and EDQUOT (direct, Windows winerror, or explicit __cause__-wrapped)
classify as FailoverReason.disk_space before billing/quota patterns and the generic OSError
transport catch-all, aborting without retries, credential rotation, provider fallback, or
extra session-persistence writes, while remote HTTP errors and implicit __context__ keep
their provider classifications.
"""

from __future__ import annotations

import errno
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

import pytest

from agent.auxiliary_error_policy import (
    Failure,
    benches_provider,
    fallback_label,
    ladder_accepts,
    same_provider_retry,
    stream_negotiation_reraises,
)
from agent.credential_pool import STATUS_OK, CredentialPool, PooledCredential
from agent.error_classifier import FailoverReason, classify_api_error
from agent.error_surface import LAYER_DISK, build_error_surface_from_result
from agent.fallback_notice import fallback_reason_text
from agent.turn_failure_copy import failure_cause_gloss
from persistence.core.errors import DiskFull
from run_agent import AIAgent


class _FakeProviderError(Exception):
    """Minimal provider HTTP error carrying status_code and body."""

    def __init__(self, message: str, status_code: int | None = None, body: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body or {}
        self.response = SimpleNamespace(headers={})


class TestDiskSpaceClassification:
    """Local filesystem exhaustion beats billing 'quota' patterns and OSError transport timeout."""

    @pytest.mark.parametrize(
        "error_errno,message",
        [
            (errno.ENOSPC, "No space left on device"),
            (getattr(errno, "EDQUOT", 122), "Disk quota exceeded"),
            (errno.ENOSPC, ""),
        ],
    )
    def test_enospc_and_edquot_are_non_retryable_no_rotate_no_fallback(self, error_errno, message):
        result = classify_api_error(OSError(error_errno, message))

        assert result.reason == FailoverReason.disk_space
        assert result.retryable is False
        assert result.should_rotate_credential is False
        assert result.should_fallback is False
        assert result.should_compress is False

    def test_disk_quota_oserror_message_beats_billing_patterns(self):
        result = classify_api_error(OSError("Disk quota exceeded"))

        assert result.reason == FailoverReason.disk_space
        assert result.retryable is False
        assert result.should_rotate_credential is False
        assert result.should_fallback is False

    def test_windows_disk_full_oserror_message_and_winerror_classify_as_disk_space(self):
        msg_only = classify_api_error(OSError("There is not enough space on the disk"))
        assert msg_only.reason == FailoverReason.disk_space
        assert msg_only.retryable is False

        win_err = OSError(0, "Write failed")
        win_err.winerror = 112  # ERROR_DISK_FULL
        by_code = classify_api_error(win_err)
        assert by_code.reason == FailoverReason.disk_space
        assert by_code.retryable is False

    def test_persistence_disk_full_exception_classifies_as_disk_space(self):
        result = classify_api_error(DiskFull("state.db write failed"))

        assert result.reason == FailoverReason.disk_space
        assert result.retryable is False
        assert result.should_rotate_credential is False
        assert result.should_fallback is False

    def test_explicit_cause_wrapped_enospc_classifies_as_disk_space(self):
        inner = OSError(errno.ENOSPC, "No space left on device")
        outer = RuntimeError("provider request failed")
        outer.__cause__ = inner

        result = classify_api_error(outer)

        assert result.reason == FailoverReason.disk_space
        assert result.retryable is False
        assert result.should_rotate_credential is False
        assert result.should_fallback is False

    def test_implicit_disk_context_does_not_override_provider_error(self):
        inner = OSError(errno.ENOSPC, "No space left on device")
        outer = _FakeProviderError("Internal server error", status_code=500)
        outer.__context__ = inner

        result = classify_api_error(outer)

        assert result.reason == FailoverReason.server_error
        assert result.retryable is True

    def test_remote_disk_quota_http_error_remains_provider_error(self):
        error = _FakeProviderError(
            "Disk quota exceeded",
            status_code=507,
            body={"error": {"message": "Disk quota exceeded"}},
        )

        result = classify_api_error(error)

        assert result.reason == FailoverReason.server_error
        assert result.retryable is True

        urllib_error = HTTPError(
            "https://api.example.invalid/v1/chat/completions",
            507,
            "Disk quota exceeded",
            hdrs={},  # type: ignore[arg-type]
            fp=None,
        )
        urllib_result = classify_api_error(urllib_error)
        assert urllib_result.reason != FailoverReason.disk_space

    def test_plain_runtime_disk_message_stays_unknown(self):
        result = classify_api_error(RuntimeError("No space left on device"))

        assert result.reason == FailoverReason.unknown
        assert result.retryable is True

    def test_network_oserror_remains_retryable_timeout(self):
        result = classify_api_error(ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"))

        assert result.reason == FailoverReason.timeout
        assert result.retryable is True


class TestDiskSpaceDownstreamContracts:
    """Error surface, auxiliary policy, fallback notice, and real AIAgent turn loop."""

    def test_error_surface_and_auxiliary_policy_treat_disk_space_as_terminal_local_disk(self):
        verdict = classify_api_error(OSError(errno.ENOSPC, ""))
        surface = build_error_surface_from_result(
            {"failed": True, "error": "[Errno 28]", "failure_reason": verdict.reason.value, "failure_retryable": False},
            provider="openai",
            model="gpt-4o",
        )

        assert surface is not None
        assert surface["layer"] == LAYER_DISK
        assert surface["retryable"] is False
        assert same_provider_retry(verdict) is False
        assert benches_provider(verdict) is False
        assert fallback_label(Failure(OSError(errno.ENOSPC, ""), verdict)) is None
        assert ladder_accepts(Failure(OSError(errno.ENOSPC, ""), verdict)) is False
        assert stream_negotiation_reraises(verdict) is True
        assert "disk" in fallback_reason_text(FailoverReason.disk_space).lower()
        assert "storage" in (failure_cause_gloss(FailoverReason.disk_space.value) or "").lower()

    @pytest.mark.parametrize(
        "exc",
        [
            OSError(errno.ENOSPC, "No space left on device"),
            OSError(getattr(errno, "EDQUOT", 122), "Disk quota exceeded"),
        ],
    )
    def test_turn_loop_aborts_once_without_retry_rotation_fallback_or_persist(self, tmp_path, monkeypatch, exc):
        home = tmp_path / "hermes-home"
        home.mkdir()
        monkeypatch.setenv("HERMES_HOME", str(home))

        agent = AIAgent(
            base_url="https://api.example.invalid/v1",
            api_key="test-key",
            provider="openai",
            model="gpt-4o",
            max_iterations=3,
            quiet_mode=True,
            save_trajectories=False,
            skip_context_files=True,
            skip_memory=True,
            enabled_toolsets=[],
        )
        api_invoked = False
        persist_after_api = 0

        def _raise_disk_error(*_args, **_kwargs):
            nonlocal api_invoked
            api_invoked = True
            raise exc

        def _record_persist(*_args, **_kwargs):
            nonlocal persist_after_api
            if api_invoked:
                persist_after_api += 1

        agent.client = MagicMock()
        agent.client.chat.completions.create.side_effect = _raise_disk_error
        agent._fallback_chain = [{"provider": "anthropic", "model": "claude-sonnet-4-20250514"}]

        entries = [
            PooledCredential(
                provider="openai",
                id=cid,
                label=f"key-{cid}",
                auth_type="api_key",
                priority=idx,
                source="manual",
                access_token=f"sk-test-{cid}",
                last_status=STATUS_OK,
            )
            for idx, cid in enumerate(("k1", "k2"))
        ]
        pool = CredentialPool("openai", entries)
        agent._credential_pool = pool

        with (
            patch("agent.retry_utils.jittered_backoff", return_value=0.0),
            patch("agent.retry_utils.adaptive_rate_limit_backoff", return_value=(0.0, "test")),
            patch.object(agent, "_swap_credential", return_value=True) as swap_credential,
            patch.object(agent, "_try_recover_primary_transport", return_value=False),
            patch.object(agent, "_persist_session", side_effect=_record_persist),
            patch.object(agent, "_dump_api_request_debug") as dump_debug,
            patch.object(agent, "_save_trajectory"),
            patch.object(agent, "_cleanup_task_resources"),
            patch.object(agent, "_try_activate_fallback") as activate_fallback,
        ):
            result = agent.run_conversation("hello", conversation_history=[])

        assert agent.client.chat.completions.create.call_count == 1
        swap_credential.assert_not_called()
        activate_fallback.assert_not_called()
        assert [entry.last_status for entry in entries] == [STATUS_OK, STATUS_OK]
        assert persist_after_api == 0
        dump_debug.assert_not_called()
        assert result["failed"] is True
        assert result["completed"] is False
        assert result["failure_reason"] == "disk_space"
        assert result["failure_retryable"] is False
        assert "local storage" in result["final_response"].lower()
        assert "free disk space" in result["final_response"].lower()
