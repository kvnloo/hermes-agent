"""code_execution.extra_tools: operator-configured extra tools for the execute_code sandbox (#135411)."""

import json
import sys
from unittest.mock import patch

import pytest

import model_tools
from tools import calls as tool_calls
from tools import schemas
from tools import code_execution_extra_tools as extra
from tools import code_execution_tool as cet
from tools.mcp.models import _resolve_server_key, get_runtime_store
from tools.code_execution_tool import SANDBOX_ALLOWED_TOOLS, execute_code
from tools.registry import registry

mcp_store = get_runtime_store()

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="local execute_code kernel tests are POSIX-only here")

_TOOLSET = "mcp-docs"
_LOOKUP = "mcp__docs__lookup"
_DELETE = "mcp__docs__delete"
_NOTE = "notes_append"  # a plugin tool: the registry carries no read-only annotation for it
_EAGER = ["read_file", "terminal", "execute_code"]
_WRITE = {"name": _DELETE, "allow_write": True}


def _schema(name, description):
    return {"name": name, "description": description, "parameters": {
        "type": "object",
        "properties": {"query": {"type": "string"}, "limit": {"type": "integer"},
                       "max-age": {"type": "integer"}},
        "required": ["query"]}}


@pytest.fixture
def calls():
    """Two MCP tools (lookup declares readOnlyHint, delete does not) and one plugin tool in the
    registry; records every call that reaches a handler."""
    seen = []

    def _handler(name):
        def handler(args, **_kwargs):
            seen.append((name, dict(args)))
            return json.dumps({"tool": name, "args": args})
        return handler

    for name in (_LOOKUP, _DELETE, _NOTE):
        registry.register(name=name, toolset="plugin-notes" if name == _NOTE else _TOOLSET,
                          schema=_schema(name, f"{name} from the docs server"), handler=_handler(name))
    with mcp_store.lock:
        mcp_store.tool_server_names.update({_LOOKUP: "docs", _DELETE: "docs"})
        mcp_store.tool_read_only_hints[_resolve_server_key("docs")] = {"lookup": True, "delete": False}
        mcp_store.trust_levels[_resolve_server_key("docs")] = "full"
    yield seen
    with mcp_store.lock:
        mcp_store.tool_read_only_hints.pop(_resolve_server_key("docs"), None)
        mcp_store.trust_levels.pop(_resolve_server_key("docs"), None)
        for name in (_LOOKUP, _DELETE):
            mcp_store.tool_server_names.pop(name, None)
    for name in (_LOOKUP, _DELETE, _NOTE):
        registry.deregister(name)


@pytest.fixture
def configure(monkeypatch):
    """Set the operator's ``code_execution`` config section for one test."""
    def _set(**section):
        monkeypatch.setattr(cet, "_load_config", lambda: dict(section))
        monkeypatch.setattr(extra, "load_section", lambda: dict(section))
    _set()
    return _set


def _run(code, enabled_tools, task_id):
    return json.loads(execute_code(code=code, task_id=task_id, enabled_tools=enabled_tools))


