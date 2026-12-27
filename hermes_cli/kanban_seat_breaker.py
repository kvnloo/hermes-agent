"""Per-seat circuit breaker for the kanban dispatcher (R7).

Problem (measured 12-04 04:00-05:00): 88 runs, all "exited rate-limited (quota wall), requeued without
counting a failure", against one exhausted seat. A quota wall was handled per card, so nothing ever
stopped the dispatcher from admitting the next worker to the dead seat.

Design (Fowler, "Circuit Breaker": https://martinfowler.com/bliki/CircuitBreaker.html), one breaker per
seat lane from ``policy/routing.json`` ``claude_seats``:

* closed    admit normally.
* open      the first worker exit with ``KANBAN_RATE_LIMIT_EXIT_CODE`` trips the lane until ``until``:
            the reset time the seat-health file reports, else 15 min doubling per consecutive trip,
            capped at 5 h. New claims for that lane are routed to another healthy lane when rerouting
            is enabled, else HELD (no claim, no run row, no event, no failure).
* half_open once ``until`` passed, exactly one probe card is admitted. Probe survives the first
            confirm window (or ends non-rate-limited) -> closed; another quota wall -> re-trip with
            the next backoff step.

State is a JSON file (survives gateway restarts) at ``$HERMES_KANBAN_SEAT_BREAKER_FILE`` else
``<kanban home>/kanban/seat_breaker.json``. Every public function fails open: a broken breaker must
never stop the dispatcher. ``HERMES_KANBAN_SEAT_BREAKER=0`` disables it.

Seat selection stays with routing.json: the lane of a card is the first unexpired entry of
``claude_seats.profiles[<assignee>]`` (else ``["*"]``), minus ``workers.never``. Nothing is hard-coded.

Only a run that bills a Claude seat takes part: a card on another provider (its ``--provider``, else the
profile's) neither trips nor waits on a lane. A provider that cannot be read counts as a Claude seat.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

_log = logging.getLogger("hermes_cli.kanban_seat_breaker")

BASE_BACKOFF_SECONDS = 15 * 60
MAX_BACKOFF_SECONDS = 5 * 60 * 60
PROBE_CONFIRM_SECONDS = 120   # a probe still running this long got past the quota wall
PROBE_STALE_SECONDS = 30 * 60  # a probe slot with no run after this long is given back
DEFAULT_POLICY = "~/workspace/repos/home/policy/routing.json"
DEFAULT_HEALTH = "~/.local/state/claude-seats/health.json"


def enabled() -> bool:
    return os.environ.get("HERMES_KANBAN_SEAT_BREAKER", "1").strip().lower() not in ("0", "false", "off", "no")


def reroute_enabled() -> bool:
    """Reroute needs the worker's seat plugin to honour ``HERMES_KANBAN_SEAT_DIR``; off unless asked."""
    return os.environ.get("HERMES_KANBAN_SEAT_REROUTE", "0").strip().lower() in ("1", "true", "on", "yes")


