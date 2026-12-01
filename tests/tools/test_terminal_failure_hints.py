"""Terminal results keep recovery advice consistent with shell diagnostics."""

import json

import pytest

from tools.terminal_tool_result import finalize_foreground_result


def terminal_result(command, output, status):
    return json.loads(finalize_foreground_result(
        command=command, result={"output": output, "returncode": status},
        env=None, env_type="local", effective_task_id="hint-fixture",
        task_id=None, session_id=None, session_key="hint-fixture",
        workdir=None, command_cwd=None, approval_note=None,
    ))


@pytest.mark.parametrize("output", [
    "user@example.invalid: Permission denied (publickey).",
    "user@example.invalid: Permission denied (publickey,password,keyboard-interactive).",
    "Received disconnect from 192.0.2.1 port 22:2: Too many authentication failures",
    "user@example.invalid: Permission denied (publickey).\r\nConnection closed.",
    "user@example.invalid's password: \r\nPermission denied, please try again.",
])
def test_ssh_authentication_failure_does_not_suggest_local_escalation(output):
    result = terminal_result("ssh user@example.invalid true", output, 255)
    assert result["exit_code"] == 255
    assert result["output"] == output
    hint = result.get("hint", "").lower()
    assert "ssh" in hint and "authentication" in hint
    assert not any(word in hint for word in ("sudo", "ownership", "chmod"))


def test_local_permission_failure_keeps_path_advice():
    result = terminal_result("cat denied.txt", "cat: denied.txt: Permission denied", 1)
    assert "ownership" in result["hint"].lower()


def test_ssh_key_file_error_points_to_the_identity_file():
    result = terminal_result(
        "ssh -i fixture-key user@example.invalid true",
        'Load key "fixture-key": bad permissions\n'
        "user@example.invalid: Permission denied (publickey).",
        255,
    )
    hint = result["hint"].lower()
    assert "ssh" in hint and "key file" in hint and "permissions" in hint
    assert "sudo" not in hint


def test_password_retry_without_prompt_does_not_suggest_path_permissions():
    result = terminal_result("ssh user@example.invalid true", "Permission denied, please try again.", 255)
    hint = result["hint"].lower()
    assert "authentication" in hint
    assert "ownership" not in hint and "sudo" not in hint


def test_numbered_zsh_diagnostic_names_the_command():
    result = terminal_result(":\nhermes_command_fixture", "zsh:2: command not found: hermes_command_fixture", 127)
    assert "`hermes_command_fixture`" in result["hint"]
    assert "`2`" not in result["hint"]


@pytest.mark.parametrize("output", [
    "zsh:2: command not found: -I",
    "bash: line 2: -I: command not found",
    "bash: -I: command not found",
    "sh: 2: -I: not found",
])
def test_option_in_command_position_points_to_the_missing_executable(output):
    result = terminal_result("PY=\n$PY -I script.py", output, 127)
    hint = result["hint"].lower()
    assert "executable" in hint and "empty" in hint
    assert "which -i" not in hint and "install" not in hint