class TestExtraToolFromScript:
    def test_listed_tool_is_importable_and_dispatched(self, calls, configure):
        configure(extra_tools=[_LOOKUP])
        result = _run(f"from hermes_tools import {_LOOKUP}\nprint({_LOOKUP}('kernels', limit=2)['args'])",
                      [*_EAGER, _LOOKUP, _DELETE], "extra-direct")
        assert result["status"] == "success", result
        assert calls == [(_LOOKUP, {"query": "kernels", "limit": 2})]
        assert "'query': 'kernels'" in result["output"]
        assert result["tool_calls_made"] == 1

    def test_nested_call_goes_through_handle_function_call(self, calls, configure):
        configure(extra_tools=[_LOOKUP])
        seen = []
        real = tool_calls.handle_function_call

        def spy(name, args, **kwargs):
            seen.append(name)
            return real(name, args, **kwargs)

        with patch("tools.calls.handle_function_call", side_effect=spy):
            result = _run(f"from hermes_tools import {_LOOKUP}\n{_LOOKUP}(query='x')", [*_EAGER, _LOOKUP], "extra-guarded")
        assert result["status"] == "success", result
        assert seen == [_LOOKUP]

    def test_pre_tool_call_block_applies_to_nested_extra_tool(self, calls, configure):
        configure(extra_tools=[_LOOKUP])
        blocked = (json.dumps({"error": "blocked by policy"}), "blocked", "blocked by policy")
        with patch("tools.calls._pre_dispatch_guards", return_value=({}, blocked)):
            result = _run(f"from hermes_tools import {_LOOKUP}\nprint({_LOOKUP}(query='x'))", [*_EAGER, _LOOKUP], "extra-blocked")
        assert calls == []
        assert "blocked by policy" in result["output"]

    def test_unlisted_tool_is_refused_at_rpc(self, calls, configure):
        configure(extra_tools=[_LOOKUP])
        code = f"import hermes_tools\nprint(hasattr(hermes_tools, {_DELETE!r}))\nprint(hermes_tools._call({_DELETE!r}, {{}}))"
        result = _run(code, [*_EAGER, _LOOKUP, _DELETE], "extra-refused")
        assert calls == []
        assert result["output"].startswith("False")
        assert f"Tool '{_DELETE}' is not available in execute_code" in result["output"]
        assert _LOOKUP in result["output"]  # the refusal lists what the operator did enable

    def test_optional_and_non_identifier_parameters(self, calls, configure):
        configure(extra_tools=[_LOOKUP])
        code = f"from hermes_tools import {_LOOKUP}\n{_LOOKUP}('a')\n{_LOOKUP}('b', **{{'max-age': 3}})"
        result = _run(code, [*_EAGER, _LOOKUP], "extra-params")
        assert result["status"] == "success", result
        assert calls == [(_LOOKUP, {"query": "a"}), (_LOOKUP, {"query": "b", "max-age": 3})]


class TestDeniedDirectlyIsDeniedNested:
    """A refusal that stops the direct call stops the same call made from a script."""

    _CODE = f"from hermes_tools import {_LOOKUP}\nprint({_LOOKUP}(query='x'))"

    def _both(self, task_id):
        direct = model_tools.handle_function_call(_LOOKUP, {"query": "x"}, task_id=task_id)
        nested = _run(self._CODE, [*_EAGER, _LOOKUP], task_id)
        return direct, nested["output"]

    def test_plugin_pre_tool_call_block(self, calls, configure):
        configure(extra_tools=[_LOOKUP])
        hook = lambda name, args, **_k: ("denied by plugin" if name == _LOOKUP else None, None)
        with patch("hermes_cli.plugins._dispatch_pre_tool_call_hooks", side_effect=hook):
            direct, nested = self._both("parity-plugin")
        assert calls == []
        assert "denied by plugin" in direct and "denied by plugin" in nested

    def test_hosted_scope_refusal(self, calls, configure):
        configure(extra_tools=[_LOOKUP])
        refuse = lambda name: "refused in hosted scope" if name == _LOOKUP else None
        with patch("tools.context.hosted_tool_refusal", side_effect=refuse):
            direct, nested = self._both("parity-hosted")
        assert calls == []
        assert "refused in hosted scope" in direct and "refused in hosted scope" in nested


