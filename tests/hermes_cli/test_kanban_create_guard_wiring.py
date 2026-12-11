"""`hermes kanban create` runs tools/kanban_create_guard.py (side-door closed); fail-open + owner override."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

GUARD = '''
SKILL = "upstream-contribution"
def check_kanban_create(title, body, assignee="", skills=(), *, allow_override=False):
    if "[wide-pr]" in title and SKILL not in skills:
        return ["OSS/PR card must force the upstream-contribution skill"]
    return []
def format_reasons(r):
    return "BLOCKED (kanban-create-guard): " + "; ".join(r)
'''


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / ".hermes"
    h.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(h))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("HERMES_SKIP_CREATE_GUARD", raising=False)
    g = tmp_path / "guard.py"
    g.write_text(GUARD)
    monkeypatch.setenv("KANBAN_CREATE_GUARD_PATH", str(g))
    kb.init_db()
    return h


def _count():
    with kbc.connect_closing() as conn:
        return len(kb.list_tasks(conn))


def test_oss_card_without_skill_is_blocked(home, capsys):
    out = kc.run_slash('create "[wide-pr] sweep" --json')
    assert "BLOCKED (kanban-create-guard)" in out
    assert _count() == 0


def test_oss_card_with_skill_created(home):
    kc.run_slash('create "[wide-pr] sweep" --skill upstream-contribution --json')
    assert _count() == 1


def test_plain_card_created(home):
    kc.run_slash('create "fix a bug" --json')
    assert _count() == 1


def test_force_guard_flag_overrides(home):
    kc.run_slash('create "[wide-pr] sweep" --force-guard --json')
    assert _count() == 1


def test_env_override(home, monkeypatch):
    monkeypatch.setenv("HERMES_SKIP_CREATE_GUARD", "1")
    kc.run_slash('create "[wide-pr] sweep" --json')
    assert _count() == 1


def test_missing_guard_fails_open(home, monkeypatch, tmp_path):
    monkeypatch.setenv("KANBAN_CREATE_GUARD_PATH", str(tmp_path / "nope.py"))
    kc.run_slash('create "[wide-pr] sweep" --json')
    assert _count() == 1


def test_broken_guard_fails_open(home, tmp_path, monkeypatch):
    b = tmp_path / "broken.py"
    b.write_text("raise RuntimeError('x')")
    monkeypatch.setenv("KANBAN_CREATE_GUARD_PATH", str(b))
    kc.run_slash('create "[wide-pr] sweep" --json')
    assert _count() == 1
