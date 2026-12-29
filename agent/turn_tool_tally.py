"""Thread-safe positive refusal evidence bound to the attempt's original turn, unresolved tool
failures for silent-cron verdicts, and whether a tool of that turn may have run when one of its
tool rounds could not be saved."""
from functools import wraps
import json
import threading
from typing import Any, Optional

_lock = threading.Lock()
_TERMINAL_FAILURE_STATUSES = frozenset({"blocked", "pending_approval", "degraded", "failed", "error"})
_UNRESOLVED_FAILURE_CAP = 5
_REASON_MAX_LEN = 80


def reset(agent):
    with _lock:
        agent._turn_tool_tally = {"attempted": 0, "refused": 0, "refused_names": [], "not_started": 0,
                                  "unsaved_after_run": False, "unresolved_failures": {}}


def _tally(agent):
    return getattr(agent, "_turn_tool_tally", None)


def _attempted_tally(agent):
    tally = _tally(agent)
    return tally if tally is not None and tally["attempted"] > 0 else None


def _may_have_run(tally) -> bool:
    # Calls with no proof they did not run (inline tools, connectors, malformed arguments) count as run.
    return tally["attempted"] > tally["refused"] + tally["not_started"]


def note_unsaved_round(agent) -> None:
    """A tool round could not be saved: record whether any call of this turn may have run (not refused,
    not stopped before its handler), so the storage explainer does not recommend a blind retry."""
    with _lock:
        tally = _tally(agent)
        if tally is not None:
            tally["unsaved_after_run"] = _may_have_run(tally)


def unsaved_after_run(agent) -> bool:
    with _lock:
        tally = _tally(agent)
        return tally is not None and tally["unsaved_after_run"]


def count_not_started(tally) -> None:
    """Book one registry call stopped before its handler on ``tally`` (a turn's tally; None outside a turn)."""
    if tally is not None:
        with _lock:
            tally["not_started"] += 1


def export(agent, result):
    with _lock:
        tally = _attempted_tally(agent)
        if isinstance(result, dict) and tally is not None:
            result.update(tool_calls_attempted=tally["attempted"], tool_calls_refused=tally["refused"],
                          tool_calls_refused_names=list(tally["refused_names"]))
            if tally["unresolved_failures"]:
                result["tool_calls_unresolved_failures"] = dict(tally["unresolved_failures"])
            # Preserve an explicit persistence-failure verdict (unsaved_after_run) when already stamped.
            result.setdefault("tools_may_have_run", _may_have_run(tally))


def _guard_refused(name, result):
    if name != "terminal" or not isinstance(result, str) or len(result) >= 65536 or not result.lstrip().startswith("{"):
        return False
    try:
        body = json.loads(result)
    except ValueError:
        return False
    # exit_code -1: the approval / workdir envelope; 1: the terminal guards' ``_blocked_json``.
    return (isinstance(body, dict) and body.get("output") == "" and body.get("exit_code") in (-1, 1)
            and "error" in body and (body.get("status") in ("blocked", "pending_approval")
                                     or body.get("approval_pending") is True))


def _trim_reason(text: str) -> str:
    line = next((ln.strip() for ln in str(text).splitlines() if ln.strip()), "")
    if not line:
        return "error"
    return line if len(line) <= _REASON_MAX_LEN else f"{line[:_REASON_MAX_LEN - 3]}..."


def _tool_failure_reason(name: str, result: Any) -> Optional[str]:
    """Return a short reason when a tool call failed, or None for clean/benign results.

    Terminal exit code 1 with no error/failure status is treated as benign so change-detection
    watchdogs (``grep``, ``diff``, ``pgrep``) can still return ``[SILENT]`` cleanly (#166471).
    """
    from tools.results import (
        file_mutation_result_landed, has_failure_marker, is_guardrail_refusal,
        is_user_decline, shape_failure_error,
    )
    from utils import safe_json_loads

    if result is None or file_mutation_result_landed(name, result):
        return None
    data = result if isinstance(result, dict) else safe_json_loads(result)
    if is_guardrail_refusal(data) or is_user_decline(data):
        return None

    if name == "terminal":
        if isinstance(data, dict):
            exit_code = data.get("exit_code")
            err = data.get("error")
            status = str(data.get("status") or "").lower()
            user_summary = data.get("user_summary")
            if exit_code is None or exit_code == 0:
                if user_summary:
                    return _trim_reason(str(user_summary))
                if err:
                    return _trim_reason(str(err))
                if status in ("failed", "error", "degraded"):
                    return status
                return None
            if exit_code == 1 and not err and not user_summary and status not in _TERMINAL_FAILURE_STATUSES:
                return None
            if user_summary:
                return _trim_reason(str(user_summary))
            if err:
                return _trim_reason(str(err))
            return f"exit {exit_code}"
        return "error" if isinstance(result, str) and has_failure_marker(result) else None

    if isinstance(data, dict):
        if data.get("user_summary"):
            return _trim_reason(str(data["user_summary"]))
        failed = data.get("success") is False
        err = data.get("error") or data.get("message")
        if err and (failed or "error" in data):
            return _trim_reason(str(err))
        if shape_err := shape_failure_error(data):
            return _trim_reason(shape_err)
        if failed:
            return "failed"
        return None
    if isinstance(result, str) and has_failure_marker(result):
        return "error"
    return None


def count_attempt(agent):
    """Book one attempt that is not a refusal; returns the turn's tally (None outside a turn).
    A call whose arguments never parsed is answered before execution middleware runs, and it
    counts here: else one malformed call beside one refused call read as every call refused."""
    with _lock:
        tally = _tally(agent)
        if tally is not None:
            tally["attempted"] += 1
        return tally


def track_attempt(run):
    """Exceptions, unfinished calls and middleware short-circuits are attempts, never positive
    refusals: execution middleware may replace a call with a real result (cache, Relay handoff)."""
    @wraps(run)
    def tracked(agent, **kwargs):
        tally = count_attempt(agent)
        state = run(agent, **kwargs)
        if tally is not None:
            name = kwargs["function_name"]
            is_refused = state.blocked or _guard_refused(name, state.result)
            failure_reason = "refused" if is_refused else _tool_failure_reason(name, state.result)
            with _lock:
                if is_refused:
                    tally["refused"] += 1
                    if name not in tally["refused_names"] and len(tally["refused_names"]) < _UNRESOLVED_FAILURE_CAP:
                        tally["refused_names"].append(name)
                if failure_reason is not None:
                    if name in tally["unresolved_failures"] or len(tally["unresolved_failures"]) < _UNRESOLVED_FAILURE_CAP:
                        tally["unresolved_failures"][name] = failure_reason
                else:
                    tally["unresolved_failures"].pop(name, None)
        return state
    return tracked