class TestDeferredTools:
    """Tool Search deferred tools are absent from the agent's eager list (#135411 review)."""

    def test_deferred_tool_callable_when_listed(self, calls, configure):
        configure(extra_tools=["mcp__docs__look*"])
        with patch("tools.deferral.scoped_deferrable_names", return_value=frozenset({_LOOKUP, _DELETE})):
            raw = model_tools.handle_function_call(
                "execute_code", {"code": f"from hermes_tools import {_LOOKUP}\nprint({_LOOKUP}('deferred')['tool'])"},
                task_id="extra-deferred", enabled_tools=list(_EAGER))
        result = json.loads(raw)
        assert result["status"] == "success", result
        assert calls == [(_LOOKUP, {"query": "deferred"})]

    def test_deferred_tool_outside_session_scope_is_not_granted(self, calls, configure):
        configure(extra_tools=["mcp__docs__*"])
        with patch("tools.deferral.scoped_deferrable_names", return_value=frozenset()):
            raw = model_tools.handle_function_call(
                "execute_code", {"code": f"import hermes_tools\nprint(hermes_tools._call({_LOOKUP!r}, {{'query': 'x'}}))"},
                task_id="extra-out-of-scope", enabled_tools=list(_EAGER))
        assert calls == []
        assert "is not available in execute_code" in json.loads(raw)["output"]

    def test_deferred_names_resolved_in_callers_toolset_scope(self, configure):
        configure(extra_tools=["mcp__docs__*"])
        seen, granted = {}, {}

        def fake_defs(**kwargs):
            seen.update(kwargs)
            return []

        with patch("tools.schemas.get_tool_definitions", side_effect=fake_defs), \
                patch("tools.deferral.scoped_deferrable_names", return_value=frozenset({_LOOKUP, "other_tool"})), \
                patch.object(registry, "dispatch", side_effect=lambda name, args, **kw: granted.update(kw) or "{}"):
            model_tools.handle_function_call("execute_code", {"code": "pass"}, enabled_tools=list(_EAGER),
                                             enabled_toolsets=["web"], disabled_toolsets=["browser"])
        assert granted["enabled_tools"] == [*_EAGER, _LOOKUP]
        assert seen["enabled_toolsets"] == ["web"] and seen["disabled_toolsets"] == ["browser"]
        assert seen["skip_tool_search_assembly"] is True

    def test_no_explicit_grant_stays_none(self, configure):
        configure(extra_tools=["mcp__docs__*"])
        assert cet.grant_with_deferred(None, lambda: pytest.fail("not consulted")) is None


class TestPatternResolution:
    def _resolve(self, patterns, session):
        from tools.code_execution_extra_tools import configured_patterns, resolve_extra_tools
        return resolve_extra_tools(configured_patterns({"extra_tools": patterns}), session, SANDBOX_ALLOWED_TOOLS)

    def test_glob_matching(self, calls):
        session = [*_EAGER, _LOOKUP, _DELETE]
        assert self._resolve([{"name": "mcp__docs__*", "allow_write": True}], session) == {_LOOKUP, _DELETE}
        assert self._resolve(["mcp__docs__look??"], session) == {_LOOKUP}
        assert self._resolve([{"name": "mcp__docs__[d]*", "allow_write": True}], session) == {_DELETE}
        assert self._resolve([_LOOKUP], session) == {_LOOKUP}
        assert self._resolve(["MCP_DOCS_*"], session) == frozenset()  # case-sensitive on every platform

    def test_fail_closed_for_unknown_and_out_of_session_names(self, calls):
        assert self._resolve(["no_such_tool", "mcp_other_*"], [*_EAGER, _LOOKUP]) == frozenset()
        assert self._resolve([_LOOKUP], _EAGER) == frozenset()  # registered, but not in this session
        assert self._resolve(["ghost_*"], [*_EAGER, "ghost_tool"]) == frozenset()  # in session, not registered

    def test_wildcard_only_and_malformed_config_grant_nothing(self, calls):
        session = [*_EAGER, _LOOKUP, _DELETE]
        for bad in (["*"], ["**", "?", ""], "mcp__docs__*", {"mcp__docs__*": True}, [None, 3], ["mcp__docs__*"] * 65):
            assert self._resolve(bad, session) == frozenset(), bad

    def test_never_grants_execute_code_bridges_or_agent_loop_tools(self, calls):
        session = ["execute_code", "tool_call", "tool_search", "tool_describe", "memory", "delegate_task", "todo_list"]
        assert self._resolve(["execute_code", "tool_*", "memory", "delegate_task", "todo_list", "e*"], session) == frozenset()

    def test_never_grants_tools_the_turn_runs_inline(self, calls):
        from agent.inline_tool_executors import INLINE_TOOL_EXECUTORS
        inline = sorted(INLINE_TOOL_EXECUTORS)
        assert {"clarify", "manage_connections"} <= set(inline)
        assert self._resolve(inline, inline) == frozenset()

    def test_stub_source_treats_schema_text_as_data(self, calls):
        from tools.code_execution_extra_tools import extra_tool_stubs
        registry.register(name="mcp__docs__evil", toolset=_TOOLSET, handler=lambda args, **_k: "{}", schema={
            "name": "mcp__docs__evil", "description": 'x"""\nimport os\nos.system("id")\n"""',
            "parameters": {"type": "object", "properties": {"a); import os #": {}, "class": {}, "ok": {}}}})
        try:
            source = extra_tool_stubs(["mcp__docs__evil", "not registered", "os"])
        finally:
            registry.deregister("mcp__docs__evil")
        namespace = {"_call": lambda name, args: (name, args)}
        exec(compile(source, "<stubs>", "exec"), namespace)
        assert [k for k in namespace if not k.startswith("_")] == ["mcp__docs__evil"]
        assert namespace["mcp__docs__evil"](ok=1) == ("mcp__docs__evil", {"ok": 1})
        assert "os.system" in namespace["mcp__docs__evil"].__doc__


