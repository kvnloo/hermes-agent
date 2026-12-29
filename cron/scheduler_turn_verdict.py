"""Turn-level failure evidence shared by cron execution and receipt recovery."""
import logging
from typing import Optional

CRON_FAILURE_MARKER = "[CRON_FAILURE]"


def _cron_failure_marker_error(text: str) -> Optional[str]:
    """Only the exact, standalone first line declares failure; keep the rest as evidence."""
    lines = (text or "").splitlines()
    if not lines or lines[0].rstrip() != CRON_FAILURE_MARKER:
        return None
    evidence = "\n".join(lines[1:]).strip()
    return evidence or "Cron agent reported failure."


def refused_turn_error(result: dict, final_response: str) -> Optional[str]:
    """Only positive refusals of every attempt declare a failed turn."""
    if _cron_failure_marker_error(final_response) is not None:
        return None
    attempted, refused = result.get("tool_calls_attempted"), result.get("tool_calls_refused")
    if attempted is None or attempted <= 0 or refused != attempted:
        return None
    logging.getLogger(__name__).info("Cron turn refused tools: %s", result.get("tool_calls_refused_names") or [])
    return ("Every tool call in this run was refused before it ran "
            "(by a plugin, guardrail, scope, terminal guard or approval policy); no work was done.")


def silent_tool_failure_error(result: dict, final_response: str, *, is_silent: bool) -> Optional[str]:
    """Fail a silent cron turn when a tool call ended with an unresolved failure (#166471)."""
    if not is_silent or _cron_failure_marker_error(final_response) is not None:
        return None
    unresolved = result.get("tool_calls_unresolved_failures")
    if not isinstance(unresolved, dict) or not unresolved:
        return None
    summary = ", ".join(f"{name} ({reason})" for name, reason in list(unresolved.items())[:5])
    logging.getLogger(__name__).warning("Cron turn replied silent after unresolved tool failure(s): %s", summary)
    return f"Cron run replied silent after unresolved tool failure(s): {summary}."


def turn_verdict_error(result: dict, final_response: str, *, is_silent: bool = False) -> Optional[str]:
    """Combine turn-level refusal and silent-after-unresolved-failure verdicts."""
    return refused_turn_error(result, final_response) or silent_tool_failure_error(
        result, final_response, is_silent=is_silent)
