"""execute_code result envelope: a script that inspects a nested tool result or the cell result
must find the same keys on success and on refusal, learn what it may import, learn when its
kernel state is gone, and see the tool errors it swallowed."""

import json
from unittest.mock import patch

import pytest

from tools.code_execution_tool import execute_code
from tools.code_kernel import shutdown_all_kernels


@pytest.fixture(autouse=True)
def _local_kernel(monkeypatch):
    monkeypatch.setenv("TERMINAL_ENV", "local")
    shutdown_all_kernels()
    with patch("tools.code_execution_tool._load_config", return_value={"mode": "strict", "timeout": 30}):
        yield
    shutdown_all_kernels()


def _run(code, tools, task_id="envelope", **kwargs):
    return json.loads(execute_code(code=code, task_id=task_id, enabled_tools=tools, **kwargs))


@pytest.mark.parametrize("plugin_block", [False, True], ids=["invalid-timeout", "plugin-block"])
def test_blocked_terminal_result_shares_the_success_keys(monkeypatch, tmp_path, plugin_block):
    if plugin_block:
        from hermes_cli import plugins

        def block_terminal(name, args, **kwargs):
            return ("fixture refused terminal", None) if name == "terminal" else (None, None)

        monkeypatch.setattr(plugins, "_dispatch_pre_tool_call_hooks", block_terminal)
    marker = tmp_path / "must-not-exist"
    error = "fixture refused terminal" if plugin_block else "timeout must be a positive number"
    result = _run(
        f"""
from hermes_tools import terminal
r = terminal('echo ran > "{marker}"', timeout={1 if plugin_block else -1})
assert r['output'] == ''
assert r['exit_code'] == -1
assert {error!r} in r['error']
print('refusal inspected')
""",
        ["terminal"],
    )
    assert "refusal inspected" in result["output"], result
    assert error in result["tool_errors"][0]["error"]
    assert not marker.exists()


def test_terminal_error_keeps_the_fields_the_tool_returned():
    terminal_result = {"output": "partial", "exit_code": 124, "error": "timed out", "status": "timeout"}
    with patch("tools.calls.handle_function_call", return_value=json.dumps(terminal_result)):
        result = _run(
            "import json\nfrom hermes_tools import terminal\nprint(json.dumps(terminal('echo x')))",
            ["terminal"],
        )
    assert json.loads(result["output"]) == terminal_result


def test_import_error_lists_every_valid_export():
    result = _run("from hermes_tools import not_a_tool", ["terminal", "read_file"])
    assert result["status"] == "error", result
    assert "read_file, terminal" in result["hint"]
    assert "json_parse, retry, shell_quote" in result["hint"]


def test_fresh_kernel_after_reset_says_state_is_gone():
    first = _run("x = 41", ["terminal"])
    kept = _run("print(x)", ["terminal"])
    fresh = _run("x = 1", ["terminal"], reset=True)

    assert kept["kernel"]["reused"] is True
    assert "note" not in kept["kernel"]
    assert fresh["kernel"]["reused"] is False
    assert fresh["kernel"]["state_reset"] is True
    assert "\n" not in fresh["kernel"]["note"]
    assert "earlier execute_code calls" in fresh["kernel"]["note"]
    assert first["kernel"]["reused"] is False


def test_swallowed_tool_error_is_reported_in_the_outer_result(tmp_path):
    missing = tmp_path / "never-read.txt"
    result = _run(
        f"""
from hermes_tools import read_file
try:
    r = read_file({str(missing)!r})
except Exception:
    r = None
print('carried on')
""",
        ["read_file"],
    )
    assert result["status"] == "success", result
    assert result["tool_errors"] and result["tool_errors"][0]["tool"] == "read_file"
