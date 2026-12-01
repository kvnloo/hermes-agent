"""Replay of the 12-01 hill-climb loss (t_34951197 / t_0d1741d2).

tek created cards for poteto with ``skills=[...]`` naming one skill that poteto has
but disables and one that only exists under tek's profile. The create succeeded, then
every worker died at spawn with rc=1 and no card-visible reason. The create must refuse
instead, naming each skill and saying whether it is disabled or missing; the worker must
never crash over a forced skill it cannot load.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest


def _write_skill(root: Path, name: str) -> None:
    d = root / "devops" / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Use when testing. Test skill.\n---\n\n# {name}\n\nBody.\n",
        encoding="utf-8",
    )


@pytest.fixture
def board(monkeypatch, tmp_path):
    """Root home with a ``poteto`` profile (has ``present``, disables ``hill-climb``) and a
    ``tek`` profile that alone carries ``boat-trace``."""
    root = tmp_path / ".hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    poteto = root / "profiles" / "poteto"
    _write_skill(poteto / "skills", "present")
    _write_skill(poteto / "skills", "hill-climb")
    (poteto / "config.yaml").write_text("skills:\n  disabled: [hill-climb]\n", encoding="utf-8")
    tek = root / "profiles" / "tek"
    _write_skill(tek / "skills", "boat-trace")
    (tek / "config.yaml").write_text("{}\n", encoding="utf-8")

    from hermes_cli import kanban_db as kb
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return root


def _create(**extra):
    from tools import kanban_tools as kt
    return json.loads(kt._handle_create({"title": "hill-climb lane", "assignee": "poteto", **extra}))


def _task_count():
    from hermes_cli import kanban_db_connect as kbc
    with kbc.connect_closing() as conn:
        return conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]


def test_create_refuses_skills_the_assignee_cannot_load(board):
    out = _create(skills=["present", "hill-climb", "boat-trace"])
    assert out.get("ok") is not True, out
    err = json.dumps(out)
    assert "poteto" in err
    assert "hill-climb (disabled)" in err
    assert "boat-trace (missing)" in err
    assert "present (" not in err
    assert _task_count() == 0


def test_create_accepts_skills_the_assignee_has(board):
    out = _create(skills=["present"])
    assert out["ok"] is True, out


def test_create_fails_open_for_an_assignee_not_on_this_host(board):
    out = _create(assignee="z0", skills=["anything"])
    assert out["ok"] is True, out


def test_cli_create_refuses_with_the_same_reason(board, capsys):
    import argparse
    from hermes_cli.kanban import kanban_command
    from hermes_cli.kanban_parser import build_parser
    parser = argparse.ArgumentParser()
    build_parser(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["kanban", "create", "lane", "--assignee", "poteto",
                              "--skill", "boat-trace"])
    rc = kanban_command(args)
    err = capsys.readouterr().err
    assert rc != 0
    assert "boat-trace (missing)" in err
    assert _task_count() == 0
