"""Tests for the specifier module + `hermes kanban specify` CLI surface.

The auxiliary LLM client is mocked — these tests don't hit any network or
real provider. They exercise the prompt plumbing, response parsing, DB
writes, and CLI flag surface.
"""

from __future__ import annotations

import argparse
import json as jsonlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from hermes_cli import kanban as kanban_cli
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_specify as spec


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert kb.kanban_db_path().resolve().is_relative_to(home.resolve())
    kb.init_db()
    return home


def _fake_aux_response(content: str):
    """Build a minimal object shaped like an OpenAI chat.completions result.

    The specifier only reads ``resp.choices[0].message.content``, so we
    avoid importing the openai SDK and build the tree with MagicMock.
    """
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = content
    return resp


def _mock_client_returning(content: str):
    client = MagicMock()
    client.chat.completions.create = MagicMock(return_value=_fake_aux_response(content))
    return client


def _patch_aux_client(content: str, *, model: str = "test-model"):
    """Patch call_llm at its source module — specify_task now routes through
    it (#35566) instead of building a raw client. Returns (patcher, mock) so
    callers can still assert on the call.
    """
    mock_fn = MagicMock(return_value=_fake_aux_response(content))
    return patch("agent.auxiliary_client.call_llm", mock_fn), mock_fn


# ---------------------------------------------------------------------------
# JSON extraction helpers
# ---------------------------------------------------------------------------





# ---------------------------------------------------------------------------
# specify_task (module-level entry point)
# ---------------------------------------------------------------------------

def test_specify_task_happy_path(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rough", triage=True)

    content = jsonlib.dumps({
        "title": "Refined rough",
        "body": "**Goal**\nA concrete goal.",
    })
    p, _ = _patch_aux_client(content)
    with p:
        outcome = spec.specify_task(tid, author="ace")

    assert outcome.ok is True
    assert outcome.task_id == tid
    assert outcome.new_title == "Refined rough"

    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
    # Parent-free → recompute_ready promotes to ready.
    assert task.status == "ready"
    assert task.title == "Refined rough"
    assert "**Goal**" in (task.body or "")






# ---------------------------------------------------------------------------
# CLI wiring — argparse + _cmd_specify
# ---------------------------------------------------------------------------

def _run_cli(*argv: str) -> int:
    """Invoke the `hermes kanban …` argparse surface directly."""
    root = argparse.ArgumentParser()
    subp = root.add_subparsers(dest="cmd")
    kanban_cli.build_parser(subp)
    ns = root.parse_args(["kanban", *argv])
    return kanban_cli.kanban_command(ns)




def _board_rows(conn):
    return {
        table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
        for table in ("tasks", "task_links", "task_comments", "task_events", "task_runs")
    }


@pytest.mark.parametrize("edit", ["ask", "quote", "hold", "link", "parent_state"])
def test_specify_refuses_edit_during_model_call(kanban_home, monkeypatch, edit):
    with kbc.connect_closing() as conn:
        parent = kb.create_task(conn, title="parent", triage=True)
        tid = kb.create_task(conn, title="rough", body="original", triage=True, parents=[parent])
        child = kb.create_task(conn, title="child", parents=[tid])

    after_edit = None

    def model(*args, **kwargs):
        nonlocal after_edit
        with kbc.connect_closing() as writer:
            if edit == "ask":
                kb.edit_task(writer, tid, body="```ask-contract\nnew\n```")
            elif edit == "quote":
                kb.add_comment(writer, tid, "kevin", "Keep this wording")
            elif edit == "hold":
                writer.execute("UPDATE tasks SET block_kind = 'needs_input' WHERE id = ?", (tid,))
            elif edit == "link":
                kb.unlink_tasks(writer, tid, child)
            else:
                writer.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (parent,))
            after_edit = _board_rows(writer)
        return '{"title":"Stale result","body":"Overwritten"}', ""

    monkeypatch.setattr(spec, "_call_aux", model)
    result = spec.specify_task(tid)
    assert not result.ok
    assert "revision" in result.reason
    with kbc.connect_closing() as conn:
        assert _board_rows(conn) == after_edit


