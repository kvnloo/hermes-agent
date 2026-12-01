"""Shared fixture: turn the evd bridge on against a throwaway config and state dir."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from hermes_cli import evd_bridge

EVD_ROOT = Path(os.environ.get("HERMES_EVD_TEST_ROOT") or Path.home() / "workspace/repos/hermes-evd")


def reset_bridge() -> None:
    evd_bridge._cfg_cache.clear()
    evd_bridge._held_disk.clear()
    evd_bridge._admission = None
    evd_bridge._gate_down_logged = False


@pytest.fixture
def evd_on(tmp_path, monkeypatch):
    """Returns ``(cfg, write_cfg)``; ``write_cfg(**changes)`` rewrites the config file."""
    if not (EVD_ROOT / "evd" / "breaker.py").is_file():
        pytest.skip(f"hermes-evd repo not found at {EVD_ROOT}")
    state = tmp_path / "evd-state"
    cfg = {
        "events_dir": str(state / "events"),
        "approvals_dir": str(state / "approvals"),
        "state_dir": str(state),
        "agent_writable_roots": [],
        "vol": str(tmp_path),
    }
    os.makedirs(cfg["events_dir"])
    path = tmp_path / "evd-config.json"

    def write_cfg(**changes):
        cfg.update(changes)
        path.write_text(json.dumps(cfg))
        # mtime granularity: force a fresh read
        evd_bridge._cfg_cache.clear()
        return cfg

    write_cfg()
    monkeypatch.setenv("HERMES_EVD", "1")
    monkeypatch.setenv("HERMES_EVD_CONFIG", str(path))
    monkeypatch.setenv("HERMES_EVD_ROOT", str(EVD_ROOT))
    reset_bridge()
    yield cfg, write_cfg
    reset_bridge()


class FakeVfs:
    """statvfs stand-in: ``pct`` percent of 1000 blocks free."""

    def __init__(self, pct: float):
        self.pct = pct

    def __call__(self, _path):
        class S:
            f_blocks = 1000
            f_frsize = 4096
            f_bavail = int(self.pct * 10)
        return S()
