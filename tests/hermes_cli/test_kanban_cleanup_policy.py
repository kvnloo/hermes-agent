"""Exercise workspace disposal through the actual completion transition."""
import os
import stat
import subprocess

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_WORKSPACES", raising=False)
    with kbc.connect_closing() as conn:
        yield conn


def scratch(conn, **kwargs):
    tid = kb.create_task(conn, title="Cleanup fixture", **kwargs)

    path = kb.workspaces_root() / tid
    path.mkdir(parents=True)
    conn.execute("UPDATE tasks SET workspace_path=? WHERE id=?", (str(path), tid))
    return tid, path


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True,
                          capture_output=True, text=True, timeout=30).stdout.strip()


def test_plain_scratch_is_removed(board):
    tid, path = scratch(board)
    with (path / "junk.bin").open("wb") as stream:
        stream.truncate(50 * 1024 * 1024)
    assert kb.complete_task(board, tid, summary="Finished cleanup fixture")
    assert not path.exists()


def test_removed_workspace_records_event(board):
    tid, _ = scratch(board)
    assert kb.complete_task(board, tid, summary="Finished cleanup fixture")
    kinds = {row[0] for row in board.execute("SELECT kind FROM task_events WHERE task_id=?", (tid,))}
    assert "workspace_cleanup_removed" in kinds


def test_unpushed_scratch_commit_can_be_restored(board, tmp_path):
    tid, path = scratch(board)
    nested = path / "nested"
    nested.mkdir()
    git(nested, "init")
    (nested / "work.txt").write_text("unique work", encoding="utf-8")
    git(nested, "add", "work.txt")
    git(nested, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-m", "unpublished")
    commit = git(nested, "rev-parse", "HEAD")
    assert kb.complete_task(board, tid, summary="Finished cleanup fixture")
    bundle = kb.kanban_home() / "kanban" / "rescued" / f"{tid}.bundle"
    assert bundle.is_file(), f"no rescue bundle; original repository exists: {nested.exists()}"
    clone = tmp_path / "restored"
    git(tmp_path, "clone", str(bundle), str(clone))
    assert git(clone, "rev-parse", "HEAD") == commit
    assert (clone / "work.txt").read_text(encoding="utf-8") == "unique work"
    kinds = {row[0] for row in board.execute("SELECT kind FROM task_events WHERE task_id=?", (tid,))}
    assert "workspace_cleanup_rescued" in kinds
    assert not path.exists()


def test_always_removes_unpushed_linked_worktree_after_rescue(board, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "local base")
    path = tmp_path / "worktree"
    tid = kb.create_task(board, title="Worktree cleanup fixture", cleanup="always",
                         workspace_kind="worktree", workspace_path=str(path))
    git(repo, "worktree", "add", "-b", f"wt/{tid}", str(path))
    git(path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "worktree only")
    assert kb.complete_task(board, tid, summary="Finished worktree fixture")
    bundle = kb.kanban_home() / "kanban" / "rescued" / f"{tid}.bundle"
    assert bundle.is_file()
    assert not path.exists()
    assert str(path) not in git(repo, "worktree", "list", "--porcelain")


def test_dirty_scratch_preserves_working_files(board):
    import tarfile

    tid, path = scratch(board)
    git(path, "init")
    (path / "local.txt").write_text("untracked contents", encoding="utf-8")
    assert kb.complete_task(board, tid, summary="Finished cleanup fixture")
    archive = kb.kanban_home() / "kanban" / "rescued" / f"{tid}.tar.gz"
    assert archive.is_file()
    with tarfile.open(archive) as snapshot:
        member = snapshot.extractfile("workspace/local.txt")
        assert member is not None and member.read() == b"untracked contents"
    assert not path.exists()


def test_always_rescues_dirty_linked_worktree(board, tmp_path):
    import tarfile

    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "base")
    path = tmp_path / "worktree"
    tid = kb.create_task(board, title="Dirty worktree cleanup fixture", cleanup="always",
                         workspace_kind="worktree", workspace_path=str(path))
    git(repo, "worktree", "add", "-b", f"wt/{tid}", str(path))
    (path / "work.txt").write_text("staged\n", encoding="utf-8")
    git(path, "add", "work.txt")
    (path / "work.txt").write_text("unstaged\n", encoding="utf-8")
    assert kb.complete_task(board, tid, summary="Finished worktree fixture")
    root = kb.kanban_home() / "kanban" / "rescued"
    with tarfile.open(root / f"{tid}.tar.gz") as archive:
        patch = archive.extractfile("index.patch")
        work = archive.extractfile("workspace/work.txt")
        assert patch is not None and b"+staged\n" in patch.read()
        assert work is not None and work.read() == b"unstaged\n"
    assert (root / f"{tid}.bundle").is_file()
    assert not path.exists()


