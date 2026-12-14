"""The plugin nested-dispatch seam runs tool calls exactly as an execute_code RPC does: same
hooks, same identity, same budget, same refusals. It adds no dispatch path of its own."""

import json
from unittest.mock import patch

import pytest

from tools.code_execution_rpc import NEVER_NESTABLE, NestedDispatch
from tools.calls import handle_function_call


@pytest.fixture
def note(tmp_path):
    path = tmp_path / "note.txt"
    path.write_text("hello\n", encoding="utf-8")
    return path


def _deny(tool):
    def hook(tool_name, args, **kwargs):
        return (f"policy denied {tool_name}", None) if tool_name == tool else (None, None)
    return hook


@pytest.mark.parametrize("denied", [True, False], ids=["deny", "allow"])
def test_nested_call_denied_iff_direct_call_denied(note, denied):
    hook = _deny("read_file") if denied else _deny("nothing")
    with patch("hermes_cli.plugins._dispatch_pre_tool_call_hooks", side_effect=hook):
        direct = json.loads(handle_function_call("read_file", {"path": str(note)}, task_id="t"))
        with NestedDispatch("t") as nested:
            seamed = json.loads(nested.call("read_file", {"path": str(note)}))
    assert ("error" in direct) is ("error" in seamed) is denied
    if denied:
        assert direct["error"] == seamed["error"]


def test_nested_call_fires_post_tool_call_with_the_turn_identity(note):
    seen = []
    with (
        patch("hermes_cli.lifecycle.has_hook", return_value=True),
        patch("hermes_cli.lifecycle.invoke_hook", side_effect=lambda name, **kw: seen.append((name, kw)) or []),
    ):
        with NestedDispatch("t", session_id="s", turn_id="u", conversation_id="c") as nested:
            nested.call("read_file", {"path": str(note)})
    post = [kw for name, kw in seen if name == "post_tool_call" and kw.get("tool_name") == "read_file"]
    assert len(post) == 1
    assert (post[0]["session_id"], post[0]["turn_id"]) == ("s", "u")


def test_refused_calls_do_not_consume_budget(note):
    with NestedDispatch("t", max_tool_calls=1) as nested:
        assert "error" in json.loads(nested.call("send_message", {}))
        assert "error" in json.loads(nested.call("delegate_task", {}))
        assert nested.tool_calls_made == 0
        assert "content" in json.loads(nested.call("read_file", {"path": str(note)}))
        assert nested.tool_calls_made == 1
        assert "limit reached" in json.loads(nested.call("read_file", {"path": str(note)}))["error"]
        assert nested.tool_calls_made == 1


@pytest.mark.parametrize("tool", sorted(NEVER_NESTABLE))
def test_never_nestable_even_when_the_caller_allows_it(tool):
    assert {"delegate_task", "execute_code"} <= NEVER_NESTABLE
    with patch("tools.calls.handle_function_call") as dispatched:
        with NestedDispatch("t", allowed_tools={tool, "read_file"}) as nested:
            result = json.loads(nested.call(tool, {}))
    assert "not available" in result["error"]
    dispatched.assert_not_called()


def test_a_late_call_after_close_is_refused(note):
    nested = NestedDispatch("t")
    nested.close()
    assert "No active execute_code cell" in json.loads(nested.call("read_file", {"path": str(note)}))["error"]


def test_plugin_context_exposes_the_seam_not_a_second_path(note):
    from hermes_cli.plugins_context import PluginContext
    with patch("tools.calls.handle_function_call", return_value='{"ok": true}') as dispatched:
        ctx = object.__new__(PluginContext)  # the seam reads no instance state
        with ctx.nested_dispatch("t", session_id="s") as nested:
            assert nested.call("read_file", {"path": str(note)}) == '{"ok": true}'
    assert dispatched.call_args.kwargs["session_id"] == "s"
