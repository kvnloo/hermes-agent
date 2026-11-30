"""Operator-configured extra tools for the execute_code sandbox (``code_execution.extra_tools``).

The built-in sandbox surface is ``SANDBOX_ALLOWED_TOOLS``. An operator may add more tools by
listing names or fnmatch globs in config.yaml; nothing the model sends (tool arguments, script
text, RPC payloads) takes part in the resolution. A pattern only ever selects tools that are
already in the calling session's surface (eager tools plus the Tool Search deferred catalog),
so the key can never grant a tool the session could not call directly, and every nested call
still goes through ``model_tools.handle_function_call`` like a direct one.
"""

import fnmatch
import keyword
import logging
from collections.abc import Callable, Iterable
from typing import Any, Optional

from agent.inline_tool_executors import INLINE_TOOL_EXECUTORS
from tools import tool_search
from tools.connectors.gateway.names import is_connector_name
from tools.registry import registry
from tools.tool_search_catalog import BRIDGE_TOOL_NAMES

logger = logging.getLogger("tools.code_execution_tool")

CONFIG_KEY = "extra_tools"
# Names the generated hermes_tools module already binds; a tool with one of these names would
# shadow the transport or a helper, so it is refused instead of generated.
_RESERVED_STUB_NAMES = frozenset({
    "json", "os", "socket", "shlex", "tempfile", "threading", "time", "json_parse", "shell_quote", "retry",
})
_MAX_PATTERNS = 64
_MAX_LISTED_NAMES = 40
_DOC_CLIP = 300
# Never granted, whatever the patterns say: execute_code itself (no nested kernels), the Tool
# Search bridges (they would reach the whole deferred catalog), and every tool the agent turn runs
# through its own inline executor (memory, clarify, delegate_task, todo_list, session_search, GUI
# surfaces): a nested call dispatches through the registry and would skip that executor.
_NEVER_EXTRA = frozenset({"execute_code"}) | BRIDGE_TOOL_NAMES | frozenset(INLINE_TOOL_EXECUTORS)


def configured_patterns(cfg: Any) -> tuple[str, ...]:
    """Patterns from the ``code_execution`` config section. Fail closed: anything but a list of
    strings yields no patterns, and a pattern made only of wildcards is dropped, so a typo cannot
    expose the whole session surface."""
    raw = cfg.get(CONFIG_KEY) if isinstance(cfg, dict) else None
    if not raw:
        return ()
    if not isinstance(raw, (list, tuple)) or len(raw) > _MAX_PATTERNS:
        logger.warning("Ignoring code_execution.%s: expected a list of at most %d tool names or globs",
                       CONFIG_KEY, _MAX_PATTERNS)
        return ()
    patterns = []
    for item in raw:
        text = item.strip() if isinstance(item, str) else ""
        if not text.strip("*?"):
            logger.warning("Ignoring code_execution.%s entry %r: name a tool or a prefix glob", CONFIG_KEY, item)
            continue
        patterns.append(text)
    return tuple(dict.fromkeys(patterns))


def _stub_safe(name: str) -> bool:
    return (name.isidentifier() and not keyword.iskeyword(name) and not name.startswith("_")
            and name not in _RESERVED_STUB_NAMES)


def resolve_extra_tools(patterns: Iterable[str], session_tools: Iterable[str], builtin: frozenset) -> frozenset:
    """Session tools selected by *patterns*, excluding *builtin* sandbox tools. A name is granted
    only when it is in *session_tools*, matches a pattern, is registered (so the nested dispatch
    can run it) and can be bound as a Python function; everything else is refused."""
    patterns = tuple(patterns)
    if not patterns:
        return frozenset()
    granted = set()
    for name in session_tools:
        if not isinstance(name, str) or name in builtin or name in _NEVER_EXTRA or is_connector_name(name):
            continue
        if not any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns):
            continue
        if not _stub_safe(name) or registry.get_entry(name) is None:
            logger.debug("code_execution.%s: %r matched but cannot be exposed to execute_code", CONFIG_KEY, name)
            continue
        granted.add(name)
    return frozenset(granted)


