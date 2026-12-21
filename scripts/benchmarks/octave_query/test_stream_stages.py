"""Offline protocol checks; synthetic events are unit tests, not timings."""

import json

import pytest

from stream_stages import summarize


def event(kind, ts, **kw):
    return json.dumps(dict(type=kind, timestamp=ts, **kw))


INIT = event("system", 10, subtype="init", session_id="private")
END = event("result", 40, exit_code=0, text="private")


def test_first_occurrence_and_redaction():
    lines = [INIT, event("tool_use", 12, input="private"),
             event("tool_result", 22, output="private", is_error=False),
             event("text", 23, text="private"), event("text", 29, text="private"),
             event("tool_use", 32), event("tool_result", 39, is_error=False), END]
    assert summarize(lines, 0) == {
        "offset_ms": {"first_tool": 2, "first_tool_result": 12, "first_text": 13, "result": 30},
        "delta_ms": {"first_tool": 2, "first_tool_result": 10, "first_text": 1, "result": 17},
    }


def test_no_tools_or_deltas_do_not_imply_zero_delay():
    assert summarize([INIT, END], 0)["offset_ms"] == {"result": 30}


@pytest.mark.parametrize("lines, code", [
    ([], 0), ([END], 0), ([INIT], 0), ([INIT, INIT, END], 0), ([INIT, END, END], 0),
    ([INIT, END], 1), ([INIT, "private", END], 0), ([INIT, "[]", END], 0),
    ([INIT, event("text", 9), END], 0), ([INIT, event("unknown", 25), END], 0),
    ([INIT, event("result", 11, replay_gap=True, text="private", exit_code=0)], 0),
    ([INIT, event("result", 12, text="private", exit_code=1)], 0),
    ([INIT, event("tool_result", 20, is_error=True), END], 0),
    ([INIT, event("result", 14, text="private", exit_code=False)], 0),
])
def test_refuse_unusable_measurements(lines, code):
    with pytest.raises(ValueError) as exc:
        summarize(lines, code)
    assert "private" not in str(exc.value)
