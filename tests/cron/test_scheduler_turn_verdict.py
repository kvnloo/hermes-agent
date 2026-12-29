"""A cron run whose every tool call was refused is booked as a failure (#135544)."""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from cron import scheduler as s

_TERMINAL_DENIED = json.dumps({"output": "", "exit_code": -1, "status": "blocked",
                               "error": "BLOCKED: Command flagged as dangerous"})
_TERMINAL_GUARD = json.dumps({"output": "", "exit_code": 1, "status": "blocked",
                              "error": "Blocked: skill 'x' is locked"})


def _tally(*outcomes):
    """Run each (name, blocked, dispatched, result) through the real middleware tally."""
    from agent import turn_tool_tally
    agent, result = SimpleNamespace(), {"final_response": "done", "completed": True}
    turn_tool_tally.reset(agent)
    for name, blocked, dispatched, body in outcomes:
        turn_tool_tally.track_attempt(lambda _a, **_k: SimpleNamespace(
            blocked=blocked, dispatched=dispatched, result=body))(agent, function_name=name)
    turn_tool_tally.export(agent, result)
    return result


@pytest.mark.parametrize("outcomes, answer, refused", [
    ([("terminal", True, False, "policy says no")], "done", True),
    ([("terminal", False, True, _TERMINAL_DENIED)], "done", True),
    ([("terminal", False, True, _TERMINAL_GUARD)], "done", True),
    ([("terminal", False, False, "cached result")], "done", False),
    ([("terminal", True, False, "no"), ("read_file", False, True, "ok")], "done", False),
    ([("terminal", False, True, json.dumps({"output": "", "exit_code": 1, "error": None}))], "done", False),
    ([("kanban_block", False, True, json.dumps({"status": "blocked", "ok": True}))], "done", False),
    ([("terminal", True, False, "no")], "[CRON_FAILURE]\nchild failed", False),
    ([], "hello", False),
])
def test_only_an_all_refused_turn_fails_the_run(outcomes, answer, refused):
    result = {**_tally(*outcomes), "final_response": answer}
    if refused:
        with pytest.raises(RuntimeError, match="Every tool call in this run was refused before it ran"):
            s._final_response_from_result(result, "job", "Job", MagicMock())
    else:
        assert s._final_response_from_result(result, "job", "Job", MagicMock()) == answer


def test_a_refused_run_keeps_its_token_usage_in_the_audit_row(tmp_path, monkeypatch, cron_owner):
    """The refusal verdict fails the run after the model answered; the tokens it spent stay booked."""
    import run_agent
    from cron.jobs import create_job

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    refused = {**_tally(("terminal", True, False, "policy says no")),
               "prompt_tokens": 23, "completion_tokens": 7, "total_tokens": 30}

    class Agent:
        def __init__(self, *args, **kwargs):
            pass

        def run_conversation(self, *args, **kwargs):
            return refused

    monkeypatch.setattr(run_agent, "AIAgent", Agent)
    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider",
                        lambda **kwargs: {"provider": "openai", "api_key": "fixture"})
    ok, _output, _final, error = s.run_job(create_job(prompt="tidy the repo", schedule="0 8 * * *"))
    assert not ok and "Every tool call in this run was refused" in error
    row = json.loads(s._usage_audit_path().read_text(encoding="utf-8-sig").splitlines()[-1])
    assert (row["prompt_tokens"], row["completion_tokens"], row["total_tokens"]) == (23, 7, 30)
    assert row["error"] == error


_TERMINAL_EXIT3 = json.dumps({"output": "health check failed\n", "exit_code": 3, "error": None})
_TERMINAL_EXIT1_CLEAN = json.dumps({"output": "", "exit_code": 1, "error": None})
_TERMINAL_EXIT1_ERROR = json.dumps({"output": "", "exit_code": 1, "error": "sandbox down"})
_TERMINAL_EXIT0 = json.dumps({"output": "ok\n", "exit_code": 0, "error": None})
_TOOL_TIMEOUT = json.dumps({"success": False, "error": "upstream timeout"})


