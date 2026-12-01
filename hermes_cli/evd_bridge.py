"""The one door from Hermes to hermes-evd (event-driven fixes, ``~/workspace/repos/hermes-evd``).

Every helper here is fail-soft: when evd is switched off (``HERMES_EVD=0``), its repo or config
is missing, or any evd call raises, the helper returns its "do nothing" value and Hermes behaves
exactly as it did before the hooks existed. Nothing in this module may raise into a caller, except
:func:`done_gate`, whose whole job is to refuse a completion.

Environment:
  HERMES_EVD=0          turn every hook off (``1`` forces them on under the test sandbox)
  HERMES_EVD_ROOT       the evd repo (default ``~/workspace/repos/hermes-evd``)
  HERMES_EVD_CONFIG     the watcher's config (default ``~/.config/hermes-evd/config.json``)

Persistent state (breakers, waits, done records) lives in the config's ``state_dir``, default the
parent of ``events_dir`` (``~/.local/state/hermes-evd``), so it survives dispatcher ticks and
processes.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterator, Optional

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_cfg_cache: dict[str, Any] = {}
_held_disk: set[str] = set()  # tasks the disk Admission gate holds (this process)
_admission = None
_gate_down_logged = False
_statvfs = os.statvfs  # tests swap this


# ----------------------------------------------------------------------------- plumbing

def enabled() -> bool:
    flag = os.environ.get("HERMES_EVD", "").strip()
    if flag == "0":
        return False
    # Under the Hermes test sandbox evd stays off unless a test opts in: the real config would
    # otherwise reach live state (Kevin's disk, approvals, the watcher's events dir).
    if os.environ.get("HERMES_TEST_ISOLATION") and flag != "1":
        return False
    return True


def config() -> Optional[dict]:
    """The watcher's config, re-read when the file changes; None when evd is off or unusable."""
    if not enabled():
        return None
    path = os.path.expanduser(os.environ.get("HERMES_EVD_CONFIG") or "~/.config/hermes-evd/config.json")
    try:
        mtime = os.stat(path).st_mtime_ns
        with _lock:
            if _cfg_cache.get("key") != (path, mtime):
                with open(path, encoding="utf-8") as f:
                    cfg = json.load(f)
                if not isinstance(cfg, dict) or not cfg.get("events_dir"):
                    return None
                _cfg_cache.update(key=(path, mtime), cfg=cfg)
            return _cfg_cache["cfg"]
    except (OSError, ValueError):
        return None


def evd(name: str):
    """``evd.<name>`` from the evd repo, or None."""
    if config() is None:
        return None
    root = os.path.expanduser(os.environ.get("HERMES_EVD_ROOT") or "~/workspace/repos/hermes-evd")
    try:
        if root not in sys.path:
            if not os.path.isdir(os.path.join(root, "evd")):
                return None
            sys.path.append(root)
        import importlib
        return importlib.import_module("evd." + name)
    except Exception as exc:  # pragma: no cover - broken checkout
        logger.debug("evd: cannot import evd.%s: %s", name, exc)
        return None


def _soft(default=None):
    """Run the hook; on ANY failure log at debug and return ``default`` (Hermes' old behaviour)."""
    def wrap(fn):
        def inner(*a, **kw):
            try:
                return fn(*a, **kw)
            except Exception as exc:
                logger.debug("evd hook %s failed (ignored): %s", fn.__name__, exc, exc_info=True)
                return default
        inner.__name__ = fn.__name__
        inner.__doc__ = fn.__doc__
        return inner
    return wrap


def state_dir(cfg: dict) -> str:
    d = cfg.get("state_dir") or os.path.dirname(os.path.abspath(os.path.expanduser(cfg["events_dir"])))
    os.makedirs(d, exist_ok=True)
    return d


@contextlib.contextmanager
def _state(cfg: dict, name: str) -> Iterator[dict]:
    """Load ``<state_dir>/<name>.json`` under an exclusive lock, yield it, save it atomically."""
    path = os.path.join(state_dir(cfg), name + ".json")
    import fcntl
    with open(path + ".lock", "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        before = json.dumps(data, sort_keys=True)
        yield data
        if json.dumps(data, sort_keys=True) != before:
            tmp = "%s.tmp-%d" % (path, os.getpid())
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, sort_keys=True)
            os.replace(tmp, path)


