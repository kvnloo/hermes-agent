"""Pre-turn disk-critical admission gate on TurnFacadeMixin.run_conversation (issues #158790, #176805).

Before: starting a standalone/direct turn when the volume holding HERMES_HOME or the temp root is
critically low proceeded straight into turn-lease acquisition and LLM calls, failing only at
downstream writes.
"""

from __future__ import annotations

import errno
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.turn_facade import TurnFacadeMixin
from storage_errors import is_disk_full_error

pytestmark = pytest.mark.real_disk_guard


class _MinimalTurnAgent(TurnFacadeMixin):
    def __init__(self) -> None:
        self.session_id = "disk-guard-test"
        self.platform = "cli"
        self.model = "test-model"
        self._parent_session_id = ""
        self._session_db = None


def _write_config(home: Path, body: str) -> None:
    (home / "config.yaml").write_text(body, encoding="utf-8")


def _unreachable_free_mb(path: Path) -> int:
    return (shutil.disk_usage(path).free // (1024 * 1024)) + 1024


def test_run_conversation_fails_closed_when_hermes_home_below_configured_mb_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    _write_config(home, f"runtime:\n  disk_critical_free_mb: {_unreachable_free_mb(home)}\n")

    lease_reached = []
    monkeypatch.setattr(
        "agent.turn_facade_lease.admit_durable_turn_lease",
        lambda *a, **k: (
            lease_reached.append(True),
            SimpleNamespace(early_result={"final_response": "reached", "messages": []}, input_already_stored=False),
        )[1],
    )

    agent = _MinimalTurnAgent()
    with pytest.raises(OSError) as exc_info:
        agent.run_conversation("hello")

    assert exc_info.value.errno == errno.ENOSPC
    assert is_disk_full_error(exc_info.value)
    assert "worktree prune --emergency" in str(exc_info.value)
    assert lease_reached == []


def test_run_conversation_fails_closed_when_used_percent_exceeds_configured_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    # Any real mounted volume has > 0.01% used; setting limit to 0.01 triggers against the real mount.
    _write_config(
        home,
        "runtime:\n  disk_critical_free_mb: 0\n  disk_critical_used_percent: 0.01\n",
    )

    lease_reached = []
    monkeypatch.setattr(
        "agent.turn_facade_lease.admit_durable_turn_lease",
        lambda *a, **k: (
            lease_reached.append(True),
            SimpleNamespace(early_result={"final_response": "reached", "messages": []}, input_already_stored=False),
        )[1],
    )

    agent = _MinimalTurnAgent()
    with pytest.raises(OSError) as exc_info:
        agent.run_conversation("hello")

    assert exc_info.value.errno == errno.ENOSPC
    assert lease_reached == []


def test_run_conversation_proceeds_when_gate_disabled_in_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    _write_config(
        home,
        "runtime:\n  disk_critical_free_mb: 0\n  disk_critical_used_percent: null\n",
    )

    monkeypatch.setattr(
        "agent.turn_facade_lease.admit_durable_turn_lease",
        lambda *a, **k: SimpleNamespace(
            early_result={"final_response": "admitted", "messages": []},
            input_already_stored=False,
        ),
    )

    agent = _MinimalTurnAgent()
    result = agent.run_conversation("hello")
    assert result["final_response"] == "admitted"
