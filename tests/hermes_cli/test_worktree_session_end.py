"""Session-end (event based) worktree deletion, against real git repos.

A ``-w`` tree is removed when its session ends (archived first when it holds uncommitted or
unpushed work), never while the session lives, the user chose Keep, or a live service runs from
it. The sweep catches the sessions that could not clean up after themselves; there are no
idle-time tiers, so a tree whose mtime is "now" goes as soon as its session is over.
"""

import os
import subprocess
import sys
import time

import pytest

from hermes_cli import worktree_ops, worktree_sweep


def _git(args, cwd):
    result = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=str(cwd),
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, f"git {args}: {result.stderr}"
    return result.stdout.strip()


@pytest.fixture(autouse=True)
def no_real_services(monkeypatch):
    """Never read the real launchd/systemd/crontab definitions of the machine running the tests."""
    monkeypatch.setattr(worktree_ops, "_service_definition_texts", list)


@pytest.fixture
def repo(tmp_path):
    clone = tmp_path / "repo"
    _git(["init", "-q", "-b", "main", str(clone)], tmp_path)
    (clone / ".gitignore").write_text(".worktrees/\n", encoding="utf-8")
    (clone / "README.md").write_text("# repo\n", encoding="utf-8")
    _git(["add", "-A"], clone)
    _git(["commit", "-qm", "init"], clone)
    _git(["remote", "add", "origin", "https://example.com/repo.git"], clone)
    _git(["update-ref", "refs/remotes/origin/main", "HEAD"], clone)
    (clone / ".worktrees").mkdir()
    return clone


def _dead_pid():
    done = subprocess.Popen([sys.executable, "-c", "pass"])
    done.wait()
    return done.pid


def _tree(repo, name, *, lock=None, dirty=False):
    """A tree under ``.worktrees``; *lock* is the lock reason (None: no owning session)."""
    path = repo / ".worktrees" / name
    _git(["worktree", "add", "-q", "-b", f"wt/{name}", str(path), "HEAD"], repo)
    if lock:
        _git(["worktree", "lock", "--reason", lock, str(path)], repo)
    if dirty:
        (path / "notes.md").write_text("uncommitted\n", encoding="utf-8")
    return path


def _archive_files(repo, name):
    return subprocess.run(["git", "ls-tree", "-r", "--name-only", f"refs/hermes/archive/{name}"],
                          cwd=repo, capture_output=True, text=True, check=False).stdout.split()


def _actions(repo):
    return {d.name: d.action for d in worktree_sweep.plan_sweep(str(repo))}


def test_ended_session_tree_removed_at_session_end(repo, monkeypatch):
    import cli

    monkeypatch.chdir(repo)
    monkeypatch.setattr(cli, "release_lsp_clients", lambda path: None)
    monkeypatch.setattr(cli, "_cprint", lambda *a, **k: None)
    info = cli._setup_worktree(str(repo), sync_base=False)
    assert info is not None
    tree = repo / ".worktrees" / os.path.basename(info["path"])
    assert tree.is_dir()
    (tree / "work.txt").write_text("uncommitted work\n", encoding="utf-8")

    cli._cleanup_worktree(info)

    assert not tree.exists()
    assert "work.txt" in _archive_files(repo, tree.name)
    assert _git(["show", f"refs/hermes/archive/{tree.name}:work.txt"], repo) == "uncommitted work"


def test_live_session_tree_kept(repo):
    tree = _tree(repo, "hermes-live", lock=f"hermes pid={os.getpid()}", dirty=True)
    assert worktree_ops.worktree_owner_state(str(repo), str(tree))[0] == "live"

    worktree_ops._prune_stale_worktrees(str(repo))

    assert tree.is_dir() and (tree / "notes.md").exists()
    assert _actions(repo)["hermes-live"] == "skip-live-session"
    assert _archive_files(repo, "hermes-live") == []


def test_live_child_pid_tree_kept(repo):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        tree = _tree(repo, "hermes-child", lock=f"hermes pid={child.pid}", dirty=True)
        worktree_ops._prune_stale_worktrees(str(repo))
        assert tree.is_dir()
    finally:
        child.kill()
        child.wait()


def test_ended_session_tree_is_archived_and_removed_with_zero_idle_time(repo):
    tree = _tree(repo, "hermes-ended", lock=f"hermes pid={_dead_pid()}", dirty=True)
    now = time.time()
    os.utime(tree, (now, now))  # touched this very second: no idle tier may protect it
    assert worktree_ops.worktree_owner_state(str(repo), str(tree))[0] == "ended"
    assert _actions(repo)["hermes-ended"] == "archive-remove"

    worktree_ops._prune_stale_worktrees(str(repo))

    assert not tree.exists()
    assert "notes.md" in _archive_files(repo, "hermes-ended")


def test_live_service_keeps_an_ended_sessions_tree(repo, monkeypatch):
    tree = _tree(repo, "hermes-service", lock=f"hermes pid={_dead_pid()}", dirty=True)
    plist = f"<key>WorkingDirectory</key><string>{tree}</string>"
    monkeypatch.setattr(worktree_ops, "_service_definition_texts", lambda: [("com.example.svc.plist", plist)])
    assert str(tree) in worktree_ops.live_service_reasons([str(tree)])

    assert _actions(repo)["hermes-service"] == "skip-live-service"
    worktree_ops._prune_stale_worktrees(str(repo))

    assert (tree / "notes.md").exists()
    assert _archive_files(repo, "hermes-service") == []

    monkeypatch.setattr(worktree_ops, "_service_definition_texts", list)  # the service no longer names it
    worktree_ops._prune_stale_worktrees(str(repo))
    assert not tree.exists()


def test_explicit_keep_survives_the_sweep(repo):
    tree = _tree(repo, "hermes-kept", lock=f"hermes pid={_dead_pid()}", dirty=True)
    assert worktree_ops.keep_worktree_by_request(str(repo), str(tree))
    assert worktree_ops.worktree_owner_state(str(repo), str(tree))[0] == "kept"

    worktree_ops._prune_stale_worktrees(str(repo))

    assert (tree / "notes.md").exists()
    assert _actions(repo)["hermes-kept"] == "skip-kept"


def test_unowned_dirty_tree_kept_and_unowned_clean_merged_tree_removed(repo):
    dirty = _tree(repo, "lane-dirty", dirty=True)
    clean = _tree(repo, "lane-clean")
    assert worktree_ops.worktree_owner_state(str(repo), str(dirty))[0] == "unowned"
    assert _actions(repo)["lane-dirty"] == "keep-unowned"

    worktree_ops._prune_stale_worktrees(str(repo))

    assert (dirty / "notes.md").exists()
    assert _archive_files(repo, "lane-dirty") == []  # never archived away
    assert not clean.exists()


def test_session_lock_without_a_served_session_is_ended(repo, tmp_path):
    store = tmp_path / "no-such-home" / "state.db"
    tree = _tree(repo, "hermes-session", lock=f"hermes session=sess-1 db={store}")
    state, _why = worktree_ops.worktree_owner_state(str(repo), str(tree))
    assert state == "ended"