@pytest.mark.parametrize("outcomes, answer, expected_err", [
    # #166471: unresolved terminal exit 3 hidden behind [SILENT] must fail the run.
    ([("terminal", False, True, _TERMINAL_EXIT3)], "[SILENT]", "terminal (exit 3)"),
    # Bracketless silence variant (NO_REPLY) also fails on unresolved tool failure.
    ([("terminal", False, True, _TERMINAL_EXIT3)], "NO_REPLY", "terminal (exit 3)"),
    # Non-terminal tool JSON failure hidden behind [SILENT] must fail.
    ([("web_search", False, True, _TOOL_TIMEOUT)], "[SILENT]", "web_search (upstream timeout)"),
    # Terminal exit 1 WITH an explicit error message is a real failure, not a clean grep miss.
    ([("terminal", False, True, _TERMINAL_EXIT1_ERROR)], "[SILENT]", "terminal (sandbox down)"),
    # Partial refusal + [SILENT] must not hide the blocked tool call.
    ([("read_file", False, True, "ok"), ("terminal", True, False, "policy says no")], "[SILENT]", "terminal (refused)"),
    # Another tool succeeding does NOT resolve an earlier failed tool.
    ([("terminal", False, True, _TERMINAL_EXIT3), ("read_file", False, True, "ok")], "[SILENT]", "terminal (exit 3)"),
    # Benign terminal exit 1 with no error (grep/diff/pgrep change-detection) stays silent.
    ([("terminal", False, True, _TERMINAL_EXIT1_CLEAN)], "[SILENT]", None),
    # Retried and resolved failure (same tool later exits 0) allows [SILENT].
    ([("terminal", False, True, _TERMINAL_EXIT3), ("terminal", False, True, _TERMINAL_EXIT0)], "[SILENT]", None),
    # Non-silent reply reporting the failure delivers normally instead of being rewritten.
    ([("terminal", False, True, _TERMINAL_EXIT3)], "Health check failed (exit 3).", None),
    # Explicit [CRON_FAILURE] marker still routes through the existing failure-marker path.
    ([("terminal", False, True, _TERMINAL_EXIT3)], "[CRON_FAILURE]\nhealth check exited 3", None),
])
def test_silent_turn_fails_only_on_unresolved_tool_failures(outcomes, answer, expected_err):
    result = {**_tally(*outcomes), "final_response": answer}
    if expected_err:
        with pytest.raises(RuntimeError, match="replied silent after unresolved tool failure") as exc:
            s._final_response_from_result(result, "job", "Job", MagicMock())
        assert expected_err in str(exc.value)
    else:
        assert s._final_response_from_result(result, "job", "Job", MagicMock()) == answer


def test_silent_unresolved_tool_failure_fails_run_job_and_keeps_audit_tokens(tmp_path, monkeypatch, cron_owner):
    """End-to-end run_job fails a [SILENT] turn with unresolved exit 3 and keeps usage in the audit row."""
    import run_agent
    from cron.jobs import create_job

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    silent_fail = {**_tally(("terminal", False, True, _TERMINAL_EXIT3)),
                   "final_response": "[SILENT]",
                   "prompt_tokens": 41, "completion_tokens": 9, "total_tokens": 50}

    class Agent:
        def __init__(self, *args, **kwargs):
            pass

        def run_conversation(self, *args, **kwargs):
            return silent_fail

    monkeypatch.setattr(run_agent, "AIAgent", Agent)
    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider",
                        lambda **kwargs: {"provider": "openai", "api_key": "fixture"})
    ok, _output, _final, error = s.run_job(create_job(prompt="health check", schedule="0 8 * * *"))
    assert not ok and "terminal (exit 3)" in error
    row = json.loads(s._usage_audit_path().read_text(encoding="utf-8-sig").splitlines()[-1])
    assert (row["prompt_tokens"], row["completion_tokens"], row["total_tokens"]) == (41, 9, 50)
    assert row["error"] == error