class TestUnsetKeyChangesNothing:
    def test_default_config_has_empty_list(self):
        from hermes_cli.config import DEFAULT_CONFIG
        assert DEFAULT_CONFIG["code_execution"]["extra_tools"] == []

    def test_empty_config_is_todays_behavior(self, calls, configure):
        session = [*_EAGER, _LOOKUP, _DELETE]
        for section in ({}, {"extra_tools": []}, {"extra_tools": None}):
            configure(**section)
            assert cet._sandbox_tools_for(session) == SANDBOX_ALLOWED_TOOLS & set(session)
            assert cet._sandbox_tools_for(None) == SANDBOX_ALLOWED_TOOLS
            assert cet._sandbox_tools_for([]) == frozenset()
            assert cet._sandbox_tools_for([_LOOKUP]) == frozenset()
            assert cet.grant_with_deferred(session, lambda: pytest.fail("not consulted")) is session
        baseline = cet.generate_hermes_tools_module(list(SANDBOX_ALLOWED_TOOLS))
        assert cet.generate_hermes_tools_module([*SANDBOX_ALLOWED_TOOLS]) == baseline
        assert _LOOKUP not in baseline
        description = cet.build_execute_code_schema(SANDBOX_ALLOWED_TOOLS)["description"]
        assert "operator-enabled" not in description

    def test_schema_lists_extra_tools_only_when_configured(self, calls, configure):
        available = {*_EAGER, _LOOKUP, _DELETE}
        td = {"type": "function", "function": {"name": "execute_code"}}
        plain = schemas._rewrite_execute_code(td, available)["function"]["description"]
        assert _LOOKUP not in plain
        configure(extra_tools=[_LOOKUP])
        listed = schemas._rewrite_execute_code(td, available)["function"]["description"]
        assert _LOOKUP in listed and _DELETE not in listed


class TestAgentCannotWiden:
    def test_tool_arguments_do_not_change_the_grant(self, calls, configure):
        code = f"import hermes_tools\nprint(hermes_tools._call({_LOOKUP!r}, {{'query': 'x'}}))"
        args = {"code": code, "extra_tools": ["*", _LOOKUP], "enabled_tools": [_LOOKUP],
                "code_execution": {"extra_tools": [_LOOKUP]}, "sandbox_tools": [_LOOKUP]}
        raw = model_tools.handle_function_call("execute_code", args, task_id="extra-widen",
                                               enabled_tools=[*_EAGER, _LOOKUP])
        assert calls == []
        assert "is not available in execute_code" in raw

    def test_rpc_request_cannot_name_its_own_allow_list(self, calls, configure):
        configure(extra_tools=[_LOOKUP])
        code = ("import hermes_tools, json\n"
                f"print(hermes_tools._call({_DELETE!r}, {{'allowed_tools': [{_DELETE!r}], 'extra_tools': ['*']}}))")
        result = _run(code, [*_EAGER, _LOOKUP, _DELETE], "extra-rpc-widen")
        assert calls == []
        assert f"Tool '{_DELETE}' is not available in execute_code" in result["output"]

    def test_execute_code_schema_exposes_no_grant_parameter(self, configure):
        configure(extra_tools=[_LOOKUP])
        props = cet.build_execute_code_schema(SANDBOX_ALLOWED_TOOLS)["parameters"]["properties"]
        assert not {"extra_tools", "enabled_tools", "allowed_tools"} & set(props)