# ----------------------------------------------------------------------------- 1. disk full

@_soft(default=False)
def emit_disk_full(path, need: int, err: OSError) -> bool:
    """On a disk-full write error, drop ``enospc-*.json`` in the watcher's events dir so its
    pressure chain runs now. True when evd took the event (the caller may then treat the write as
    retryable); False when evd is off or the error is not disk-full (caller keeps old behaviour)."""
    disk, cfg = evd("disk"), config()
    if disk is None or getattr(err, "errno", None) not in disk.FULL_ERRNOS:
        return False
    disk.emit_event(cfg["events_dir"], "enospc", path=str(path), need=int(need), errno=err.errno,
                    source="hermes")
    return True


# ----------------------------------------------------------------------------- 2. disk admission

def _space_event_since(cfg: dict, since: float) -> bool:
    ev = cfg["events_dir"]
    for n in os.listdir(ev):
        if n.startswith("reclaimed-") and os.path.getmtime(os.path.join(ev, n)) > since:
            return True
    return False


@_soft()
def admission_hold(task_id: str) -> Optional[str]:
    """Reason to hold this claim (Data free at/below the floor), else None.

    A held claim is logged ONCE, when it is first held, not on every tick. Held claims are
    released together on the next space event: a ``reclaimed`` event file from the watcher, or a
    fresh free-space reading above the floor."""
    global _admission
    disk, cfg = evd("disk"), config()
    if disk is None:
        return None
    floor = float(cfg.get("admission_floor_pct", 3.0))
    with _lock:
        if _admission is None or _admission.floor_pct != floor:
            _admission = disk.Admission(cfg.get("vol", "/System/Volumes/Data"), floor,
                                        statvfs=lambda p: _statvfs(p))
            _admission.since = time.time()
        adm = _admission
        if adm.held:
            if _space_event_since(cfg, adm.since) or task_id in _held_disk:
                released = adm.on_space_event()
                if released:
                    logger.warning("evd admission: released %d held claim(s), Data free %.2f%%",
                                   len(released), adm.free_pct())
                    _held_disk.clear()
                    adm.since = time.time()
        if task_id in _held_disk:
            return _hold_reason(floor)
        if adm.admit(task_id):
            return None
        if len(_held_disk) >= 4096:  # never grow without bound
            _held_disk.clear()
        _held_disk.add(task_id)
        adm.since = time.time()
        logger.warning("evd admission: holding %s, Data free at/below %.1f%% (released on the next "
                       "space event)", task_id, floor)
        return _hold_reason(floor)


def _hold_reason(floor: float) -> str:
    return "Data free at or below %g%%; held until the next space event (evd)" % floor


# ----------------------------------------------------------------------------- 3. seat breakers

def _load_breakers(breaker_mod, data: dict, cfg: dict):
    b = breaker_mod.Breakers(max_attempts=int(cfg.get("rate_limit_max_attempts", 3)), clock=lambda: time.time())
    for k in ("open", "wait", "attempts", "blocked"):
        getattr(b, k).update(data.get(k) or {})
    routing = cfg.get("routing_json")
    if routing:
        try:
            mtime = os.stat(os.path.expanduser(routing)).st_mtime
        except OSError:
            mtime = None
        if mtime is not None and data.get("routing_mtime") not in (None, mtime) and b.open:
            released = b.on_routing_changed(routing)
            logger.warning("evd breaker: routing.json changed, closed every seat breaker (%d card(s) "
                           "released)", len(released))
        data["routing_mtime"] = mtime
    return b


def _store_breakers(b, data: dict) -> None:
    for k in ("open", "wait", "attempts", "blocked"):
        data[k] = getattr(b, k)


@_soft(default=True)
def breaker_admit(task_id: str, seat: str) -> bool:
    """False while ``seat``'s breaker is open (the card parks on it instead of spawning into a wall)."""
    mod, cfg = evd("breaker"), config()
    if mod is None or not seat:
        return True
    with _state(cfg, "breakers") as data:
        b = _load_breakers(mod, data, cfg)
        ok = b.admit(task_id, seat)
        _store_breakers(b, data)
    return ok


