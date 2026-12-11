"""``hook-probe`` control verb: run one harmless tool call through THIS process's pre_tool_call chain.

After an in-place ``reload-plugins`` the chain inside a long-lived gateway can hang (a callback that never
returns) while ``identify`` keeps answering, and a fresh-process probe loads the hooks anew so it cannot see
that. The verb runs ``resolve_pre_tool_block("read_file", {"path": <temp file>})`` on the executor turn
bodies use (``runner._get_executor()``), under the served profile's scope, bounded: a hang answers
``ok=false`` and never holds the control loop (the stuck worker thread is abandoned, as a stuck turn's is).
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import os
import tempfile
import time
from typing import Any, Callable

# Under the caller's 30 s socket timeout, over a healthy chain's milliseconds.
HOOK_PROBE_BOUND_S = 20.0


def hook_probe_verb(runner, *, bound_s: float = HOOK_PROBE_BOUND_S) -> Callable[[dict], dict[str, Any]]:
    """Handler for the control socket (runs on its executor thread). Params: ``{profile?}``.
    Answer: ``{"ok", "blocked_reason", "elapsed_ms", "profile"}``; ``ok`` is true only when the chain
    returned without blocking inside the bound."""

    def _handler(params: dict) -> dict[str, Any]:
        profile = (params or {}).get("profile")
        profile = profile if isinstance(profile, str) and profile else None
        started = time.monotonic()

        def _answer(ok: bool, reason: str | None) -> dict[str, Any]:
            return {"ok": ok, "blocked_reason": reason, "profile": profile,
                    "elapsed_ms": int((time.monotonic() - started) * 1000)}

        home = None
        if profile and profile != (getattr(runner, "_primary_profile_name", None) or "default"):
            home = (getattr(runner, "_served_profile_homes", None) or {}).get(profile)
            if home is None:
                return _answer(False, f"profile {profile!r} is not served by this gateway")

        fd, path = tempfile.mkstemp(prefix="hermes-hook-probe-", suffix=".txt")
        with os.fdopen(fd, "w") as handle:
            handle.write("hook-probe\n")

        def _run() -> str | None:
            from hermes_cli.plugins import resolve_pre_tool_block
            if home is None:
                return resolve_pre_tool_block("read_file", {"path": path})
            from gateway.run import _profile_runtime_scope
            with _profile_runtime_scope(home, hydrate_secrets=False):
                return resolve_pre_tool_block("read_file", {"path": path})

        try:
            try:
                from tools.thread_context import propagate_context_to_thread
                job = propagate_context_to_thread(_run)
            except Exception:
                job = _run
            future = runner._get_executor().submit(job)
            try:
                blocked = future.result(timeout=bound_s)
            except concurrent.futures.TimeoutError:
                return _answer(False, f"pre_tool_call chain timed out after {bound_s:g}s inside the gateway")
            except Exception as exc:
                return _answer(False, f"{type(exc).__name__}: {exc}")
            return _answer(blocked is None, None if blocked is None else str(blocked))
        finally:
            # A timed-out worker may still be inside the hook; the file is harmless and ours to drop.
            with contextlib.suppress(OSError):
                os.unlink(path)

    return _handler