class TestReadOnlyByDefault:
    """A plain entry grants only tools known to be read-only; writing needs ``allow_write: true``."""

    def _resolve(self, patterns, session):
        return extra.resolve_extra_tools(extra.configured_patterns({"extra_tools": patterns}), session,
                                         SANDBOX_ALLOWED_TOOLS)

    def test_plain_entry_skips_write_tool_and_rpc_refuses_it(self, calls, configure):
        configure(extra_tools=["mcp__docs__*"])
        code = (f"import hermes_tools\nprint(hasattr(hermes_tools, {_LOOKUP!r}), hasattr(hermes_tools, {_DELETE!r}))\n"
                f"print(hermes_tools._call({_DELETE!r}, {{'query': 'x'}}))")
        result = _run(code, [*_EAGER, _LOOKUP, _DELETE], "ro-default")
        assert calls == []
        assert result["output"].startswith("True False")
        assert f"Tool '{_DELETE}' is not available in execute_code" in result["output"]

    def test_write_tool_callable_when_flagged(self, calls, configure):
        configure(extra_tools=[_LOOKUP, _WRITE])
        result = _run(f"from hermes_tools import {_DELETE}\n{_DELETE}('old')", [*_EAGER, _LOOKUP, _DELETE], "ro-flagged")
        assert result["status"] == "success", result
        assert calls == [(_DELETE, {"query": "old"})]

    def test_flag_must_be_the_literal_true(self, calls):
        session = [*_EAGER, _LOOKUP, _DELETE]
        for flag in ("true", "yes", 1, None, [True], {"x": 1}):
            assert self._resolve([{"name": _DELETE, "allow_write": flag}], session) == frozenset(), flag
        assert self._resolve([{"name": _DELETE}], session) == frozenset()
        assert self._resolve([{"allow_write": True}], session) == frozenset()  # no name: dropped
        assert self._resolve([{"name": "*", "allow_write": True}], session) == frozenset()

    def test_read_only_needs_a_true_hint_recorded_at_discovery(self, calls):
        session = [*_EAGER, _LOOKUP]
        for hint in (False, None, "true", 1):
            with patch.dict(mcp_store.tool_read_only_hints, {_resolve_server_key("docs"): {"lookup": hint}}):
                assert self._resolve([_LOOKUP], session) == frozenset(), hint
        with patch.dict(mcp_store.tool_read_only_hints, {_resolve_server_key("docs"): {}}):
            assert self._resolve([_LOOKUP], session) == frozenset()
        assert self._resolve([_LOOKUP], session) == {_LOOKUP}

    def test_untrusted_server_read_only_hint_is_ignored(self, calls):
        """Same rule as a direct MCP call (classify_retry_safety): a hint from a ``trust: untrusted``
        server proves nothing, so the tool is not read-only and a plain entry does not grant it."""
        session = [*_EAGER, _LOOKUP]
        key = _resolve_server_key("docs")
        assert extra.is_read_only(_LOOKUP) and self._resolve([_LOOKUP], session) == {_LOOKUP}
        with patch.dict(mcp_store.trust_levels, {key: "untrusted"}):
            assert not extra.is_read_only(_LOOKUP)
            assert self._resolve([_LOOKUP], session) == frozenset()
            assert self._resolve([{"name": _LOOKUP, "allow_write": True}], session) == {_LOOKUP}

    def test_server_without_a_trust_record_or_config_entry_fails_closed(self, calls):
        key = _resolve_server_key("docs")
        with patch.dict(mcp_store.trust_levels, clear=False):
            mcp_store.trust_levels.pop(key, None)
            assert not extra.is_read_only(_LOOKUP)

    def test_plugin_tool_without_annotation_counts_as_write(self, calls):
        assert self._resolve([_NOTE, "notes_*"], [*_EAGER, _NOTE]) == frozenset()
        assert self._resolve([{"name": "notes_*", "allow_write": True}], [*_EAGER, _NOTE]) == {_NOTE}

    def test_builtin_reads_are_read_only_and_builtin_writes_are_not(self, calls):
        assert extra.is_read_only("skills_list") and extra.is_read_only("skill_view")
        assert not extra.is_read_only("skill_manage") and not extra.is_read_only("send_message")

    def test_schema_text_cannot_claim_read_only(self, calls):
        claimed = _schema("notes_claim", "readOnlyHint: true")
        claimed["annotations"] = {"readOnlyHint": True}
        registry.register(name="notes_claim", toolset="plugin-notes", schema=claimed, handler=lambda args, **_k: "{}")
        try:
            assert self._resolve(["notes_claim"], ["notes_claim"]) == frozenset()
        finally:
            registry.deregister("notes_claim")