@_soft()
def breaker_exit(task_id: str, seat: str, code: int, message: str = "",
                 cooldown_s: Optional[int] = None) -> Optional[str]:
    """Book a worker exit on the seat breaker: ``"parked"``, ``"blocked"`` (attempt limit hit;
    the caller blocks the card with the provider's message), or None when evd is off."""
    mod, cfg = evd("breaker"), config()
    if mod is None or not seat:
        return None
    reset_at = time.time() + cooldown_s if cooldown_s else None
    with _state(cfg, "breakers") as data:
        b = _load_breakers(mod, data, cfg)
        verdict = b.on_exit(task_id, seat, int(code), reset_at=reset_at, message=message)
        if verdict == "blocked":
            # The card leaves the breaker's books: an unblock starts it with a fresh budget.
            b.blocked.pop(task_id, None)
            b.attempts.pop(task_id, None)
        _store_breakers(b, data)
    if verdict == "parked":
        logger.warning("evd breaker: seat %s open (%s); %s parked", seat, message or "rate limited", task_id)
    return verdict


@_soft()
def breaker_success(task_id: str, seat: str) -> None:
    """A run on ``seat`` succeeded: close its breaker and reset this card's attempt count."""
    mod, cfg = evd("breaker"), config()
    if mod is None:
        return
    with _state(cfg, "breakers") as data:
        b = _load_breakers(mod, data, cfg)
        b.attempts.pop(task_id, None)
        if seat and seat in b.open:
            b.on_success(seat)
        _store_breakers(b, data)


# ----------------------------------------------------------------------------- 4. wait keys

_WAIT_TTL_S = 3600  # a parked card is re-evaluated at least hourly even if no event fires


@_soft()
def wait_park(task_id: str, key: str, reason: str, *, activity: tuple, until: Optional[float] = None) -> None:
    """Park a guarded card on ``key`` (``pr:<repo>#N`` / ``file:<path>``). ``activity`` is the
    card's (last event id, last comment id) right now: anything newer wakes it."""
    mod, cfg = evd("waits"), config()
    if mod is None or not key:
        return
    meta = dict(key=key, reason=reason, activity=list(activity),
                until=min(until or float("inf"), time.time() + _WAIT_TTL_S))
    if key.startswith("file:"):
        meta["mtime"] = _mtime(key[5:])
    w = mod.Waits(os.path.join(state_dir(cfg), "waits.json"))
    w.park(task_id, key)
    with _state(cfg, "waits-meta") as data:
        data[task_id] = meta


@_soft()
def wait_parked(task_id: str, activity_fn: Callable[[], tuple]) -> Optional[str]:
    """The guard reason while ``task_id`` is still parked, else None (re-evaluate it).

    The key fires when: something fired it in waits.json (PR-closed webhook, a script), a
    ``file:`` key's mtime changed, the card has new activity (event/comment) since parking, or
    the park expired (hourly fallback / guard window end)."""
    mod, cfg = evd("waits"), config()
    if mod is None:
        return None
    with _state(cfg, "waits-meta") as data:
        meta = data.get(task_id)
        if not meta:
            return None
        w = mod.Waits(os.path.join(state_dir(cfg), "waits.json"))
        key = meta["key"]
        parked = task_id in w.by_key.get(key, [])
        if parked and key.startswith("file:") and _mtime(key[5:]) != meta.get("mtime"):
            w.fire(key)  # the condition itself changed: wake every card parked on it
            parked = False
        elif parked and (time.time() >= meta["until"] or list(activity_fn()) != list(meta["activity"])):
            rest = [t for t in w.by_key[key] if t != task_id]
            if rest:
                w.by_key[key] = rest
            else:
                w.by_key.pop(key)
            w._save()
            parked = False
        if not parked:
            data.pop(task_id, None)
            return None
        return meta["reason"]


def _mtime(path: str) -> Optional[float]:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


# ----------------------------------------------------------------------------- 5. gateway gate + drain

