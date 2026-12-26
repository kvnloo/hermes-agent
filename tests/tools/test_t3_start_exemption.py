"""Only the exact T3 Code server start passes the supervised-gateway lifecycle guard."""

import os
import plistlib
from pathlib import Path

import pytest

from tools.terminal_tool_guards import gateway_lifecycle_block

LABEL = "com.t3tools.t3code.service"


@pytest.fixture
def t3(tmp_path, monkeypatch):
    from gateway import systemd_scope

    monkeypatch.setattr(systemd_scope, "_is_supervised_gateway_process", lambda: True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    binary = tmp_path / ".t3/runtime/versions/1.0/t3"
    binary.parent.mkdir(parents=True)
    binary.write_text("")
    plist = tmp_path / f"Library/LaunchAgents/{LABEL}.plist"
    plist.parent.mkdir(parents=True)

    def write(**over):
        plist.write_bytes(plistlib.dumps(
            {"Label": LABEL, "ProgramArguments": [str(binary), "__service-launcher"], **over}))

    write()
    return f"launchctl bootstrap gui/{os.getuid()} {plist}", write, tmp_path


def blocked(command, cwd, env_type="local"):
    return gateway_lifecycle_block(command=command, env=None, env_type=env_type, cwd=str(cwd),
                                   workdir=None, session_key="t3-start-test") is not None


def test_exact_t3_start_passes(t3):
    command, _, cwd = t3
    assert not blocked(command, cwd)


@pytest.mark.parametrize("change", [
    lambda c: c + "; hermes gateway restart",
    lambda c: c + " && launchctl bootstrap gui/501 /tmp/x.plist",
    lambda c: c + "\nhermes gateway stop",
    lambda c: c.replace(LABEL, "ai.hermes.gateway"),
    lambda c: c.replace(LABEL, "com.example.other"),
    lambda c: "launchctl submit -l x -- /bin/true",
    lambda c: "hermes gateway restart",
])
def test_everything_else_stays_blocked(t3, change):
    command, _, cwd = t3
    assert blocked(change(command), cwd)


@pytest.mark.parametrize("content", [
    b"", b"not a plist", b"<?xml version='1.0'?><plist><dict>", plistlib.dumps([]), plistlib.dumps({}),
])
def test_unreadable_plist_stays_blocked(t3, content):
    command, _, cwd = t3
    (cwd / f"Library/LaunchAgents/{LABEL}.plist").write_bytes(content)
    assert blocked(command, cwd)


@pytest.mark.parametrize("over", [
    {"ProgramArguments": ["/bin/sh", "__service-launcher"]},
    {"ProgramArguments": ["/bin/sh", "-c", "hermes gateway restart"]},
    {"Label": "ai.hermes.gateway"},
    {"Program": "/bin/sh"},
])
def test_rewritten_plist_stays_blocked(t3, over):
    command, write, cwd = t3
    write(**over)
    assert blocked(command, cwd)