def test_create_tool_persists_cleanup(board):
    import json

    from tools import kanban_tools

    result = json.loads(kanban_tools._handle_create({"title": "Tool cleanup fixture",
                                                     "assignee": "test-worker", "cleanup": "keep"}))
    assert result.get("ok"), result
    row = board.execute("SELECT cleanup FROM tasks WHERE id=?", (result["task_id"],)).fetchone()
    assert row["cleanup"] == "keep"


def test_create_flag_persists_cleanup(board):
    from hermes_cli import kanban

    kanban.run_slash('create "CLI cleanup fixture" --cleanup keep')
    row = board.execute("SELECT cleanup FROM tasks WHERE title=?", ("CLI cleanup fixture",)).fetchone()
    assert row is not None and row["cleanup"] == "keep"


def test_keep_preserves_workspace_on_completion(board):
    tid, path = scratch(board, cleanup="keep")
    (path / "keep.txt").write_text("keep me", encoding="utf-8")
    assert kb.complete_task(board, tid, summary="Finished cleanup fixture")
    assert (path / "keep.txt").read_text(encoding="utf-8") == "keep me"


def test_keep_survives_retention_gc(board):
    import argparse

    from hermes_cli import kanban_ops

    tid, path = scratch(board, cleanup="keep")
    (path / "keep.txt").write_text("keep me", encoding="utf-8")
    board.execute("UPDATE tasks SET status='archived' WHERE id=?", (tid,))
    assert kanban_ops._cmd_gc(argparse.Namespace(event_retention_days=0, log_retention_days=0)) == 0
    assert (path / "keep.txt").exists()


def test_config_default_cleanup_is_applied_to_new_cards(board, tmp_path):
    (tmp_path / "config.yaml").write_text("kanban:\n  default_cleanup: keep\n", encoding="utf-8")
    tid, path = scratch(board)
    assert kb.complete_task(board, tid, summary="Finished cleanup fixture")
    assert path.is_dir()


def test_always_removes_only_registered_task_owned_artifacts(board):
    from hermes_cli import kanban_db_workspace as kbw

    tid, _ = scratch(board, cleanup="always")
    root = kb.workspaces_root().parent / "created_paths" / tid
    root.mkdir(parents=True)
    kept = root / "kept.txt"
    removed = root / "removed.txt"
    for file in (kept, removed):
        file.write_text("fixture", encoding="utf-8")
    assert kb.claim_task(board, tid)
    kbw.register_created_path(board, tid, str(removed), kb._current_run_id(board, tid))
    assert kb.complete_task(board, tid, summary="Finished cleanup fixture")
    assert kept.is_file()
    assert not removed.exists()


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX directory permissions")
def test_read_only_scratch_tree_is_removed(board):
    tid, path = scratch(board)
    nested = path / "read-only" / "child"
    nested.mkdir(parents=True)
    (nested / "work.txt").write_text("fixture", encoding="utf-8")
    for directory in (nested, nested.parent, path):
        directory.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        assert kb.complete_task(board, tid, summary="Finished cleanup fixture")
        assert not path.exists()
    finally:
        for directory in (path, nested.parent, nested):
            if directory.is_dir():
                directory.chmod(stat.S_IRWXU)