def state_path() -> Path:
    override = os.environ.get("HERMES_KANBAN_SEAT_BREAKER_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    from hermes_cli import kanban_db as _kb
    return _kb.kanban_home() / "kanban" / "seat_breaker.json"


# ------------------------------------------------------------------ provider

def run_provider(task: Any) -> str:
    """Provider the card's next run bills, resolved in ``kanban_launch_policy`` order: the card's
    ``--provider``; else the profile's ``kanban.worker_provider`` (only without a card ``--model``);
    else its ``model.provider``. "" when it cannot be read."""
    try:
        if task.provider_override:
            return str(task.provider_override)
        from hermes_cli import kanban_db_dispatch as dispatch
        from hermes_cli.config_effective import load_user_config_effective
        from hermes_cli.kanban_worker_preflight import worker_pin
        from hermes_cli.profiles import normalize_profile_name, resolve_profile_env

        home = resolve_profile_env(normalize_profile_name(task.assignee))
        with dispatch._worker_profile_scope(home):
            config = load_user_config_effective(Path(home) / "config.yaml", fail_closed=True)
            pin = {} if task.model_override else worker_pin(config)
        model = config.get("model")
        return str(pin.get("provider") or (model.get("provider") if isinstance(model, dict) else "") or "")
    except (Exception, SystemExit) as exc:  # health: allow BLE001 -- SystemExit is a config backend outage; fails to "a seat"
        _log.debug("seat breaker could not read the provider: %s", exc)
        return ""


def _bills_claude_seat(provider: str) -> bool:
    name = provider.strip().lower()
    return name in ("", "auto", "anthropic") or name.startswith("claude")


# ------------------------------------------------------------------ routing.json

def _configured_policy_path() -> str:
    env = os.environ.get("HERMES_ROUTING_POLICY")
    if env:
        return env
    try:
        from hermes_cli.config import cfg_get
        val = cfg_get("kanban.seat_policy_path")
        if isinstance(val, str) and val.strip():
            return val.strip()
    except Exception:
        pass
    return DEFAULT_POLICY


def _policy() -> dict:
    path = os.path.expanduser(_configured_policy_path())
    try:
        with open(path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _ts(value: Any) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return None


def _entry_lanes(entry: Any) -> list[str]:
    if not isinstance(entry, dict):
        return []
    lanes = [entry["lane"]] if entry.get("lane") else list(entry.get("lanes") or [])
    return [l for l in lanes if isinstance(l, str)]


def lane_for(assignee: str, now: float, policy: Optional[dict] = None) -> Optional[str]:
    """The lane routing.json sends ``assignee``'s work to right now, or None when it names none."""
    seats = (policy if policy is not None else _policy()).get("claude_seats") or {}
    profiles = seats.get("profiles") or {}
    never = set((seats.get("workers") or {}).get("never") or [])
    for entries in (profiles.get(assignee), profiles.get("*"), (seats.get("workers") or {}).get("schedule")):
        for entry in entries or []:
            until = _ts(entry.get("until")) if isinstance(entry, dict) and entry.get("until") else None
            if until is not None and until <= now:
                continue
            lanes = [l for l in _entry_lanes(entry) if l not in never]
            if lanes:
                return lanes[0]
            break
    return None


def alternates(lane: str, now: float, policy: Optional[dict] = None) -> list[str]:
    """Other lanes a held card may use: the active workers schedule, then the failover order, then
    every dir. Never the ``never`` lanes nor the Fable lane."""
    seats = (policy if policy is not None else _policy()).get("claude_seats") or {}
    skip = set((seats.get("workers") or {}).get("never") or []) | {seats.get("fable"), lane}
    out: list[str] = []
    for entry in (seats.get("workers") or {}).get("schedule") or []:
        until = _ts(entry.get("until")) if isinstance(entry, dict) and entry.get("until") else None
        if until is None or until > now:
            out += _entry_lanes(entry)
            break
    out += list((seats.get("failover") or {}).get("order") or [])
    out += list((seats.get("dirs") or {}).keys())
    seen: list[str] = []
    for l in out:
        if isinstance(l, str) and l not in skip and l not in seen:
            seen.append(l)
    return seen


def _lane_dir(lane: str, policy: dict) -> Optional[str]:
    d = ((policy.get("claude_seats") or {}).get("dirs") or {}).get(lane)
    return os.path.expanduser(d) if isinstance(d, str) and d.strip() else None


def _reported_reset(lane: str, now: float, policy: dict) -> Optional[float]:
    """Reset time the seat-health file holds for the lane's dir (seat_health marks a cap with its real reset)."""
    d = _lane_dir(lane, policy)
    if not d:
        return None
    try:
        with open(os.path.expanduser(os.environ.get("HERMES_SEAT_HEALTH_FILE") or DEFAULT_HEALTH), encoding="utf-8-sig") as fh:
            seats = (json.load(fh) or {}).get("seats") or {}
        row = seats.get(os.path.normpath(d)) or {}
        until = float(row.get("until"))
        return until if until > now else None
    except (OSError, ValueError, TypeError):
        return None


# ------------------------------------------------------------------ state file

def _empty() -> dict:
    return {"version": 1, "lanes": {}, "inflight": {}}


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            data.setdefault("lanes", {})
            data.setdefault("inflight", {})
            return data
    except (OSError, ValueError):
        pass
    return _empty()


@contextlib.contextmanager
def _locked(write: bool = True):
    """Read-modify-write under an flock so dispatchers on several boards/gateways don't lose updates."""
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = open(str(path) + ".lock", "a+", encoding="utf-8-sig")
    try:
        try:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        except ImportError:  # pragma: no cover - non-posix
            pass
        state = _read(path)
        before = json.dumps(state, sort_keys=True)
        yield state
        if write and json.dumps(state, sort_keys=True) != before:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)
    finally:
        lock.close()


def snapshot() -> dict:
    return _read(state_path())


def _fmt(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def _backoff(trips: int) -> int:
    return int(min(MAX_BACKOFF_SECONDS, BASE_BACKOFF_SECONDS * 2 ** max(0, trips - 1)))


# ------------------------------------------------------------------ transitions

def _trip(state: dict, lane: str, now: float, policy: dict, why: str) -> None:
    row = state["lanes"].setdefault(lane, {})
    trips = int(row.get("trips") or 0) + 1
    reported = _reported_reset(lane, now, policy)
    until = reported if reported else now + _backoff(trips)
    row.update(state="open", until=until, trips=trips, tripped_at=now, probe_task=None, probe_at=None,
               hold_logged=False, source="reported" if reported else "backoff")
    _log.warning("kanban seat breaker: %s OPEN until %s (%s, trip %d, %s)", lane, _fmt(until), row["source"], trips, why)


def _close(state: dict, lane: str, why: str) -> None:
    if state["lanes"].pop(lane, None) is not None:
        _log.info("kanban seat breaker: %s CLOSED (%s)", lane, why)


@dataclass
class Decision:
    action: str                       # "allow" | "hold"
    lane: Optional[str] = None        # lane the run will bill (None: not a breaker-managed card)
    probe: bool = False
    seat_dir: Optional[str] = None    # set only when rerouted to another lane
    reason: str = ""


def _usable(state: dict, lane: str, now: float) -> bool:
    row = state["lanes"].get(lane)
    return row is None


def check(assignee: str, task_id: str, now: Optional[float] = None, task: Any = None) -> Decision:
    """Admission decision for one ready card. Reserves the probe slot / in-flight record when it admits."""
    if not enabled():
        return Decision("allow")
    try:
        now = time.time() if now is None else now
        policy = _policy()
        lane = lane_for(assignee, now, policy)
        if lane is None:
            return Decision("allow")
        if task is not None and not _bills_claude_seat(run_provider(task)):
            with _locked() as state:  # remembered: this run's exit must not trip a lane
                state["inflight"][task_id] = {"lane": None, "probe": False, "at": now}
            return Decision("allow")
        with _locked() as state:
            row = state["lanes"].get(lane)
            if row is None:
                state["inflight"][task_id] = {"lane": lane, "probe": False, "at": now}
                return Decision("allow", lane)
            if row.get("state") == "open" and now >= float(row.get("until") or 0):
                row.update(state="half_open", probe_task=None, probe_at=None, hold_logged=False)
                _log.info("kanban seat breaker: %s HALF-OPEN, admitting one probe", lane)
            if row.get("state") == "half_open" and not row.get("probe_task"):
                row.update(probe_task=task_id, probe_at=now)
                state["inflight"][task_id] = {"lane": lane, "probe": True, "at": now}
                return Decision("allow", lane, probe=True)
            if reroute_enabled():
                for alt in alternates(lane, now, policy):
                    d = _lane_dir(alt, policy)
                    if d and _usable(state, alt, now):
                        state["inflight"][task_id] = {"lane": alt, "probe": False, "at": now, "dir": d}
                        return Decision("allow", alt, seat_dir=d, reason=f"rerouted from {lane}")
            if not row.get("hold_logged"):
                row["hold_logged"] = True
                _log.warning("kanban seat breaker: holding admission to %s (%s until %s)",
                             lane, row.get("state"), _fmt(float(row.get("until") or now)))
            return Decision("hold", lane, reason=f"seat {lane} {row.get('state')} until {_fmt(float(row.get('until') or now))}")
    except Exception as exc:  # fail open
        _log.debug("seat breaker check failed open: %s", exc)
        return Decision("allow")


def release(task_id: str) -> None:
    """Admission was reserved but the card never ran (claim lost, spawn refused): give the slot back."""
    try:
        with _locked() as state:
            inf = state["inflight"].pop(task_id, None)
            row = state["lanes"].get((inf or {}).get("lane"))
            if inf and inf.get("probe") and row and row.get("probe_task") == task_id:
                row.update(probe_task=None, probe_at=None)
    except Exception as exc:
        _log.debug("seat breaker release failed: %s", exc)


def spawn_env(task_id: str) -> dict:
    """Env for a rerouted worker (empty otherwise)."""
    try:
        d = (snapshot().get("inflight") or {}).get(task_id, {}).get("dir")
        return {"HERMES_KANBAN_SEAT_DIR": d} if d else {}
    except Exception:
        return {}


def on_rate_limited(task_id: str, assignee: str, now: Optional[float] = None, task: Any = None) -> None:
    """A worker exited with the quota-wall code: trip (or re-trip) the lane it was billing. The
    admission record says which; ``task``'s provider is read only for a run that has none."""
    if not enabled():
        return
    try:
        now = time.time() if now is None else now
        policy = _policy()
        with _locked() as state:
            inf = state["inflight"].pop(task_id, None)
            if inf is not None:
                lane = inf.get("lane")
            else:
                seat = task is None or _bills_claude_seat(run_provider(task))
                lane = lane_for(assignee or "", now, policy) if seat else None
            if lane is None:
                return
            row = state["lanes"].get(lane)
            if row is None:
                _trip(state, lane, now, policy, f"{task_id} hit quota wall")
            elif row.get("state") == "half_open" and row.get("probe_task") == task_id:
                _trip(state, lane, now, policy, f"probe {task_id} hit quota wall")
            # open, or half_open with a different (older) run: that run was already in flight; no escalation
    except Exception as exc:
        _log.debug("seat breaker on_rate_limited failed: %s", exc)


def reconcile(conn, now: Optional[float] = None) -> None:
    """Once per tick: close a half-open lane whose probe got past the wall, give back a dead probe slot,
    drop old in-flight records."""
    if not enabled():
        return
    try:
        now = time.time() if now is None else now
        with _locked() as state:
            for lane, row in list(state["lanes"].items()):
                tid = row.get("probe_task")
                if row.get("state") != "half_open" or not tid:
                    continue
                run = conn.execute(
                    "SELECT status, outcome, started_at, ended_at FROM task_runs WHERE task_id = ? "
                    "ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
                started = run["started_at"] if run else None
                if run is None or (started is not None and started < (row.get("probe_at") or 0) - 5):
                    if now - float(row.get("probe_at") or now) > PROBE_STALE_SECONDS:
                        row.update(probe_task=None, probe_at=None)
                    continue
                outcome = run["outcome"] or run["status"]
                if run["ended_at"] is not None:
                    if outcome == "rate_limited":
                        _trip(state, lane, now, _policy(), f"probe {tid} hit quota wall")
                    else:
                        state["inflight"].pop(tid, None)
                        _close(state, lane, f"probe {tid} ended {outcome}")
                elif now - float(started) >= PROBE_CONFIRM_SECONDS:
                    state["inflight"].pop(tid, None)
                    _close(state, lane, f"probe {tid} still running after {PROBE_CONFIRM_SECONDS}s")
            for tid, inf in list(state["inflight"].items()):
                if now - float(inf.get("at") or 0) > 24 * 3600:
                    state["inflight"].pop(tid, None)
    except Exception as exc:
        _log.debug("seat breaker reconcile failed: %s", exc)
