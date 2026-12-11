"""run-control: deliverable contract, deadline nudge, output-cap loop breaker. Hooks only.

Configuration (env, all optional; a feature with no config is inert):
  HERMES_RC_DELIVERABLES   comma/newline separated output paths the task must leave behind.
                           If unset, absolute paths the task text says to write/save/create are used.
  HERMES_RC_DEADLINE_S     wall-clock budget in seconds for the whole session (enables nudges).
  HERMES_RC_DRAFT_AFTER    tool calls before a missing deliverable triggers the early-draft nudge (default 8).
  HERMES_RC_DIR            state dir (default $HERMES_HOME/run-control).
Every decision is appended to <state dir>/events.jsonl for the A/B.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path

_PATH_RE = re.compile(r"(?<![\w/.-])(/[\w./-]*\w\.\w{1,8})\b")
_VERB_RE = re.compile(r"\b(write|save|create|output|produce|store|generate|put|place)\b", re.IGNORECASE)
_NUDGE_AT = (0.5, 0.8, 0.92)
_LEN_REASONS = ("length", "max_tokens", "max_output_tokens", "incomplete")
_PARTS_HINT = (
    "[run-control] Your last {n} replies were cut off at the output limit. Do NOT retry the same "
    "single large write. Write the file in parts: create it with the first section, then append the "
    "next section with a separate call (e.g. `cat >> file <<'EOF'`), keeping each call small."
)

_S: dict = {}  # per-process state; one agent session per process in the benchmark runner


def _state() -> dict:
    if not _S:
        _S.update(t0=None, deliverables=None, snap={}, ncalls=0, len_strikes=0, hint_pending=None,
                  nudged=set(), draft_nudged=False, paths_from_task=False, verify_nudged=False)
    return _S


def reset() -> None:
    _S.clear()


def _dir() -> Path:
    base = os.environ.get("HERMES_RC_DIR") or os.path.join(
        os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")), "run-control")
    p = Path(base)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _log(kind: str, **kw) -> None:
    try:
        with open(_dir() / "events.jsonl", "a") as f:
            f.write(json.dumps({"ts": time.time(), "kind": kind, **kw}) + "\n")
    except Exception:
        pass


def declared_paths(text: str) -> list[str]:
    """Absolute paths in sentences that tell the agent to produce a file."""
    out: list[str] = []
    for sent in re.split(r"(?<=[.!?])\s+|\n", text or ""):
        if _VERB_RE.search(sent):
            for m in _PATH_RE.finditer(sent):
                if m.group(1) not in out:
                    out.append(m.group(1))
    return out


def _env_paths() -> list[str]:
    raw = os.environ.get("HERMES_RC_DELIVERABLES", "")
    return [p.strip() for p in re.split(r"[,\n]", raw) if p.strip()]


def is_valid(path: str) -> bool:
    """Cheap last-good test: exists, non-empty, and parses if the type is checkable."""
    try:
        p = Path(path)
        if not p.is_file() or p.stat().st_size == 0:
            return False
        suf = p.suffix.lower()
        if suf == ".json":
            json.loads(p.read_text())
        elif suf == ".py":
            compile(p.read_text(), str(p), "exec")
        return True
    except Exception:
        return False


def _snap_path(path: str) -> Path:
    return _dir() / "snapshots" / re.sub(r"[^\w.-]", "_", path)


def snapshot_all() -> None:
    st = _state()
    for path in st["deliverables"] or []:
        if is_valid(path):
            try:
                dst = _snap_path(path)
                dst.parent.mkdir(parents=True, exist_ok=True)
                if not dst.exists() or dst.read_bytes() != Path(path).read_bytes():
                    shutil.copy2(path, dst)
                    st["snap"][path] = str(dst)
                    _log("snapshot", path=path, bytes=dst.stat().st_size)
            except Exception:
                pass


def rollback_all() -> list[str]:
    """Restore any deliverable that is missing/invalid from its last-good snapshot."""
    restored = []
    st = _state()
    for path in st["deliverables"] or []:
        snap = st["snap"].get(path)
        if snap and not is_valid(path) and Path(snap).is_file():
            try:
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(snap, path)
                restored.append(path)
                _log("rollback", path=path)
            except Exception:
                pass
    return restored


def _elapsed() -> float | None:
    t0 = _state()["t0"]
    return None if t0 is None else time.time() - t0


def _deadline_nudge() -> str | None:
    try:
        total = float(os.environ.get("HERMES_RC_DEADLINE_S", ""))
    except ValueError:
        return None
    el = _elapsed()
    if not total or el is None:
        return None
    st = _state()
    for frac in reversed(_NUDGE_AT):  # fire only the highest threshold crossed
        if el >= frac * total:
            if frac in st["nudged"]:
                return None
            st["nudged"].update(f for f in _NUDGE_AT if f <= frac)
            left = max(0, int(total - el))
            _log("deadline_nudge", frac=frac, left_s=left)
            tail = (" Finish now: make sure every required output file exists and is complete."
                    if frac >= 0.8 else
                    " Make sure a complete version of each required output file exists, then refine.")
            return f"[run-control] {int(frac * 100)}% of the time budget is used; about {left}s remain.{tail}"
    return None


def _draft_nudge() -> str | None:
    st = _state()
    if st["draft_nudged"] or not st["deliverables"]:
        return None
    try:
        after = int(os.environ.get("HERMES_RC_DRAFT_AFTER", "8"))
    except ValueError:
        after = 8
    missing = [p for p in st["deliverables"] if not is_valid(p)]
    if missing and st["ncalls"] >= after:
        st["draft_nudged"] = True
        _log("draft_nudge", missing=missing)
        return ("[run-control] Required output not written yet: " + ", ".join(missing) +
                ". Write a rough but complete first draft now; improve it afterwards.")
    return None


# --- hooks -----------------------------------------------------------------

def on_pre_llm_call(user_message="", is_first_turn=False, **_kw):
    st = _state()
    if st["t0"] is None:
        st["t0"] = time.time()
    if st["deliverables"] is None:
        paths = _env_paths()
        if not paths:
            paths = declared_paths(user_message)
            st["paths_from_task"] = bool(paths)
        st["deliverables"] = paths
        _log("contract", paths=paths, from_task=st["paths_from_task"])
    msg = _deadline_nudge()
    return {"context": msg} if msg else None


def on_post_tool_call(tool_name=None, **_kw):
    st = _state()
    st["ncalls"] += 1
    snapshot_all()


def on_transform_tool_result(tool_name=None, result=None, **_kw):
    st = _state()
    extras = []
    if st["hint_pending"]:
        extras.append(st["hint_pending"])
        st["hint_pending"] = None
    for fn in (_deadline_nudge, _draft_nudge):
        m = fn()
        if m:
            extras.append(m)
    if extras and isinstance(result, str):
        return result + "\n\n" + "\n".join(extras)
    return None


def on_post_api_request(finish_reason=None, **_kw):
    st = _state()
    if str(finish_reason) in _LEN_REASONS:
        st["len_strikes"] += 1
        _log("output_cap", strikes=st["len_strikes"])
        if st["len_strikes"] >= 2:
            st["hint_pending"] = _PARTS_HINT.format(n=st["len_strikes"])
            _log("loop_break", strikes=st["len_strikes"])
    else:
        st["len_strikes"] = 0


def on_pre_verify(**_kw):
    """Before the agent finishes: keep going if a declared deliverable is still missing."""
    st = _state()
    rollback_all()
    missing = [p for p in st["deliverables"] or [] if not is_valid(p)]
    if missing and not st["verify_nudged"]:
        st["verify_nudged"] = True
        _log("verify_continue", missing=missing)
        return {"action": "continue",
                "message": "[run-control] Required output missing or invalid: " + ", ".join(missing) +
                           ". Write it before finishing."}
    return None


def on_session_end(**_kw):
    restored = rollback_all()
    st = _state()
    _log("session_end", restored=restored,
         valid={p: is_valid(p) for p in st["deliverables"] or []}, elapsed=_elapsed(),
         tool_calls=st["ncalls"])


def register(ctx):
    ctx.register_hook("pre_llm_call", on_pre_llm_call)
    ctx.register_hook("post_tool_call", on_post_tool_call)
    ctx.register_hook("transform_tool_result", on_transform_tool_result)
    ctx.register_hook("post_api_request", on_post_api_request)
    ctx.register_hook("pre_verify", on_pre_verify)
    ctx.register_hook("on_session_end", on_session_end)
