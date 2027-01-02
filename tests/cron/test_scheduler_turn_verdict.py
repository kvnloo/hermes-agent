"""A cron run that did no work or wrote no report is booked as a failure (#135544, #118367)."""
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


@pytest.mark.parametrize("answer, unfinished", [
    *((stub, True) for stub in ("🔍 **", "**", "📊 ##", "\n```\n")),
    *((ok, False) for ok in ("OK", "42", "½", "No changes", "変更なし", "Готово", "✅", "🔍", "👍🏽", "#️⃣", "—", "...", "{}", ":)",
                             "#", "***", "****", "---", "**Done**", "C#", "[SILENT]", "🔍 **Report")),
])
def test_an_answer_that_is_only_an_opened_markdown_mark_fails_the_run(answer, unfinished):
    """#118367: "🔍 **" was delivered as the report of a successful run."""
    result = {"final_response": answer, "completed": True}
    if unfinished:
        with pytest.raises(RuntimeError, match="stopped before writing its report"):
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
    # All attempted tool calls failed (even without refusal or [SILENT]) must fail the run.
    ([("terminal", False, True, _TERMINAL_EXIT3)], "All done!", "terminal (exit 3)"),
    ([("web_search", False, True, _TOOL_TIMEOUT)], "Checked everything.", "web_search (upstream timeout)"),
    ([("terminal", True, False, "policy says no"), ("web_search", False, True, _TOOL_TIMEOUT)], "Done.", "web_search (upstream timeout)"),
    # #166471: unresolved tool failure hidden behind [SILENT] / NO_REPLY must fail even after another tool succeeded.
    ([("terminal", False, True, _TERMINAL_EXIT3)], "[SILENT]", "terminal (exit 3)"),
    ([("terminal", False, True, _TERMINAL_EXIT3)], "NO_REPLY", "terminal (exit 3)"),
    ([("terminal", False, True, _TERMINAL_EXIT1_ERROR)], "[SILENT]", "terminal (sandbox down)"),
    ([("read_file", False, True, "ok"), ("terminal", True, False, "policy says no")], "[SILENT]", "terminal (refused)"),
    ([("read_file", False, True, "ok"), ("terminal", False, True, _TERMINAL_EXIT3)], "[SILENT]", "terminal (exit 3)"),
    # 0% FP controls: benign grep/diff exit 1, retried-and-resolved tool, partial failure with explicit report, [CRON_FAILURE].
    ([("terminal", False, True, _TERMINAL_EXIT1_CLEAN)], "[SILENT]", None),
    ([("terminal", False, True, _TERMINAL_EXIT3), ("terminal", False, True, _TERMINAL_EXIT0)], "[SILENT]", None),
    ([("read_file", False, True, "ok"), ("terminal", False, True, _TERMINAL_EXIT3)], "Config read; health check exited 3.", None),
    ([("terminal", False, True, _TERMINAL_EXIT3)], "[CRON_FAILURE]\nhealth check exited 3", None),
])
def test_failed_and_silent_unresolved_tool_verdicts(outcomes, answer, expected_err):
    result = {**_tally(*outcomes), "final_response": answer}
    if expected_err:
        with pytest.raises(RuntimeError) as exc:
            s._final_response_from_result(result, "job", "Job", MagicMock())
        assert expected_err in str(exc.value)
    else:
        assert s._final_response_from_result(result, "job", "Job", MagicMock()) == answer


@pytest.mark.parametrize("job, outcomes, answer, expected_match", [
    # (a) 0 tool calls attempted when requires_tool_work=True fails regardless of reply text or [SILENT].
    ({"requires_tool_work": True}, [], "Deployment complete.", "requires tool work"),
    ({"requires_tool_work": True}, [], "[SILENT]", "requires tool work"),
    ({"requires_tool_work": True}, [("terminal", False, True, _TERMINAL_EXIT0)], "Deployed.", None),
    # (c) #176489: delivery-contract job fails on empty, whitespace, placeholder, or [SILENT]/NO_REPLY.
    ({"delivery_contract": True}, [("terminal", False, True, _TERMINAL_EXIT0)], "[SILENT]", "delivery-contract"),
    ({"delivery_contract": True}, [("terminal", False, True, _TERMINAL_EXIT0)], "NO_REPLY", "delivery-contract"),
    ({"delivery_contract": True}, [("terminal", False, True, _TERMINAL_EXIT0)], "", "delivery-contract"),
    ({"delivery_contract": True}, [("terminal", False, True, _TERMINAL_EXIT0)], "   ", "delivery-contract"),
    ({"delivery_contract": True}, [("terminal", False, True, _TERMINAL_EXIT0)], "(No response generated)", "delivery-contract"),
    ({"delivery_contract": True}, [("terminal", False, True, _TERMINAL_EXIT0)], "Daily metrics: 42 orders.", None),
    # Explicit [CRON_FAILURE] keeps passing through to _apply_agent_failure_marker with the agent evidence.
    ({"requires_tool_work": True, "delivery_contract": True}, [], "[CRON_FAILURE]\nupstream db offline", None),
    # 0% FP: pure text reminders (0 tools) and valid [SILENT] watchdogs stay green by default.
    ({}, [], "Time to drink water!", None),
    ({}, [], "[SILENT]", None),
    ({}, [("terminal", False, True, _TERMINAL_EXIT1_CLEAN)], "[SILENT]", None),
])
def test_action_and_delivery_contract_verdicts(job, outcomes, answer, expected_match):
    result = {**_tally(*outcomes), "final_response": answer}
    if expected_match:
        with pytest.raises(RuntimeError, match=expected_match):
            s._final_response_from_result(result, "job", "Job", MagicMock(), job=job)
    else:
        assert s._final_response_from_result(result, "job", "Job", MagicMock(), job=job) == answer