def with_deferred_extra_tools(enabled_tools: Optional[list[str]], patterns: Iterable[str],
                              tool_defs: Callable[[], list]) -> Optional[list[str]]:
    """*enabled_tools* plus the Tool Search deferred names that match *patterns*. ``tool_defs``
    returns the pre-assembly tool definitions of the caller's toolset scope.

    The agent's eager tool list leaves deferred MCP/plugin tools out, so intersecting the
    patterns with it alone would silently drop exactly those tools. ``tool_defs`` is only
    called when patterns are configured and the caller passed an explicit grant, so an unset key
    or a caller without a session surface keeps the grant unchanged."""
    patterns = tuple(patterns)
    if enabled_tools is None or not patterns:
        return enabled_tools
    try:
        deferred = [name for name in sorted(tool_search.scoped_deferrable_names(tool_defs() or []))
                    if any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)]
    except Exception:
        logger.debug("Could not resolve deferred tools for code_execution.%s", CONFIG_KEY, exc_info=True)
        return enabled_tools
    return list(dict.fromkeys([*enabled_tools, *deferred]))


def _schema_params(name: str) -> tuple[list[str], list[str], str]:
    """(required, optional, description) of a registered tool, keeping only parameter names that
    are usable as Python keyword parameters; the rest stay reachable through ``**_more``."""
    schema = registry.get_schema(name)
    schema = schema if isinstance(schema, dict) else {}
    params = schema.get("parameters")
    params = params if isinstance(params, dict) else {}
    props = params.get("properties")
    declared = params.get("required")
    declared = declared if isinstance(declared, list) else []
    usable = [p for p in (props if isinstance(props, dict) else {}) if isinstance(p, str) and p.isidentifier()
              and not keyword.iskeyword(p) and not p.startswith("_")]
    required = [p for p in usable if p in declared]
    optional = [p for p in usable if p not in declared]
    return required, optional, str(schema.get("description") or "")


def extra_tool_stubs(names: Iterable[str]) -> str:
    """hermes_tools source for *names*, generated from each tool's registered JSON schema.
    Required parameters are positional, optional ones default to None and are left out of the
    call when unset so the tool's own defaults apply. Names without a registered schema get no
    stub. Every schema-derived string enters the source through ``repr``."""
    chunks = []
    for name in sorted(set(names)):
        if not _stub_safe(name) or registry.get_entry(name) is None:
            continue
        required, optional, description = _schema_params(name)
        signature = ", ".join([*required, *(f"{p}=None" for p in optional), "**_more"])
        doc = f"{name}({signature}) - {' '.join(description.split())[:_DOC_CLIP]}"
        required_items = ", ".join(f"{p!r}: {p}" for p in required)
        optional_items = ", ".join(f"{p!r}: {p}" for p in optional)
        chunks.append(
            f"def {name}({signature}):\n    {doc!r}\n"
            f"    _args = {{{required_items}}}\n"
            f"    _args.update({{k: v for k, v in {{{optional_items}}}.items() if v is not None}})\n"
            f"    _args.update(_more)\n    return _call({name!r}, _args)\n")
    return "\n".join(chunks)


def extra_tools_doc_line(names: Iterable[str]) -> str:
    """One name-only line for the execute_code description (no per-tool schema text, so the
    prompt cost stays flat however many tools an operator lists). Empty when there are none."""
    listed = sorted(set(names))
    if not listed:
        return ""
    shown = ", ".join(listed[:_MAX_LISTED_NAMES])
    more = f", and {len(listed) - _MAX_LISTED_NAMES} more" if len(listed) > _MAX_LISTED_NAMES else ""
    return (f"\n  Also importable (operator-enabled; keyword arguments as in each tool's own schema, "
            f"help(fn) prints them): {shown}{more}")
