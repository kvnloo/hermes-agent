"""Explicit skill invocation resolves installed skills whose bare slash slug collides with a
built-in command while keeping bare slash-command precedence, catalog visibility, and permission
or disabled-skill gates unchanged."""
from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest

from agent import skill_commands
from gateway import session_commands
from gateway.config import Platform
from gateway.session import SessionSource
from gateway.session_authority import AuthorityRefusal
from gateway.session_commands import _skill_directive, execute_command
from hermes_cli.commands import resolve_command
from hermes_constants import get_hermes_home
from tools import skills_tool


def _write_skill(name: str, body: str = "") -> None:
    skill_dir = get_hermes_home() / "skills" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    content = body or f"# {name}\n\nFollow the {name} checklist.\n"
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {name} skill.\n---\n{content}",
        encoding="utf-8",
    )


def _reset_caches(monkeypatch):
    monkeypatch.setattr(skills_tool, "_SKILLS_CACHE", {})
    monkeypatch.setattr(skill_commands, "_skill_commands_by_key", {})
    monkeypatch.setattr(skill_commands, "_skill_commands_sig_by_key", {})
    monkeypatch.setattr(skill_commands, "_skill_command_gates_by_key", {})
    monkeypatch.setattr(skill_commands, "_profile_skill_commands_by_key", {})


def test_explicit_skill_directive_loads_colliding_skill_while_keeping_builtin_precedence(monkeypatch):
    _reset_caches(monkeypatch)
    _write_skill("handoff", "# Handoff Skill\n\nCustom local handoff instructions.\n")
    _write_skill("tidy-notes", "# Tidy Notes\n\nClean up notes.\n")

    assert resolve_command("handoff") is not None
    interactive = skill_commands.get_interactive_skill_commands()
    assert "/tidy-notes" in interactive
    assert "/handoff" not in interactive

    direct = _skill_directive("handoff", "", "test-route")
    assert direct["type"] == "skill"
    assert direct["name"] == "handoff"
    assert "Custom local handoff instructions." in direct["message"]

    explicit = _skill_directive("skill", "handoff summarize the thread", "test-route")
    assert explicit["type"] == "skill"
    assert explicit["name"] == "handoff"
    assert "Custom local handoff instructions." in explicit["message"]
    assert "summarize the thread" in explicit["message"]

    stacked = _skill_directive("skill", "handoff /tidy-notes merge both", "test-route")
    assert stacked["type"] == "skill"
    assert "handoff" in stacked["name"] and "tidy-notes" in stacked["name"]
    assert "Custom local handoff instructions." in stacked["message"]
    assert "Clean up notes." in stacked["message"]


def test_explicit_colliding_skill_respects_disabled_and_permission_gates(monkeypatch):
    _reset_caches(monkeypatch)
    _write_skill("handoff", "# Handoff Skill\n\nSecret handoff body.\n")

    monkeypatch.setattr(skills_tool, "_get_disabled_skill_names", lambda: {"handoff"})
    with pytest.raises(AuthorityRefusal) as exc_disabled:
        _skill_directive("handoff", "", "test-route")
    assert exc_disabled.value.reason == "unsupported_command"

    monkeypatch.setattr(skills_tool, "_get_disabled_skill_names", lambda: set())
    monkeypatch.setattr(skill_commands, "can_read_skills", lambda: False)
    with pytest.raises(AuthorityRefusal) as exc_perm:
        _skill_directive("skill", "handoff", "test-route")
    assert exc_perm.value.reason == "unsupported_command"

    monkeypatch.setattr(skill_commands, "can_read_skills", lambda: True)
    with pytest.raises(AuthorityRefusal) as exc_missing:
        _skill_directive("skill", "no-such-skill", "test-route")
    assert exc_missing.value.reason == "unsupported_command"


@pytest.mark.asyncio
async def test_execute_command_routes_explicit_skill_to_colliding_skill_and_bare_to_builtin(monkeypatch):
    from gateway import session_local

    _reset_caches(monkeypatch)
    _write_skill("handoff", "# Handoff Skill\n\nExplicit handoff payload.\n")
    _write_skill("title", "# Title Skill\n\nExplicit title payload.\n")

    called_builtin = []

    async def fake_title(event):
        called_builtin.append(event.text)
        return "builtin title ok"

    async def noop_pre_command(*_args, **_kwargs):
        return None

    async def noop_tui_read(*_args, **_kwargs):
        return None

    runner = SimpleNamespace(_command_handler_table=lambda _names: {"title": fake_title})
    source = SessionSource(platform=Platform.LOCAL, chat_id="local-test")
    live = SimpleNamespace(route="test-route", source=source)
    ref = SimpleNamespace(session_id="sess-1")
    authority = SimpleNamespace(
        profile_id=str(get_hermes_home()),
        runner=runner,
        sessions={"sess-1": live},
        authorize=lambda *_args, **_kwargs: None,
        _require_admission_open=lambda: None,
        _handle=lambda _ref: SimpleNamespace(execution_state="idle"),
    )
    connection = SimpleNamespace(authority=authority, actor=SimpleNamespace(), subscriptions=set())

    monkeypatch.setattr(session_local, "authorize_local_source", lambda _r, _s: True)
    monkeypatch.setattr(session_commands, "_pre_command_before", noop_pre_command)
    monkeypatch.setattr(session_commands, "_tui_read", noop_tui_read)
    monkeypatch.setattr(session_commands, "_session_workspace", lambda *_args: contextlib.nullcontext())

    bare_title = await execute_command(connection, ref, {"command": "/title new name"})
    assert bare_title["type"] == "exec"
    assert bare_title["output"] == "builtin title ok"
    assert called_builtin == ["/title new name"]

    with pytest.raises(AuthorityRefusal) as bare_handoff:
        await execute_command(connection, ref, {"command": "/handoff"})
    assert bare_handoff.value.reason == "unsupported_command"
    assert bare_handoff.value.detail

    explicit_handoff = await execute_command(connection, ref, {"command": "/skill handoff wrap up"})
    assert explicit_handoff["type"] == "skill"
    assert explicit_handoff["name"] == "handoff"
    assert "Explicit handoff payload." in explicit_handoff["message"]
    assert "wrap up" in explicit_handoff["message"]

    explicit_title = await execute_command(connection, ref, {"command": "/skill title rename thread"})
    assert explicit_title["type"] == "skill"
    assert explicit_title["name"] == "title"
    assert "Explicit title payload." in explicit_title["message"]
    assert "rename thread" in explicit_title["message"]