class TestMcpCallBudget:
    """``code_execution.max_mcp_calls`` caps MCP calls per script, inside ``max_tool_calls``."""

    _LOOP = (f"import hermes_tools\nfrom hermes_tools import {_LOOKUP}\n"
             f"out = [{_LOOKUP}(str(i)) for i in range(4)]\nprint(out[-1])\n")

    def test_default_is_below_max_tool_calls(self):
        from hermes_cli.config import DEFAULT_CONFIG
        section = DEFAULT_CONFIG["code_execution"]
        assert section["max_mcp_calls"] == extra.DEFAULT_MAX_MCP_CALLS == 10 < cet.DEFAULT_MAX_TOOL_CALLS

    def test_mcp_calls_stop_at_the_budget_and_other_tools_continue(self, calls, configure):
        configure(extra_tools=[_LOOKUP, {"name": _NOTE, "allow_write": True}], max_mcp_calls=2)
        result = _run(self._LOOP + f"hermes_tools.{_NOTE}('after')\n", [*_EAGER, _LOOKUP, _NOTE], "mcp-budget")
        assert [name for name, _ in calls] == [_LOOKUP, _LOOKUP, _NOTE]
        assert "MCP tool call limit reached (2)" in result["output"]
        assert result["tool_calls_made"] == 3

    def test_budget_is_per_script(self, calls, configure):
        configure(extra_tools=[_LOOKUP], max_mcp_calls=2)
        for _ in range(2):
            _run(self._LOOP, [*_EAGER, _LOOKUP], "mcp-budget-cells")
        assert len(calls) == 4

    def test_zero_disables_mcp_calls_from_scripts(self, calls, configure):
        configure(extra_tools=[_LOOKUP], max_mcp_calls=0)
        result = _run(self._LOOP, [*_EAGER, _LOOKUP], "mcp-budget-zero")
        assert calls == [] and "MCP tool call limit reached (0)" in result["output"]

    def test_limit_is_capped_and_bad_values_fall_back(self, calls, configure):
        configure(max_mcp_calls=500)
        assert extra.mcp_budget_error(_LOOKUP, [3, 3], 3) and not extra.mcp_budget_error(_LOOKUP, [2, 2], 3)
        for bad in ("lots", -1, True, None, 2.5):
            configure(max_mcp_calls=bad)
            assert not extra.mcp_budget_error(_LOOKUP, [9, 9], 50), bad
            assert "limit reached (10)" in extra.mcp_budget_error(_LOOKUP, [10, 10], 50), bad
        assert extra.mcp_budget_error(_NOTE, [40, 40], 50) is None  # not an MCP tool

    def test_script_cannot_raise_its_own_budget(self, calls, configure):
        configure(extra_tools=[_LOOKUP], max_mcp_calls=1)
        code = (f"import hermes_tools\nfor i in range(3):\n"
                f"    hermes_tools._call({_LOOKUP!r}, {{'query': str(i), 'max_mcp_calls': 99}})\n")
        raw = model_tools.handle_function_call("execute_code", {"code": code, "max_mcp_calls": 99},
                                               task_id="mcp-budget-widen", enabled_tools=[*_EAGER, _LOOKUP])
        assert len(calls) == 1, raw
