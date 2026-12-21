"""Benchmark-only timing for a *single* Hermes stream-json invocation.

Adapted from affaan-m's LatencyTrace (first occurrence wins; stage deltas):
https://github.com/affaan-m/hermes-agent/blob/142a444514b693605c865e200018c8a72957c8ec/agent/latency_trace.py
MIT, Copyright (c) 2025 Nous Research. See repository LICENSE.

Use after collecting stdout, e.g. ``summarize(process.stdout.splitlines(),
process.returncode)``. No change to inference, logs, hooks, tools, or retries.
Offsets are emitter wall-clock ms since system/init, NOT model TTFB, process
startup or verified task completion. Validate answers and effects separately.
"""

from __future__ import annotations

import json


class LatencyTrace:
    """Keep only fixed-label first occurrences, never event data or identifiers."""

    def __init__(self, start: int):
        self.start = self.previous = start
        self.marks: dict[str, int] = {}

    def mark(self, label: str, timestamp: int) -> None:
        if timestamp < self.previous:
            raise ValueError("emitter clock moved backwards")
        self.previous = timestamp
        self.marks.setdefault(label, timestamp - self.start)

    def stages(self) -> dict[str, int]:
        previous = 0
        stages = {}
        for label, elapsed in self.marks.items():
            stages[label] = elapsed - previous
            previous = elapsed
        return stages


_LABELS = {"tool_use": "first_tool", "tool_result": "first_tool_result",
           "text": "first_text", "result": "result"}


def summarize(lines, returncode: int) -> dict:
    """Reject incomplete, failed, ambiguous or non-monotonic traces; never retry."""
    if type(returncode) is not int or returncode != 0:
        raise ValueError("failed process")
    trace = None
    done = False
    for line in lines:
        if done:
            raise ValueError("event after terminal result")
        try:
            event = json.loads(line)
        except (ValueError, TypeError, RecursionError):
            raise ValueError("invalid stream JSON") from None
        if not isinstance(event, dict) or type(event.get("timestamp")) is not int:
            raise ValueError("invalid event or missing emitter time")
        kind = event.get("type")
        if trace is None:
            if kind != "system" or event.get("subtype") != "init":
                raise ValueError("missing init")
            trace = LatencyTrace(event["timestamp"])
            continue
        if not isinstance(kind, str) or kind not in _LABELS:
            raise ValueError("unknown or repeated init event")
        if kind == "tool_result" and event.get("is_error") is not False:
            raise ValueError("failed or ambiguous tool result")
        if kind == "result":
            code = event.get("exit_code")
            if (type(code) is not int or code != 0 or event.get("replay_gap")
                    or event.get("error") or not isinstance(event.get("text"), str)):
                raise ValueError("failed or incomplete result")
            done = True
        trace.mark(_LABELS[kind], event["timestamp"])
    if trace is None or not done:
        raise ValueError("missing terminal result")
    return {"offset_ms": trace.marks, "delta_ms": trace.stages()}
