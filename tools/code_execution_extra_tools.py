"""Operator-configured extra tools for the execute_code sandbox (``code_execution.extra_tools``).

The built-in sandbox surface is ``SANDBOX_ALLOWED_TOOLS``. An operator may add more tools by
listing names or fnmatch globs in config.yaml; nothing the model sends (tool arguments, script
text, RPC payloads) takes part in the resolution. A pattern only ever selects tools that are
already in the calling session's surface (eager tools plus the Tool Search deferred catalog),
so the key can never grant a tool the session could not call directly, and every nested call
still goes through ``model_tools.handle_function_call`` like a direct one.

Read-only by default: a plain entry grants only tools known to be read-only (``is_read_only``);
a server's ``readOnlyHint`` counts only when its ``trust`` is not ``untrusted``.
A tool that may write is granted only by an entry that says so, ``{name: ..., allow_write: true}``.
MCP calls made from one script are also capped by ``code_execution.max_mcp_calls``.
"""

import fnmatch
import keyword
import logging
from collections.abc import Callable, Iterable
from typing import Any, Optional

from agent.inline_tool_executors import INLINE_TOOL_EXECUTORS
from agent.tool_guardrails import IDEMPOTENT_TOOL_NAMES
from tools import deferral
from tools.connectors.gateway.names import is_connector_name
from tools.mcp.schema import mcp_prefixed_tool_name
from tools.mcp.models import _resolve_server_key, get_runtime_store
from tools.mcp.policy import RetrySafety, classify_retry_safety
from tools.registry import registry
from tools.tool_search_catalog import BRIDGE_TOOL_NAMES

logger = logging.getLogger("tools.code_execution_tool")
_mcp_store = get_runtime_store()

CONFIG_KEY = "extra_tools"
WRITE_FLAG = "allow_write"
MCP_BUDGET_KEY = "max_mcp_calls"
DEFAULT_MAX_MCP_CALLS = 10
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


def load_section() -> dict:
    """Effective ``code_execution`` config section (defaults + user file + managed overlay)."""
    try:
        # health: allow PLC0415 -- this module loads at tool discovery, before the config layer may
        from hermes_cli.config import load_config_readonly
        cfg = load_config_readonly().get("code_execution", {})
        return cfg if isinstance(cfg, dict) else {}
    except Exception:  # health: allow BLE001 -- an unreadable config means no extra tools, default budget
        return {}


def configured_patterns(cfg: Any) -> tuple[tuple[str, bool], ...]:
    """``(pattern, allow_write)`` pairs from the ``code_execution`` config section. An entry is a
    name/glob string (read-only tools only) or ``{name: ..., allow_write: true}``. Fail closed:
    anything but a list yields nothing, a malformed entry is dropped, ``allow_write`` counts only
    as the literal ``true``, and a pattern made only of wildcards is dropped so a typo cannot
    expose the whole session surface."""
    raw = cfg.get(CONFIG_KEY) if isinstance(cfg, dict) else None
    if not raw:
        return ()
    if not isinstance(raw, (list, tuple)) or len(raw) > _MAX_PATTERNS:
        logger.warning("Ignoring code_execution.%s: expected a list of at most %d tool names or globs",
                       CONFIG_KEY, _MAX_PATTERNS)
        return ()
    patterns: dict[str, bool] = {}
    for item in raw:
        name, allow_write = (item.get("name"), item.get(WRITE_FLAG) is True) if isinstance(item, dict) else (item, False)
        text = name.strip() if isinstance(name, str) else ""
        if not text.strip("*?"):
            logger.warning("Ignoring code_execution.%s entry %r: name a tool or a prefix glob", CONFIG_KEY, item)
            continue
        patterns[text] = patterns.get(text, False) or allow_write
    return tuple(patterns.items())


def is_read_only(name: str) -> bool:
    """True only for a tool known not to change anything: a built-in the agent already treats as
    an idempotent read, or an MCP tool whose ``readOnlyHint: true`` was recorded at discovery on a
    server that is not ``trust: untrusted`` (the same rule ``classify_retry_safety`` applies to
    direct MCP calls). Everything else (plugin tools included: the registry carries no such
    annotation) counts as write-capable."""
    if name in IDEMPOTENT_TOOL_NAMES:
        return True
    with _mcp_store.lock:
        server = _mcp_store.tool_server_names.get(name)
        if not server:
            return False
        hints = dict(_mcp_store.tool_read_only_hints.get(_resolve_server_key(server), {}))
    return any(
        hint is True and mcp_prefixed_tool_name(server, raw) == name
        and classify_retry_safety(server, raw) is RetrySafety.SAFE_READ_ONLY
        for raw, hint in hints.items()
    )


def is_mcp_tool(name: str) -> bool:
    return str(registry.get_toolset_for_tool(name) or "").startswith("mcp-")


def mcp_budget_error(tool_name: str, counter: list, max_tool_calls: int) -> Optional[str]:
    """Refusal text when *tool_name* is an MCP tool and this run's MCP sub-budget is spent.
    ``counter`` is the run's ``[total]`` call counter; MCP calls are kept in a second slot."""
    if not is_mcp_tool(tool_name):
        return None
    limit = load_section().get(MCP_BUDGET_KEY, DEFAULT_MAX_MCP_CALLS)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        limit = DEFAULT_MAX_MCP_CALLS
    limit = min(limit, max_tool_calls)
    if (counter[1] if len(counter) > 1 else 0) < limit:
        return None
    return (f"MCP tool call limit reached ({limit}) at '{tool_name}'. No more MCP tool calls allowed in this "
            f"execution; an operator can raise code_execution.{MCP_BUDGET_KEY}.")


def count_mcp_call(tool_name: str, counter: list) -> None:
    if is_mcp_tool(tool_name):
        counter[1:] = [(counter[1] if len(counter) > 1 else 0) + 1]


def _stub_safe(name: str) -> bool:
    return (name.isidentifier() and not keyword.iskeyword(name) and not name.startswith("_")
            and name not in _RESERVED_STUB_NAMES)


def resolve_extra_tools(patterns: Iterable[tuple[str, bool]], session_tools: Iterable[str],
                        builtin: frozenset) -> frozenset:
    """Session tools selected by *patterns*, excluding *builtin* sandbox tools. A name is granted
    only when it is in *session_tools*, matches a pattern, is read-only or matched by an
    ``allow_write`` entry, is registered (so the nested dispatch can run it) and can be bound as a
    Python function; everything else is refused."""
    patterns = tuple(patterns)
    if not patterns:
        return frozenset()
    granted = set()
    for name in session_tools:
        if not isinstance(name, str) or name in builtin or name in _NEVER_EXTRA or is_connector_name(name):
            continue
        matched = [allow_write for pattern, allow_write in patterns if fnmatch.fnmatchcase(name, pattern)]
        if not matched:
            continue
        if not (any(matched) or is_read_only(name)):
            logger.debug("code_execution.%s: %r may write and no matching entry sets %s", CONFIG_KEY, name, WRITE_FLAG)
            continue
        if not _stub_safe(name) or registry.get_entry(name) is None:
            logger.debug("code_execution.%s: %r matched but cannot be exposed to execute_code", CONFIG_KEY, name)
            continue
        granted.add(name)
    return frozenset(granted)


def with_deferred_extra_tools(enabled_tools: Optional[list[str]], patterns: Iterable[tuple[str, bool]],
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
        deferred = [name for name in sorted(deferral.scoped_deferrable_names(tool_defs() or []))
                    if any(fnmatch.fnmatchcase(name, pattern) for pattern, _ in patterns)]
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
