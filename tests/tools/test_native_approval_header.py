"""A header-only hook refusal may defer to a native card, never to auto-approval."""
import json

import pytest

from agent import shell_hooks
from hermes_cli import plugins
from tools import approval, approval_context


@pytest.fixture
def dispatch(tmp_path, monkeypatch):
    from model_tools import handle_function_call
    from tools import terminal_tool as terminal

    monkeypatch.setattr(plugins, "_plugin_manager", plugins.PluginManager())
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
    monkeypatch.setattr(approval_context, "_get_approval_timeout", lambda: 1)
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.chdir(tmp_path)
    key = "native-header-test"
    token = approval_context.set_current_session_key(key)
    received = []
    choices = []

    def deny(data):
        received.append(data)
        approval.resolve_gateway_approval(key, choices.pop() if choices else "deny")

    approval.register_gateway_notify(key, deny)
    script = tmp_path / "floor"
    script.write_text('''#!/bin/sh
read -r payload
case "$payload" in
  *outside-sandbox*) printf '%s\\n' '{"action":"block","message":"outside sandbox"}' ;;
  *public-post*) printf '%s\\n' '{"action":"block","message":"public post requires owner consent"}' ;;
  *) printf '%s\\n' '{"action":"block","message":"missing approval header","native_approval_header":{}}' ;;
esac
''')
    script.chmod(0o700)
    shell_hooks.register_from_config({"hooks": {"pre_tool_call": [{"command": str(script)}]}}, accept_hooks=True)

    def never_run(*args, **kwargs):
        pytest.fail("an unapproved action reached execution")

    monkeypatch.setattr(terminal, "_run_foreground", never_run)
    monkeypatch.setattr("tools.code_kernel.execute_in_session_kernel", never_run)
    try:
        yield handle_function_call, received, choices
    finally:
        approval.unregister_gateway_notify(key)
        approval.clear_session(key)
        approval_context.reset_current_session_key(token)


@pytest.mark.parametrize("tool,args,body", [
    ("execute_code", {"code": "print(42)"}, "execute_code <<'PY'\nprint(42)\nPY"),
    ("terminal", {"command": "python3 -c 'print(42)'"}, "python3 -c 'print(42)'"),
    ("terminal", {"command": "python3 -I -c 'print(42)'"}, "python3 -I -c 'print(42)'"),
])
def test_dispatch_card_has_generated_header_and_exact_source(dispatch, tool, args, body):
    run, cards, _ = dispatch
    assert "BLOCKED" in run(tool, args)
    card, = cards
    assert card["command"] == body
    header = card["summary"].splitlines()
    assert [line.split(":", 1)[0] for line in header] == ["KEVIN", "WHY", "RISK", "UNDO"]
    assert all(line.split(":", 1)[1].strip() for line in header)


@pytest.mark.parametrize("tool,key,template", [
    ("execute_code", "code", "# comment\nimport math\n{}"),
    ("terminal", "command", "# comment\npython3 -I -c '{}'"),
])
def test_fallback_identifies_each_call_without_showing_credentials(dispatch, tool, key, template):
    run, cards, _ = dispatch
    secret = "ghp_0123456789abcdefghijklmnopqrstuvwxyz"
    for value in (42, 43):
        source = template.format(f'print({value}, "{secret}")')
        assert "denied by user" in json.loads(run(tool, {key: source}))["error"]
    for value, card in zip((42, 43), cards, strict=True):
        what, why, _, _ = card["summary"].splitlines()
        assert f"print({value}," in what
        assert "comment" not in what and "import math" not in what
        assert secret not in card["summary"]
        assert "not provided" in why
        assert len(what.removeprefix("KEVIN: ").split()) <= 15


def test_dispatch_uses_and_trims_agent_summary(dispatch):
    run, cards, _ = dispatch
    note = " ".join(f"word{i}" for i in range(17))
    run("execute_code", {"code": "print(42)", "approval_summary": note})
    card, = cards
    assert card["summary"].splitlines()[0] == "KEVIN: " + " ".join(note.split()[:15])


@pytest.mark.parametrize("tool,args,error", [
    ("terminal", {"command": "rm -rf /outside-sandbox"}, "outside sandbox"),
    ("terminal", {"command": "gh issue comment 1 --body public-post"}, "public post requires owner consent"),
])
def test_hard_veto_still_blocks(dispatch, tool, args, error):
    run, cards, _ = dispatch
    assert error in json.loads(run(tool, args))["error"]
    assert not cards


@pytest.mark.parametrize("tool,args", [
    ("execute_code", {"code": "print(42)"}),
    ("terminal", {"command": "python3 -c 'print(42)'"}),
])
def test_header_refusal_survives_approval_off(dispatch, monkeypatch, tool, args):
    run, cards, _ = dispatch
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "off")
    assert "missing approval header" in json.loads(run(tool, args))["error"]
    assert not cards


def test_approval_runs_the_exact_source(dispatch, monkeypatch):
    run, cards, choices = dispatch
    source = "# purpose: preserve the original bytes\nprint(42)\n"
    received = []

    def execute(code, **kwargs):
        received.append(code)
        return '{"output":"42"}'

    monkeypatch.setattr("tools.code_kernel.execute_in_session_kernel", execute)
    monkeypatch.setattr("tools.code_execution_tool._resolve_child_python", lambda mode: "python3")
    choices.append("once")
    assert json.loads(run("execute_code", {"code": source}))["output"] == "42"
    assert len(cards) == 1
    assert received == [source]


def test_saved_approval_does_not_clear_a_header_refusal(dispatch):
    run, cards, _ = dispatch
    approval.approve_session("native-header-test", "execute_code")
    assert "missing approval header" in json.loads(run("execute_code", {"code": "print(42)"}))["error"]
    assert not cards
