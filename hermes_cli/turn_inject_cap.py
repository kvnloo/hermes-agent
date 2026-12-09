"""Mechanical per-turn byte cap on ``pre_llm_call`` context injection (stdlib only).

Every ``pre_llm_call`` result that injects context (``{"context": ...}`` or a non-blank str) is
measured in UTF-8 bytes and clipped to ``min(component_cap - used_by_component, turn_cap - used)``:

* turn cap: ``rot.turn_inject_bytes.interactive`` (default 600) for interactive turns, 0 for
  background turns (non-empty ``parent_session_id``, ``HERMES_KANBAN_TASK`` set, or platform
  ``cron``/``subagent``; an empty platform is interactive);
* component cap: ``components.<name>.turn_inject_bytes``; a plugin without a row gets 0 B and is
  dropped (and logged), never passed through.

The policy file comes from ``HERMES_PROMPT_BUDGET_POLICY``, else :data:`DEFAULT_POLICY_PATH` when
that file exists, else the cap is a no-op (so upstream/CI without the policy is unaffected). An
explicit path that is missing, unreadable or malformed fails closed: every injection is dropped.
While a policy is active the only opt-out is ``HERMES_TURN_INJECT_CAP=0`` (logged).

The text is normalized once to a plain ``str`` (UTF-8 ``replace``) and that exact text is what is
measured and returned, so the consumer can never re-render something larger. The 2-byte ``"\\n\\n"``
the consumer puts between kept pieces is charged to the turn cap, so the joined context never exceeds
it. Vetoes (``{"action": "block"}``), non-context dict keys and every other hook are never touched.
Each clip or drop emits one structured JSON warning on this module's logger.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import weakref
from dataclasses import dataclass, field
from typing import Any, Optional

logger = logging.getLogger(__name__)

HOOK_NAME = "pre_llm_call"
POLICY_ENV = "HERMES_PROMPT_BUDGET_POLICY"
OPT_OUT_ENV = "HERMES_TURN_INJECT_CAP"
# Resolved at call time (tests repoint it); a missing default file means "no policy", not an error.
DEFAULT_POLICY_PATH = "~/workspace/repos/home/policy/prompt-budget.json"
DEFAULT_INTERACTIVE_BYTES = 600
SEPARATOR_BYTES = len("\n\n")  # agent.turn_context joins kept pieces with a blank line
BACKGROUND_PLATFORMS = frozenset({"cron", "subagent"})

INTERACTIVE = "interactive"
BACKGROUND = "background"


@dataclass(frozen=True)
class Policy:
    """Parsed budget policy. ``error`` set means malformed: fail closed at 0 B."""

    source: str
    interactive: int = 0
    components: dict[str, int] = field(default_factory=dict)
    error: Optional[str] = None


_cache_lock = threading.Lock()
_cache: dict[str, tuple[tuple[int, int], Policy]] = {}
_logged_errors: set[tuple[str, Optional[tuple[int, int]], str]] = set()
_opt_out_logged = False


def reset_for_tests() -> None:
    global _opt_out_logged
    with _cache_lock:
        _cache.clear()
        _logged_errors.clear()
    _opt_out_logged = False


def _audit(event: dict[str, Any]) -> None:
    logger.warning("turn_inject_cap %s", json.dumps({"event": "turn_inject_cap", **event}, sort_keys=True))


def _cap_value(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{where} must be a non-negative integer, got {value!r}")
    return value


def parse_policy(raw: str, source: str) -> Policy:
    """Parse policy JSON; raises ``ValueError`` on anything malformed. ``_``-prefixed and non-object
    component rows are documentation and skipped; rows without ``turn_inject_bytes`` stay unregistered."""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("policy root must be an object")
    rot = data.get("rot", {})
    if not isinstance(rot, dict):
        raise ValueError("rot must be an object")
    turn = rot.get("turn_inject_bytes", {})
    if not isinstance(turn, dict):
        raise ValueError("rot.turn_inject_bytes must be an object")
    interactive = _cap_value(turn.get(INTERACTIVE, DEFAULT_INTERACTIVE_BYTES), "rot.turn_inject_bytes.interactive")
    rows = data.get("components", {})
    if not isinstance(rows, dict):
        raise ValueError("components must be an object")
    components: dict[str, int] = {}
    for name, row in rows.items():
        if not isinstance(name, str) or name.startswith("_") or not isinstance(row, dict):
            continue
        if "turn_inject_bytes" in row:
            components[name] = _cap_value(row["turn_inject_bytes"], f"components.{name}.turn_inject_bytes")
    return Policy(source=source, interactive=interactive, components=components)


def _resolve_policy_path() -> Optional[str]:
    explicit = os.environ.get(POLICY_ENV, "").strip()
    if explicit:
        return os.path.expanduser(explicit)
    default = os.path.expanduser(DEFAULT_POLICY_PATH)
    # lexists, not isfile: a dangling symlink or a directory at the default path is a broken policy
    # (fails closed in load_policy), not "no policy configured".
    return default if os.path.lexists(default) else None


def load_policy() -> Optional[Policy]:
    """The active policy, ``None`` when no policy is configured (cap disabled). Cached per file
    ``(mtime_ns, size)``; a malformed policy is logged once per file version."""
    path = _resolve_policy_path()
    if path is None:
        return None
    try:
        st = os.stat(path)
    except OSError as exc:
        return _failed(path, None, f"policy unreadable: {exc}")
    stamp = (st.st_mtime_ns, st.st_size)
    with _cache_lock:
        hit = _cache.get(path)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    try:
        with open(path, encoding="utf-8") as fh:
            policy = parse_policy(fh.read(), path)
    except (OSError, ValueError) as exc:  # json.JSONDecodeError and UnicodeDecodeError are ValueErrors
        return _failed(path, stamp, f"policy malformed: {exc}")
    with _cache_lock:
        _cache[path] = (stamp, policy)
    return policy


def _failed(path: str, stamp: Optional[tuple[int, int]], error: str) -> Policy:
    policy = Policy(source=path, error=error)
    with _cache_lock:
        if stamp is not None:
            _cache[path] = (stamp, policy)
        fresh = (path, stamp, error) not in _logged_errors
        _logged_errors.add((path, stamp, error))
    if fresh:
        logger.error("turn_inject_cap %s", json.dumps(
            {"event": "turn_inject_cap_policy_error", "policy": path, "error": error, "fail_closed_bytes": 0},
            sort_keys=True))
    return policy


def classify_turn(kwargs: dict[str, Any]) -> str:
    """``background`` for sub-agent, kanban-worker and cron/subagent-platform turns, else ``interactive``.
    ``task_id`` is deliberately ignored: ordinary CLI turns carry one."""
    if str(kwargs.get("parent_session_id") or "").strip():
        return BACKGROUND
    if os.environ.get("HERMES_KANBAN_TASK", "").strip():
        return BACKGROUND
    if str(kwargs.get("platform") or "").strip().lower() in BACKGROUND_PLATFORMS:
        return BACKGROUND
    return INTERACTIVE


def utf8_len(text: str) -> int:
    return len(str.encode(text, "utf-8", "replace"))


def normalize(text: str) -> str:
    """A plain ``str`` holding exactly what gets measured: unbound ``str.encode`` ignores subclass
    overrides, and lone surrogates become ``?`` so the consumer's own encode sees the same bytes."""
    return str.encode(text, "utf-8", "replace").decode("utf-8")


