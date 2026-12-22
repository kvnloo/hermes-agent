"""Installers never ask Git for a shallow or partial download. Git is a recording stub: nothing is downloaded."""
import subprocess
from types import SimpleNamespace

import pytest

from hermes_cli import plugins_cmd, plugins_cmd_git, profile_distribution

_CUTS = ("--depth", "--filter", "--shallow", "--deepen")


def _cut(args):
    return [a for a in args if str(a).startswith(_CUTS)]


@pytest.mark.parametrize("revision,subdir", [(None, None), ("a" * 40, None), (None, "plug"), ("a" * 40, "plug")])
def test_plugin_clone_and_pin_fetch_are_full(monkeypatch, tmp_path, revision, subdir):
    calls = []

    def run(git_exe, target, *args, **kw):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "a" * 40, "")

    monkeypatch.setattr(plugins_cmd, "_resolve_git_executable", lambda: "git")
    monkeypatch.setattr(plugins_cmd, "_run_plugin_git", run)
    monkeypatch.setattr(plugins_cmd, "_git_head_revision", lambda *a: "a" * 40)
    monkeypatch.setattr(plugins_cmd_git, "_scrub_cloned_origin", lambda *a: None)
    monkeypatch.setattr(plugins_cmd_git, "_restrict_checkout_to_subdir", lambda *a: None)
    plugins_cmd_git._clone_plugin_repo(tmp_path / "c", "https://example.invalid/r.git", revision, subdir)
    assert any(a[0] == "clone" for a in calls)
    assert not [c for a in calls for c in _cut(a)]


def test_profile_distribution_clone_is_full(monkeypatch, tmp_path):
    calls = []

    def run(cmd, url, **kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr("hermes_cli.git_credentials.run_git_with_credential_fallback", run)
    profile_distribution._git_clone("https://example.invalid/r.git", tmp_path / "d")
    assert calls and not _cut(calls[0])


def test_unshallow_is_never_filtered(monkeypatch, tmp_path):
    from hermes_cli import worktree_ops

    calls = []
    states = iter([True, False, False])
    monkeypatch.setattr(worktree_ops, "_repo_is_shallow", lambda *a: next(states))
    monkeypatch.setattr(worktree_ops, "_git_out", lambda *a: "origin")
    monkeypatch.setattr(worktree_ops, "workspace_git", lambda *a: ("git", {}))
    monkeypatch.setattr(worktree_ops, "_git", lambda args, *a, **kw: calls.append(args)
                        or SimpleNamespace(returncode=0, stderr=""))
    assert worktree_ops._deepen_shallow_repo(str(tmp_path))
    assert "--unshallow" in calls[0] and not [a for a in calls[0] if a.startswith(("--depth", "--filter"))]
