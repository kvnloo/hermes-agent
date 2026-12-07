"""Kevin's exact grant receipt, read by the approval floors that otherwise refuse with no approval path.

A Telegram approval card prints ``Runs: <cmd>``; approving it mints an exact receipt for that command on that card
(kvnloo/home ``tools/grant_receipt.py``, the one receipt the material floor, timer-guard and sticky bridge read).
Without this, an unattended run's approved ``hermes gateway restart`` or ``git push --force`` was refused again by
``approvals.deny`` / the headless dangerous-command guard, which never looked at the receipt.

Scope is the exact command text (normalised sha) on this card or session, for the receipt's own TTL. A different
command, another card, an expired or revoked receipt, a missing or broken receipt module: all deny. Never raises.
Hardline floors never consult this.
"""

import importlib.util
import logging
import os

logger = logging.getLogger("approval.gate")

_DEFAULT_CORE = "~/workspace/repos/home/tools/grant_receipt.py"


def _configured_receipt_core() -> str:
    env = os.environ.get("HERMES_GRANT_RECEIPT_CORE") or os.environ.get("GRANT_RECEIPT_CORE")
    if env:
        return env
    try:
        from hermes_cli.config import cfg_get
        val = cfg_get("approvals.grant_receipt_core")
        if isinstance(val, str) and val.strip():
            return val.strip()
    except Exception:
        pass
    return _DEFAULT_CORE


def exact_receipt_covers(command: str) -> bool:
    """True when a live exact grant receipt names this very command for the current kanban card or session."""
    task = os.environ.get("HERMES_KANBAN_TASK") or ""
    session = os.environ.get("HERMES_SESSION_ID") or ""
    if not command or not (task or session):
        return False
    try:
        path = os.path.expanduser(_configured_receipt_core())
        spec = importlib.util.spec_from_file_location("grant_receipt_approval", path)
        if spec is None or spec.loader is None:
            return False
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        row = mod.covers(command, task=task, session=session, exact=True)
    except Exception:
        logger.debug("grant receipt unavailable; no receipt", exc_info=True)
        return False
    return row is not None
