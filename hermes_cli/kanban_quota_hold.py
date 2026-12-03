"""Hold an exit-75 Kanban card until the provider's quota reset, keyed to the route that hit it.

A worker that bails on a provider quota wall exits ``KANBAN_RATE_LIMIT_EXIT_CODE`` and the
dispatcher requeues it without counting a failure. Without this module the re-admission was
a fixed cooldown (default 300 s) forever, so a Codex weekly window that reopens in ~136 h
cost one wasted spawn every ~6 minutes.

Flow (structured data only; human-facing worker output is never parsed):

1. Worker side (``gateway.session_kanban``): ``resets_at_from_result`` /
   ``resets_at_from_exception`` turn the turn result's ``failure_resets_at`` or the start
   failure's rate-limited ``AuthError`` (``cron.quota_hold.hold_seconds_from_failure``, the
   cron precedent) into an epoch, written as ``resets_at`` on the run's ``worker_result``.
2. Dispatcher reclaim (``kanban_db_dispatch._reclaim_dead_workers``): ``stamp`` copies the
   hint and the card's effective-route fingerprint into the rate-limited run's metadata.
3. Admission (``check_respawn_guard``): ``admission`` decides.

Admission rules for the LATEST run when it is ``rate_limited``:

- An operator act after that run (reassign, edit, unblock, manual promote) or a different
  effective route (card override, the assignee's ``kanban.worker_*`` / ``model`` /
  ``fallback_providers``) releases the card now: a new route never inherits an old hold.
- A valid hint (finite epoch after the run ended, at most ``MAX_HOLD_SECONDS`` ahead) holds
  the card until ``resets_at + HOLD_SLACK_SECONDS`` (reason ``quota_reset_hold``).
- No hint, a stale hint (not after the run ended), a malformed one, or the post-reset run
  refused again: bounded exponential backoff, ``cooldown * 2**(streak-1)`` capped at
  ``MAX_BACKOFF_SECONDS`` (reason ``rate_limit_cooldown``), where ``streak`` counts the
  card's consecutive trailing ``rate_limited`` runs. The first retry keeps the short
  cooldown; a cooldown of 0 keeps the legacy "next tick" behaviour for unhinted runs.

Exit-75 stays a non-failure throughout: nothing here touches ``consecutive_failures`` or the
lane the card is requeued to.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from pathlib import Path
from typing import Any, Mapping, Optional

HOLD_KEY = "quota_hold"
# The reset is the provider's estimate at failure time: land clearly past it (cron precedent).
HOLD_SLACK_SECONDS = 60
# Longest provider window honoured as-is (Codex weekly + margin). A larger value is treated as
# malformed (e.g. milliseconds passed as seconds) and falls back to the bounded backoff.
MAX_HOLD_SECONDS = 8 * 86400
# Ceiling for the no-hint backoff: at worst one probe per 6 h on a still-closed route.
MAX_BACKOFF_SECONDS = 6 * 3600
# Streak lookback; 2**7 * 300 s already exceeds the ceiling.
_STREAK_LOOKBACK = 16
# Deliberate operator acts that re-admit a held card at once.
RELEASE_EVENT_KINDS = ("assigned", "edited", "unblocked", "promoted_manual")


def _epoch(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) and value > 0 else None


def resets_at_from_result(result: Any) -> Optional[float]:
    """The turn result's structured provider reset (``failure_resets_at``, epoch seconds)."""
    return _epoch(result.get("failure_resets_at")) if isinstance(result, dict) else None


def resets_at_from_exception(exc: Optional[BaseException], now: Optional[float] = None) -> Optional[float]:
    """Epoch reset for a pre-turn rate-limited ``AuthError`` (its cause chain included)."""
    if exc is None:
        return None
    try:
        from cron.quota_hold import hold_seconds_from_failure

        seconds = hold_seconds_from_failure(exc)
    except Exception:
        return None
    if seconds is None:
        return None
    return _epoch((time.time() if now is None else now) + seconds)


def _live_pin_skipped_lane(worker_provider: Any) -> str:
    """The live lane ``build_kanban_policy`` would skip the worker pin for right now, else ''."""
    try:
        from gateway.session_kanban import _capped_lane

        return _capped_lane(worker_provider) or ""
    except Exception:
        return ""


