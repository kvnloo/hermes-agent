"""Gateway housekeeping chore for scheduled plugin update checks, run off the housekeeping thread so
a slow metadata fetch or auto-apply cannot stall the runtime heartbeat (#169142).
"""
from __future__ import annotations

from contextvars import copy_context
import logging
import threading
from typing import Callable

from gateway.run_profile_reconcile import profile_scoped_chore
from gateway.runtime_ownership import process_ownership

logger = logging.getLogger("gateway.run")


def _housekeeping_plugin_update_check() -> None:
    """Plugin update-check cadence (plugins_cadence): due-gated, receipt-surfaced, auto-apply via the
    manual update pipeline. Skipped (stays due) while the checkout moved under this gateway: an
    applied update would hot-load new plugin code into the pre-update process (#168534)."""
    from gateway.code_skew import detect_code_skew
    from hermes_cli.plugins_cadence import maybe_run_gateway_check
    if detect_code_skew() is None:
        maybe_run_gateway_check(log=logger)


class PluginCheckWorker:
    """At most one worker sweeping the served profiles; ``run_chore`` is the loop's error boundary."""

    def __init__(self, stop_event: threading.Event, runner, run_chore: Callable[..., None]) -> None:
        self._stop_event, self._run_chore = stop_event, run_chore
        self._check_profiles = profile_scoped_chore(runner, self._check_profile)
        self._thread: threading.Thread | None = None

    def _check_profile(self) -> None:
        if not self._stop_event.is_set():
            _housekeeping_plugin_update_check()

    def schedule(self) -> None:
        if self._stop_event.is_set() or (self._thread is not None and self._thread.is_alive()):
            return
        self._thread = threading.Thread(
            target=copy_context().run,
            args=(self._run_chore, "Plugin update check", self._check_profiles),
            name="gateway-plugin-update-check", daemon=True)
        # It can re-pin plugins after the bounded drain: hold the profile locks while it lives.
        process_ownership.start_writer(self._thread)

    def drain(self) -> None:
        if self._thread is not None:
            self._thread.join(timeout=4)
            if self._thread.is_alive():
                logger.warning("Plugin update check still running at gateway shutdown")
