"""Turn-level failure evidence shared by cron execution and receipt recovery."""
import logging
import re
from typing import Any, Optional

CRON_FAILURE_MARKER = "[CRON_FAILURE]"
# A report that stopped right after opening bold, a heading or a code block ("🔍 **"): no letter or digit of
# any script, then one Markdown opener with nothing behind it. "✅", "42", "#" and "***" are answers.
_UNFINISHED_MARKUP = re.compile(r"[^\w*#`]*(?:\*\*|#{2,6}|```)")


def _cron_failure_marker_error(text: str) -> Optional[str]:
    """Only the exact, standalone first line declares failure; keep the rest as evidence."""
    lines = (text or "").splitlines()
    if not lines or lines[0].rstrip() != CRON_FAILURE_MARKER:
        return None
    evidence = "\n".join(lines[1:]).strip()
    return evidence or "Cron agent reported failure."


def _format_failure_summary(unresolved: Any) -> str:
    if not isinstance(unresolved, dict) or not unresolved:
        return ""
    return ", ".join(f"{name} ({reason})" for name, reason in list(unresolved.items())[:5])


def _is_silent_reply(final_response: str, is_silent: Optional[bool]) -> bool:
    if is_silent is not None:
        return is_silent
    from gateway.response_filters import is_autonomous_silence_response
    return is_autonomous_silence_response(final_response)


def delivery_contract_error(
    job: Optional[dict], final_response: str, *, is_silent: Optional[bool] = None,
) -> Optional[str]:
    """Fail a delivery-contract job whose reply is empty or a silence marker (#176489)."""
    if not isinstance(job, dict) or not job.get("delivery_contract") or job.get("no_agent"):
        return None
    if _cron_failure_marker_error(final_response) is not None:
        return None
    if not str(final_response or "").strip():
        return "This delivery-contract job produced an empty response instead of a deliverable report."
    if _is_silent_reply(final_response, is_silent):
        return "This delivery-contract job returned a silent response instead of a deliverable report."
    return None


def post_turn_verdict(
    job: dict, success: bool, error: Any, final_response: str, *, is_silent: Optional[bool] = None,
) -> tuple[bool, Any, bool]:
    """Apply post-turn failure verdicts shared by normal execution and receipt recovery."""
    if not success or job.get("no_agent"):
        return success, error, False
    marker_error = _cron_failure_marker_error(final_response)
    if marker_error is not None:
        return False, marker_error, True
    if contract_error := delivery_contract_error(job, final_response, is_silent=is_silent):
        return False, contract_error, False
    return success, error, False


def useless_turn_error(
    result: dict, final_response: str, *, job: Optional[dict] = None, is_silent: Optional[bool] = None,
) -> Optional[str]:
    """Fail turns that did no usable work: unfinished markup, all-refused or all-failed tool runs,
    unresolved tool failures hidden behind silence (#166471), zero-tool runs on action jobs,
    or empty/silent replies on delivery-contract jobs (#176489)."""
    text = final_response or ""
    if _UNFINISHED_MARKUP.fullmatch(text.strip()):
        return f"The model stopped before writing its report. Its whole answer was: {text.strip()}"
    if _cron_failure_marker_error(text) is not None:
        return None
    attempted = result.get("tool_calls_attempted") or 0
    refused = result.get("tool_calls_refused") or 0
    if attempted > 0 and refused == attempted:
        logging.getLogger(__name__).info("Cron turn refused tools: %s", result.get("tool_calls_refused_names") or [])
        return ("Every tool call in this run was refused before it ran "
                "(by a plugin, guardrail, scope, terminal guard or approval policy); no work was done.")
    failed = result.get("tool_calls_failed") or 0
    summary = _format_failure_summary(result.get("tool_calls_unresolved_failures"))
    if attempted > 0 and failed == attempted:
        logging.getLogger(__name__).warning("Cron turn failed every tool call: %s", summary or failed)
        detail = f" ({summary})" if summary else ""
        return f"Every tool call in this run failed{detail}; no work succeeded."
    silent = _is_silent_reply(text, is_silent)
    if silent and summary:
        logging.getLogger(__name__).warning("Cron turn replied silent after unresolved tool failure(s): %s", summary)
        return f"Cron run replied silent after unresolved tool failure(s): {summary}."
    if isinstance(job, dict) and job.get("requires_tool_work") and not job.get("no_agent") and attempted <= 0:
        return "This job requires tool work, but no tool calls were attempted in this run."
    return delivery_contract_error(job, text, is_silent=silent)