def _gateway_files(cfg: dict) -> Optional[str]:
    """The gateway pid file, only when it belongs to the Hermes home this process serves."""
    pid_file = cfg.get("gateway_pid_file")
    if not pid_file:
        return None
    from hermes_constants import get_hermes_home
    if os.path.realpath(os.path.dirname(os.path.expanduser(pid_file))) != os.path.realpath(str(get_hermes_home())):
        return None
    return os.path.expanduser(pid_file)


def _restart_marker(cfg: dict) -> str:
    return os.path.join(state_dir(cfg), "restart-pending.json")


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


@_soft()
def dispatch_hold_reason() -> Optional[str]:
    """Why no new worker may spawn right now, else None:

    * a gateway restart is draining (``hermes gateway restart`` waits for in-flight 0), or
    * the gateway is down: its pid file is missing/dead, or the watcher's ``gateway-down`` event
      is newer than the pid file. The next tick after it is back replays the held cards.
    """
    global _gate_down_logged
    mod, cfg = evd("gateway"), config()
    if mod is None:
        return None
    marker = _restart_marker(cfg)
    try:
        with open(marker, encoding="utf-8") as f:
            rec = json.load(f)
        if _pid_alive(int(rec.get("pid", 0))) and time.time() < float(rec.get("until", 0)):
            return "gateway restart pending: draining in-flight workers"
        os.unlink(marker)  # stale: its restart command is gone
    except (OSError, ValueError, TypeError):
        pass
    pid_file = _gateway_files(cfg)
    if pid_file is None or os.getpid() == _read_pid(pid_file):
        return None  # not this home's gateway, or we ARE the gateway
    gate = mod.GatewayGate(pid_file, dispatch=lambda _item: None)
    if gate.up:
        pid = _read_pid(pid_file)
        down = _latest_event(cfg, "gateway-down-")
        if not pid or not _pid_alive(pid) or (down and down > os.path.getmtime(pid_file)):
            gate.up = False
    if gate.up:
        _gate_down_logged = False
        return None
    if not _gate_down_logged:
        logger.warning("evd gateway gate: gateway is down; holding new spawns until it is back")
        _gate_down_logged = True
    return "gateway down: spawns held until it is back"


def _read_pid(path: str) -> Optional[int]:
    try:
        with open(path, encoding="utf-8") as f:
            txt = f.read().strip()
        try:
            return int(json.loads(txt)["pid"])
        except (ValueError, TypeError, KeyError):
            return int(txt.split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _latest_event(cfg: dict, prefix: str) -> Optional[float]:
    ev = cfg["events_dir"]
    times = [os.path.getmtime(os.path.join(ev, n)) for n in os.listdir(ev) if n.startswith(prefix)]
    return max(times) if times else None


def drain_before_restart(inflight_fn: Callable[[], int], *, timeout_s: Optional[float] = None,
                         poll_s: float = 5.0, say: Callable[[str], None] = print) -> bool:
    """Hold new spawns and wait until no kanban worker is in flight; True when the restart may go.

    Uses evd's ``Drain``: the restart runs on the event of in-flight reaching 0, never into a busy
    gateway. While it waits, a ``restart-pending`` marker holds every dispatcher's new spawns.
    Fail-soft: evd off/broken -> True (restart exactly as before). Timeout -> False."""
    marker = None
    try:
        mod, cfg = evd("gateway"), config()
        if mod is None:
            return True
        timeout_s = float(os.environ.get("HERMES_EVD_DRAIN_TIMEOUT", "600")) if timeout_s is None else timeout_s
        go = {"restart": False}
        drain = mod.Drain(restart=lambda: go.__setitem__("restart", True))
        marker = _restart_marker(cfg)
        deadline = time.monotonic() + timeout_s
        # Marker first, then count: no dispatcher can spawn between the count and the hold.
        with open(marker, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "until": time.time() + timeout_s + 60}, f)
        drain.inflight = int(inflight_fn())
    except Exception as exc:
        logger.debug("evd drain unavailable (restarting as before): %s", exc)
        with contextlib.suppress(Exception):
            os.unlink(marker)
        return True
    try:
        drain.request_restart()
        said = None
        while not go["restart"]:
            if time.monotonic() >= deadline:
                return False
            if drain.inflight != said:
                say(f"  Waiting for {drain.inflight} in-flight kanban worker(s) to finish before the "
                    f"restart (new spawns are held; --yes skips the wait)...")
                said = drain.inflight
            time.sleep(poll_s)
            now = int(inflight_fn())
            while drain.inflight > now:
                drain.run_finished()
            drain.inflight = max(drain.inflight, now)
        return True
    except Exception as exc:
        logger.debug("evd drain failed (restarting as before): %s", exc)
        return True
    finally:
        with contextlib.suppress(OSError):
            os.unlink(marker)


