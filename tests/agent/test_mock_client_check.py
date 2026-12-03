"""The test-double checks in the stream decision and client lifecycle never load
``unittest.mock`` into a production process, and a ``Mock`` client still opts out."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from agent.client_lifecycle import ClientLifecycleMixin
from agent.turn_api_call import _should_stream

REPO_ROOT = Path(__file__).resolve().parents[2]

# Runs in a fresh interpreter: this pytest process has already imported unittest.mock.
_PROBE = """
import sys
from types import SimpleNamespace
from agent.client_lifecycle import ClientLifecycleMixin
from agent.turn_api_call import _should_stream
assert "unittest.mock" not in sys.modules, "importing the modules must not load unittest.mock"
agent = SimpleNamespace(provider="openrouter", base_url="https://openrouter.ai/api/v1",
                        client=object(), _has_stream_consumers=lambda: False)
sentinel = object()
owner = SimpleNamespace(provider="moa", _ensure_primary_openai_client=lambda reason: sentinel)
print(_should_stream(agent),
      ClientLifecycleMixin._is_openai_client_closed(SimpleNamespace(is_closed=False)),
      ClientLifecycleMixin._create_request_openai_client(owner, reason="probe") is sentinel,
      "unittest.mock" in sys.modules)
"""


def _agent(client):
    return SimpleNamespace(provider="openrouter", base_url="https://openrouter.ai/api/v1",
                           client=client, _has_stream_consumers=lambda: False)


def test_real_client_paths_do_not_import_unittest_mock(tmp_path):
    env = {**os.environ, "HERMES_HOME": str(tmp_path), "PYTHONPATH": str(REPO_ROOT)}
    out = subprocess.run([sys.executable, "-c", _PROBE], cwd=REPO_ROOT, env=env,
                         capture_output=True, text=True, timeout=120, check=False)
    assert out.returncode == 0, out.stderr
    assert out.stdout.split() == ["True", "False", "True", "False"]


def test_mock_client_still_opts_out_of_streaming():
    assert _should_stream(_agent(Mock())) is False
    assert _should_stream(_agent(object())) is True


def test_mock_client_is_never_reported_closed():
    assert ClientLifecycleMixin._is_openai_client_closed(Mock(is_closed=True)) is False
    assert ClientLifecycleMixin._is_openai_client_closed(SimpleNamespace(is_closed=True)) is True


def test_mock_primary_client_is_used_for_the_request():
    primary = Mock()
    owner = SimpleNamespace(provider="openrouter", _ensure_primary_openai_client=lambda reason: primary)
    assert ClientLifecycleMixin._create_request_openai_client(owner, reason="test") is primary