def test_silent_unresolved_and_delivery_contract_fail_run_job_with_audit_and_cli_options(tmp_path, monkeypatch, cron_owner):
    """End-to-end create_job + run_job fails silent unresolved tool errors and delivery-contract silence."""
    import run_agent
    from cron.jobs import create_job, get_job

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    turns = [
        {**_tally(("terminal", False, True, _TERMINAL_EXIT3)),
         "final_response": "[SILENT]", "prompt_tokens": 41, "completion_tokens": 9, "total_tokens": 50},
        {"final_response": "[SILENT]", "completed": True,
         "prompt_tokens": 20, "completion_tokens": 4, "total_tokens": 24},
        {"final_response": "All done!", "completed": True,
         "prompt_tokens": 15, "completion_tokens": 3, "total_tokens": 18},
    ]

    class Agent:
        def __init__(self, *args, **kwargs):
            pass

        def run_conversation(self, *args, **kwargs):
            return turns.pop(0)

    monkeypatch.setattr(run_agent, "AIAgent", Agent)
    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider",
                        lambda **kwargs: {"provider": "openai", "api_key": "fixture"})

    j1 = create_job(prompt="health check", schedule="0 8 * * *")
    ok1, _out1, _fin1, err1 = s.run_job(j1)
    assert not ok1 and "terminal (exit 3)" in err1

    j2 = create_job(prompt="daily report", schedule="0 9 * * *", delivery_contract=True)
    assert get_job(j2["id"])["delivery_contract"] is True
    ok2, _out2, _fin2, err2 = s.run_job(j2)
    assert not ok2 and "delivery-contract" in err2

    j3 = create_job(prompt="run deploy", schedule="0 10 * * *", requires_tool_work=True)
    assert get_job(j3["id"])["requires_tool_work"] is True
    ok3, _out3, _fin3, err3 = s.run_job(j3)
    assert not ok3 and "requires tool work" in err3

    rows = [json.loads(line) for line in s._usage_audit_path().read_text(encoding="utf-8-sig").splitlines()]
    assert [(r["prompt_tokens"], r["completion_tokens"], r["total_tokens"]) for r in rows[-3:]] == [
        (41, 9, 50), (20, 4, 24), (15, 3, 18)]
    assert [r["error"] for r in rows[-3:]] == [err1, err2, err3]


def test_turn_contract_cli_web_and_receipt_recovery_wiring():
    """CLI flags, CronJobCreate, strict normalizers, and post-turn/receipt-recovery verdicts stay wired."""
    from cron.jobs_tristate import normalize_delivery_contract, normalize_requires_tool_work
    from hermes_cli.main import _build_cli_parser
    from hermes_cli.web_models import CronJobCreate

    parser, _ = _build_cli_parser()
    args = parser.parse_args(["cron", "create", "1h", "deploy", "--require-tool-work", "--delivery-contract"])
    assert args.requires_tool_work is True and args.delivery_contract is True

    edit_args = parser.parse_args(["cron", "edit", "job1", "--no-require-tool-work", "--no-delivery-contract"])
    assert edit_args.requires_tool_work is False and edit_args.delivery_contract is False

    body = CronJobCreate(prompt="daily", schedule="0 9 * * *", requires_tool_work=True, delivery_contract=True)
    assert body.requires_tool_work is True and body.delivery_contract is True

    for norm in (normalize_requires_tool_work, normalize_delivery_contract):
        assert norm(None) is None and norm(True) is True and norm(False) is False
        with pytest.raises(ValueError):
            norm("false")

    # Shared post-turn / receipt-recovery gate fails [SILENT] and empty on delivery-contract jobs, passes watchdogs.
    ok, err, declared = s._apply_agent_failure_marker({"delivery_contract": True}, True, None, "[SILENT]")
    assert not ok and not declared and "delivery-contract" in err
    ok_w, err_w, declared_w = s._apply_agent_failure_marker({}, True, None, "[SILENT]")
    assert ok_w and err_w is None and not declared_w