# ----------------------------------------------------------------------------- 6. approvals

def _ledger(cfg: dict):
    mod = evd("approvals")
    if mod is None or not cfg.get("approvals_dir"):
        return None, None
    return mod, mod.Ledger(os.path.expanduser(cfg["approvals_dir"]), cfg.get("agent_writable_roots", []))


@_soft()
def approval_receipt(command: str, cwd: str) -> Optional[str]:
    """Consume Kevin's one-shot receipt for exactly this command (sha256(cwd+argv)); its id or None."""
    cfg = config()
    if cfg is None:
        return None
    mod, led = _ledger(cfg)
    if led is None:
        return None
    h = mod.command_hash(command, cwd)
    return h if led._take_receipt(h) else None


@_soft()
def approval_park(command: str, cwd: str, task_id: str, reason: str = "") -> Optional[tuple]:
    """On an approval timeout, persist the request instead of dropping it: ``("pending", id)``,
    or ``("allowed", id)`` if a receipt for it already exists. None when evd is off."""
    cfg = config()
    if cfg is None or not task_id:
        return None
    _mod, led = _ledger(cfg)
    if led is None:
        return None
    return led.request(command, cwd, task_id, reason=reason)


# ----------------------------------------------------------------------------- 7. done gate

class DoneRefused(ValueError):
    """The evd done gate refused a completion (nothing changed on the card)."""


def done_gate(task_id: str, summary: str, check: Any, *, cwd: str, inputs=(), open_block: Optional[str] = None,
              force: bool = False) -> Optional[dict]:
    """Run the card's own check and refuse a false done (raises :class:`DoneRefused`).

    Refuses: an open block, a check exiting non-zero, numbers in the summary that the check's
    output does not contain, and ``force`` without Kevin's one-shot receipt. Returns the done
    record, or None when evd is off/broken (fail-soft: the completion proceeds as before)."""
    try:
        mod, cfg = evd("donegate"), config()
        if mod is None:
            return None
        import shlex
        argv = shlex.split(check) if isinstance(check, str) else [str(a) for a in check]
        _amod, led = _ledger(cfg)
        gate = mod.DoneGate(os.path.join(state_dir(cfg), "done"), ledger=led)
    except Exception as exc:
        logger.debug("evd done gate unavailable (completion unverified): %s", exc)
        return None
    try:
        return gate.complete(task_id, summary or "", {"check": argv, "cwd": cwd, "inputs": list(inputs)},
                             {"open_block": open_block}, force=force)
    except mod.Refused as exc:
        raise DoneRefused(f"completion refused by the done gate: {exc}") from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise DoneRefused(f"completion refused by the done gate: check could not run: {exc}") from None


# ----------------------------------------------------------------------------- 8. card terminal

@_soft()
def card_terminal(task_id: str, workspace: Optional[str]) -> None:
    """Fire-and-forget ``evd card-terminal`` for a finished card's worktree (Kevin 11-24). In the
    watcher's report-only mode it deletes nothing; it only logs what it would hand to wt_reaper."""
    cfg = config()
    if cfg is None or not workspace:
        return
    root = os.path.expanduser(os.environ.get("HERMES_EVD_ROOT") or "~/workspace/repos/hermes-evd")
    cfg_path = os.path.expanduser(os.environ.get("HERMES_EVD_CONFIG") or "~/.config/hermes-evd/config.json")
    exe = os.path.join(root, "bin", "evd")
    if not os.path.isfile(exe):
        return
    python = cfg.get("python") or "/usr/bin/python3"
    subprocess.Popen(
        [python, "-I", exe, "card-terminal", "--config", cfg_path, task_id, str(workspace)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, close_fds=True,
    )