def clip_utf8(text: str, max_bytes: int) -> str:
    """Longest prefix of ``text`` within ``max_bytes`` UTF-8 bytes, never splitting a code point."""
    if max_bytes <= 0:
        return ""
    return str.encode(text, "utf-8", "replace")[:max_bytes].decode("utf-8", "ignore")


# Callbacks built by ``agent.shell_hooks``; only these may attribute themselves via the
# ``turn_inject_component`` stamp (any other callable could set the attribute to borrow a budget).
_shell_hook_callbacks: "weakref.WeakSet[Any]" = weakref.WeakSet()


def mark_shell_hook_callback(cb: Any) -> Any:
    _shell_hook_callbacks.add(cb)
    return cb


def stamped_component(cb: Any) -> Optional[str]:
    """The ``turn_inject_component`` stamp, honoured only for registered shell-hook callbacks."""
    try:
        if cb not in _shell_hook_callbacks:
            return None
    except TypeError:  # unhashable / not weak-referenceable
        return None
    stamped = getattr(cb, "turn_inject_component", None)
    return str(stamped) if stamped else None


class TurnInjectCap:
    """Budget state for one ``pre_llm_call`` invocation (one turn). Not shared across threads."""

    def __init__(self, policy: Policy, kwargs: dict[str, Any]) -> None:
        self.policy = policy
        self.mode = classify_turn(kwargs)
        self.turn_cap = 0 if (self.mode == BACKGROUND or policy.error) else policy.interactive
        self.used = 0  # bytes of kept text plus the "\n\n" separators between kept pieces
        self.kept_count = 0
        self.used_by_component: dict[str, int] = {}

    def component_cap(self, owner: Optional[str]) -> tuple[Optional[str], Optional[int]]:
        """``(row name, cap)`` for a plugin key / shell-hook dir; tries the key, then its last ``/``
        segment. ``(None, None)`` when unregistered."""
        if not owner:
            return None, None
        for name in (owner, owner.rsplit("/", 1)[-1]):
            if name in self.policy.components:
                return name, self.policy.components[name]
        return None, None

    def apply(self, owner: Optional[str], result: Any) -> Any:
        """Return ``result`` within budget: unchanged, a clipped shallow copy, or ``None`` (dropped).
        Never raises; an internal error drops the injection and logs."""
        try:
            return self._apply(owner, result)
        except Exception as exc:  # health: allow BLE001 -- the cap must fail closed, never pass an unmeasured injection
            _audit({"plugin": owner or "<unknown>", "reason": "cap_error", "error": repr(exc),
                    "original_bytes": None, "kept_bytes": 0, "turn_mode": self.mode, "action": "drop"})
            return None

    def _apply(self, owner: Optional[str], result: Any) -> Any:
        if isinstance(result, dict):
            if result.get("action") == "block" or "context" not in result:
                return result
            raw = result["context"]
            if not raw:  # truthiness read once: the consumer skips falsy contexts
                # None / "" pass as-is; any other falsy object is stripped so its truthiness or
                # str() is never re-evaluated downstream.
                return result if raw is None or type(raw) is str else self._with_text(result, "")
            # str() exactly once, then hand back only the normalized text that was measured: the
            # consumer's own str()/truthiness must never see the plugin's object again.
            norm = normalize(raw if isinstance(raw, str) else str(raw))
            if not norm:
                return self._with_text(result, "")
        elif isinstance(result, str):
            norm = normalize(result)
            if not norm.strip():
                return norm  # the consumer skips blank strings
        else:
            return result

        original = utf8_len(norm)
        name, comp_cap = self.component_cap(owner)
        # The consumer joins kept pieces with "\n\n": every piece after the first costs 2 more bytes.
        sep = SEPARATOR_BYTES if self.kept_count else 0
        turn_room = max(0, self.turn_cap - self.used)
        turn_left = max(0, turn_room - sep)
        comp_left = 0 if comp_cap is None else max(0, comp_cap - self.used_by_component.get(name, 0))
        allowed = min(comp_left, turn_left)
        if 0 < original <= allowed:
            self._spend(name, original, sep)
            return self._with_text(result, norm)

        kept_text = clip_utf8(norm, allowed)
        kept = utf8_len(kept_text)
        if kept:
            self._spend(name, kept, sep)
        if self.policy.error:
            reason = "policy_malformed"
        elif comp_cap is None:
            reason = "unregistered_component"
        elif self.mode == BACKGROUND:
            reason = "background_turn"
        elif self.kept_count and turn_room <= sep and comp_left > 0 and not kept:
            reason = "total_cap_exhausted"
        elif comp_left <= turn_left:
            reason = "component_cap"
        else:
            reason = "turn_cap"
        _audit({"plugin": owner or "<unknown>", "component": name, "reason": reason,
                "original_bytes": original, "kept_bytes": kept, "turn_mode": self.mode,
                "action": "clip" if kept_text else "drop", "component_cap": comp_cap,
                "turn_cap": self.turn_cap, "policy": self.policy.source})
        return self._with_text(result, kept_text)

    @staticmethod
    def _with_text(result: Any, text: str) -> Any:
        """``text`` in place of the original injection: a plain str, a shallow dict copy, or ``None``."""
        if isinstance(result, str):
            return text or None
        out = dict(result)
        if text:
            out["context"] = text
        else:
            del out["context"]
        return out or None

    def _spend(self, name: Optional[str], nbytes: int, sep: int) -> None:
        # The separator is charged to the turn only; component caps cover the component's own text.
        self.used += sep + nbytes
        self.kept_count += 1
        if name is not None:
            self.used_by_component[name] = self.used_by_component.get(name, 0) + nbytes


def begin(hook_name: str, kwargs: dict[str, Any]) -> Optional[TurnInjectCap]:
    """A fresh budget for this hook invocation, or ``None`` when the cap does not apply (another hook,
    no policy configured, or opted out). Never raises: an internal error fails closed."""
    global _opt_out_logged
    if hook_name != HOOK_NAME:
        return None
    try:
        if _resolve_policy_path() is None:
            return None
        if os.environ.get(OPT_OUT_ENV, "").strip() == "0":
            if not _opt_out_logged:
                _opt_out_logged = True
                logger.warning("turn_inject_cap %s", json.dumps(
                    {"event": "turn_inject_cap_disabled", "reason": f"{OPT_OUT_ENV}=0"}, sort_keys=True))
            return None
        policy = load_policy()
        if policy is None:
            return None
        return TurnInjectCap(policy, kwargs)
    except Exception as exc:  # health: allow BLE001 -- fail closed rather than let injections through unmeasured
        return TurnInjectCap(Policy(source="<error>", error=f"cap setup failed: {exc!r}"), kwargs)