def route_fingerprint(assignee: Optional[str], model_override: Optional[str],
                      provider_override: Optional[str], *, pin_skipped_lane: Optional[str] = None) -> str:
    """Stable digest of the route a card's next worker would use.

    Same precedence as ``gateway.session_kanban.build_kanban_policy``: a card override wins,
    then the assignee's ``kanban.worker_model``/``worker_provider`` unless the live band holds
    that provider's lane at zero agents (t_5f41a425), else its ``model``. The fallback chain is
    part of the route. ``pin_skipped_lane`` is what a worker's receipt says its admitted run did
    (str); None reads the live band, i.e. predicts the next run. An unreadable profile config
    hashes as empty, so a config that later becomes readable counts as a route change (fails
    open to a retry).
    """
    config: Mapping[str, Any] = {}
    if assignee:
        try:
            from hermes_cli.config_effective import load_user_config_effective
            from hermes_cli.profiles import resolve_profile_env

            loaded = load_user_config_effective(Path(resolve_profile_env(assignee)) / "config.yaml")
            config = loaded if isinstance(loaded, dict) else {}
        except Exception:
            config = {}
    raw_kanban = config.get("kanban")
    kcfg: Mapping[str, Any] = raw_kanban if isinstance(raw_kanban, dict) else {}
    pinned = not model_override
    if pinned:
        skipped = (pin_skipped_lane if isinstance(pin_skipped_lane, str)
                   else _live_pin_skipped_lane(kcfg.get("worker_provider")))
        pinned = not skipped
    route = {
        "assignee": assignee or "",
        "model_override": model_override or "",
        "provider_override": provider_override or "",
        "worker_model": str(kcfg.get("worker_model") or "").strip() if pinned else "",
        "worker_provider": str(kcfg.get("worker_provider") or "").strip() if pinned else "",
        "model": None if model_override else config.get("model"),
        "fallback_providers": config.get("fallback_providers"),
    }
    blob = json.dumps(route, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def stamp(payload: dict, receipt: Mapping[str, Any], route: str) -> None:
    """Record the worker's reset hint and the route on a rate-limited run's event payload.

    Only a valid epoch is kept as ``resets_at``; anything else is recorded as ``malformed`` so
    the board shows why the backoff, not a hold, applied.
    """
    hold: dict[str, Any] = {"route": route}
    raw = receipt.get("resets_at") if isinstance(receipt, Mapping) else None
    if raw is not None:
        if (resets_at := _epoch(raw)) is not None:
            hold["resets_at"] = resets_at
        else:
            hold["malformed"] = True
    payload[HOLD_KEY] = hold


def admission(*, metadata: Mapping[str, Any], ended_at: Optional[int], now: int, cooldown: int,
              streak: int, current_route: Optional[str], released: bool) -> Optional[str]:
    """Guard reason for a card whose latest run is ``rate_limited``, else None (admit now)."""
    hold = metadata.get(HOLD_KEY) if isinstance(metadata, Mapping) else None
    hold = hold if isinstance(hold, Mapping) else {}
    if released:
        return None
    if hold.get("route") and current_route is not None and hold["route"] != current_route:
        return None
    if ended_at is None:
        return None
    resets_at = _epoch(hold.get("resets_at"))
    if resets_at is not None and ended_at < resets_at <= ended_at + MAX_HOLD_SECONDS:
        return "quota_reset_hold" if now < resets_at + HOLD_SLACK_SECONDS else None
    if cooldown <= 0:
        return None
    wait = min(cooldown * (2 ** max(0, min(streak, _STREAK_LOOKBACK) - 1)), MAX_BACKOFF_SECONDS)
    return "rate_limit_cooldown" if (now - ended_at) < wait else None


def trailing_rate_limited_streak(conn, task_id: str) -> int:
    rows = conn.execute(
        "SELECT outcome FROM task_runs WHERE task_id = ? AND ended_at IS NOT NULL "
        "ORDER BY ended_at DESC, id DESC LIMIT ?", (task_id, _STREAK_LOOKBACK),
    ).fetchall()
    streak = 0
    for row in rows:
        if row["outcome"] != "rate_limited":
            break
        streak += 1
    return streak