@pytest.mark.parametrize("no_rewrite", [False, True])
@pytest.mark.parametrize("stale", [False, True])
def test_planned_revision_guards_cli_before_model_or_promotion(
    kanban_home, monkeypatch, capsys, no_rewrite, stale,
):
    with kbc.connect_closing() as conn:
        parent = kb.create_task(conn, title="open parent", triage=True)
        tid = kb.create_task(conn, title="Original", body="Exact body\n", triage=True, parents=[parent])
    assert _run_cli("show", tid, "--json") == 0
    revision = jsonlib.loads(capsys.readouterr().out)["triage_revision"]

    with kbc.connect_closing() as writer:
        if stale:
            kb.add_comment(writer, tid, "kevin", "New provenance")
        before = _board_rows(writer)

    model = MagicMock(return_value=('{"title":"Refined","body":"Refined body"}', ""))
    monkeypatch.setattr(spec, "_call_aux", model)
    flags = ["--no-rewrite"] if no_rewrite else []
    assert _run_cli("specify", tid, "--if-revision", revision, "--json", *flags) == int(stale)
    result = jsonlib.loads(capsys.readouterr().out)
    assert result["ok"] is not stale
    with kbc.connect_closing() as conn:
        if stale:
            assert "revision" in result["reason"]
            assert _board_rows(conn) == before
        else:
            task = kb.get_task(conn, tid)
            assert task is not None
            assert task.status == "todo"
            assert (task.title, task.body) == (
                ("Original", "Exact body\n") if no_rewrite else ("Refined", "Refined body")
            )
            assert _board_rows(conn)["task_links"] == before["task_links"]
    assert model.call_count == int(not stale and not no_rewrite)


def test_no_rewrite_checks_revision_inside_write_transaction(kanban_home, monkeypatch):
    with kbc.connect_closing() as conn:
        parent = kb.create_task(conn, title="open parent", triage=True)
        tid = kb.create_task(conn, title="Ask", body="Exact contract", triage=True, parents=[parent])
        revision = kb.triage_revision(conn, tid)
    assert revision is not None
    write = kb.specify_triage_task
    after_edit = None

    def write_after_edit(conn, task_id, **kwargs):
        nonlocal after_edit
        with kbc.connect_closing() as other:
            kb.edit_task(other, tid, body="New contract")
            after_edit = _board_rows(other)
        return write(conn, task_id, **kwargs)

    monkeypatch.setattr(kb, "specify_triage_task", write_after_edit)
    result = spec.specify_task(tid, expected_revision=revision, no_rewrite=True)
    assert not result.ok
    assert "revision" in result.reason
    assert after_edit is not None
    with kbc.connect_closing() as conn:
        assert _board_rows(conn) == after_edit


@pytest.mark.parametrize("flags", [[], ["--no-rewrite"]])
def test_guarded_specify_preserves_cli_write_fence(kanban_home, monkeypatch, capsys, flags):
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="Fenced", triage=True)
        revision = kb.triage_revision(conn, tid)
    assert revision is not None
    model = MagicMock()
    monkeypatch.setattr(spec, "_call_aux", model)
    monkeypatch.setenv("HERMES_DELEGATED_CHILD_CONTEXT", "1")
    assert _run_cli("specify", tid, "--if-revision", revision, *flags) == 1
    assert "cannot mutate Kanban" in capsys.readouterr().err
    model.assert_not_called()


def test_cli_specify_tenant_filter(kanban_home, capsys):
    with kbc.connect() as conn:
        outside = kb.create_task(conn, title="outside", triage=True)
        inside = kb.create_task(
            conn, title="inside", triage=True, tenant="proj-a",
        )

    content = jsonlib.dumps({"title": "spec", "body": "body"})
    p, _ = _patch_aux_client(content)
    with p:
        rc = _run_cli("specify", "--all", "--tenant", "proj-a", "--json")
    assert rc == 0
    lines = [
        jsonlib.loads(l)
        for l in capsys.readouterr().out.strip().splitlines()
        if l
    ]
    ids = {row["task_id"] for row in lines}
    assert ids == {inside}

    # The outside task stays in triage.
    with kbc.connect() as conn:
        assert kb.get_task(conn, outside).status == "triage"
        # The inside task was promoted.
        assert kb.get_task(conn, inside).status in {"todo", "ready"}


