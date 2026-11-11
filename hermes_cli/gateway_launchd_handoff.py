"""Admission-safe launchd definition reload: one serialized handoff, never a stop (t_730c3f59).

launchd re-reads a plist only on ``bootout`` + ``bootstrap``, and ``bootout`` targets the *label*:
it SIGTERMs whatever process launchd runs for it at that instant. Waiting for the old gateway's
PID to exit is therefore not enough. Under ``KeepAlive`` the old gateway's restart exit (75) is
revived as a successor, and that successor can have admitted chats or kanban workers before the
bootout lands. Two reload helpers can also race each other.

The handoff closes both races:

* **Serialized.** Every reload runs under one exclusive ``flock`` per home
  (``state/launchd-reload.lock``). A reload request is a marker (``state/launchd-reload-handoff.json``)
  carrying a nonce. A helper acts only on the marker it was launched for, so a late or duplicate
  helper does nothing.
* **Admission-safe.** While a claimed handoff is waiting, a launchd-supervised gateway of this home
  *parks*. At its graceful restart it exits 0 instead of 75, and ``KeepAlive`` (``SuccessfulExit =
  false``) does not revive a clean exit. A successor that starts anyway checks the marker before it
  admits any work and parks at once (:func:`should_park`). The helper SIGUSR1s every gateway
  identity it finds and waits, with no deadline, for that identity to exit.
* **Absence is proven, never assumed.** ``bootout`` runs only when ``launchctl list`` answers
  definitively that the label has no process *and* will not be revived. That means not loaded, or
  loaded with no PID and ``LastExitStatus = 0``. An unknown answer, a PID the gateway identity
  files do not name, or a non-zero last exit (a ``KeepAlive`` revival is coming) means the helper
  keeps waiting. Past the give-up budget it stops without touching the service, puts the previous
  plist back so a later restart retries, and reports failure.
* **The successor is verified.** After ``bootstrap`` the reload counts only once a gateway whose
  process started *after* the bootstrap is running under the label, so the PID really is the new
  definition's process.

Every ``launchctl`` call is ``list``/``bootout``/``bootstrap``/plain ``kickstart``; ``kickstart -k``
never appears here.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional, Protocol

# ``launchctl list <label>`` exit codes meaning "no such service in this domain": proof of absence.
_NOT_LOADED_CODES = frozenset({3, 113})

MARKER_NAME = "launchd-reload-handoff.json"
RESULT_NAME = "launchd-reload-result.json"
LOCK_NAME = "launchd-reload.lock"

# A helper that has not claimed its marker in this long never started (submit lost, bad python).
DEFAULT_CLAIM_TIMEOUT_S = 20.0
# How long an ambiguous / revival-pending state may last before the helper gives up (no action).
DEFAULT_GIVE_UP_S = 600.0
# Successor generations the helper will ask to park before concluding they do not honour the marker.
DEFAULT_MAX_GENERATIONS = 5
# How long a bootstrapped definition has to show a fresh gateway.
DEFAULT_VERIFY_S = 180.0


# --------------------------------------------------------------------------------------------- files

def state_dir(home: Path) -> Path:
    return Path(home) / "state"


def marker_path(home: Path) -> Path:
    return state_dir(home) / MARKER_NAME


def result_path(home: Path) -> Path:
    return state_dir(home) / RESULT_NAME


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_marker(home: Path) -> Optional[dict]:
    return _read_json(marker_path(home))


def read_result(home: Path) -> Optional[dict]:
    return _read_json(result_path(home))


@contextlib.contextmanager
def reload_lock(home: Path, *, blocking: bool = True, timeout: Optional[float] = None):
    """Exclusive per-home reload lock. Yields True when held, False when not acquired in time."""
    path = state_dir(home) / LOCK_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    held = False
    try:
        if blocking and timeout is None:
            fcntl.flock(fd, fcntl.LOCK_EX)
            held = True
        else:
            deadline = time.monotonic() + max(timeout or 0.0, 0.0)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)
        yield held
    finally:
        if held:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


# ------------------------------------------------------------------------------------------ adapters

@dataclass(frozen=True)
class JobState:
    """What ``launchctl list <label>`` proved. ``known=False``: no proof of anything."""

    known: bool
    loaded: bool = False
    pid: Optional[int] = None
    last_exit: Optional[int] = None

    @property
    def absent_and_staying_absent(self) -> bool:
        """No process for the label, and launchd will not start one on its own."""
        if not self.known:
            return False
        if not self.loaded:
            return True
        return self.pid is None and self.last_exit == 0


def parse_launchctl_list(returncode: int, stdout: str) -> JobState:
    if returncode in _NOT_LOADED_CODES:
        return JobState(known=True, loaded=False)
    if returncode != 0:
        return JobState(known=False)
    pid = last_exit = None
    saw_status = False
    for line in (stdout or "").splitlines():
        text = line.strip().rstrip(";")
        if "=" not in text:
            continue
        key, value = (part.strip().strip('"') for part in text.split("=", 1))
        if key == "PID":
            with contextlib.suppress(ValueError):
                pid = int(value) if int(value) > 0 else None
        elif key == "LastExitStatus":
            with contextlib.suppress(ValueError):
                last_exit = int(value)
                saw_status = True
    if not saw_status and pid is None:
        # Exit 0 without the fields we need: not proof of a parked job.
        return JobState(known=False)
    return JobState(known=True, loaded=True, pid=pid, last_exit=last_exit)


class Launchctl(Protocol):
    def state(self, label: str) -> JobState: ...
    def bootout(self, target: str) -> int: ...
    def bootstrap(self, domain: str, plist: str) -> int: ...
    def kickstart(self, target: str) -> int: ...


class SystemLaunchctl:
    """The real ``launchctl``. Plain ``kickstart`` only: it starts a job that is not running and does
    nothing to one that is."""

    def _run(self, argv: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)

    def state(self, label: str) -> JobState:
        try:
            result = self._run(["launchctl", "list", label], timeout=10.0)
        except (OSError, subprocess.TimeoutExpired):
            return JobState(known=False)
        return parse_launchctl_list(result.returncode, result.stdout)

    def bootout(self, target: str) -> int:
        try:
            return self._run(["launchctl", "bootout", target], timeout=90.0).returncode
        except (OSError, subprocess.TimeoutExpired):
            return -1

    def bootstrap(self, domain: str, plist: str) -> int:
        try:
            return self._run(["launchctl", "bootstrap", domain, plist]).returncode
        except (OSError, subprocess.TimeoutExpired):
            return -1

    def kickstart(self, target: str) -> int:
        try:
            return self._run(["launchctl", "kickstart", target]).returncode
        except (OSError, subprocess.TimeoutExpired):
            return -1


@dataclass(frozen=True)
class Identity:
    pid: int
    birth: float


class Gateways(Protocol):
    def current(self) -> Optional[Identity]: ...
    def alive(self, ident: Identity) -> bool: ...
    def request_restart(self, ident: Identity) -> bool: ...


class SystemGateways:
    """This home's gateway, identified by its verified PID record plus the process start time."""

    def current(self) -> Optional[Identity]:
        from gateway.status import get_process_start_time, get_running_pid
        pid = get_running_pid(cleanup_stale=False)
        if pid is None:
            return None
        born = get_process_start_time(pid)
        return Identity(pid, float(born)) if born is not None else None

    def alive(self, ident: Identity) -> bool:
        from gateway.status import _pid_exists, get_process_start_time
        if not _pid_exists(ident.pid):
            return False
        born = get_process_start_time(ident.pid)
        return born is not None and float(born) == ident.birth

    def request_restart(self, ident: Identity) -> bool:
        if not self.alive(ident):
            return False
        try:
            os.kill(ident.pid, signal.SIGUSR1)
        except OSError:
            return False
        return True


def _self_identity() -> Optional[Identity]:
    from gateway.status import get_process_start_time
    born = get_process_start_time(os.getpid())
    return Identity(os.getpid(), float(born)) if born is not None else None


# ---------------------------------------------------------------------------------------- the handoff

@dataclass
class HandoffResult:
    status: str  # reloaded | failed | abandoned
    detail: str
    successor: Optional[Identity] = None
    bootstrapped_at: Optional[float] = None
    booted_out: bool = False
    events: list = field(default_factory=list)


def _sha256(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def run_handoff(
    home: Path, nonce: str, *,
    launchctl: Optional[Launchctl] = None, gateways: Optional[Gateways] = None,
    log: Callable[[str], None] = lambda _m: None,
    sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
    wall: Callable[[], float] = time.time, me: Optional[Identity] = None,
    give_up_s: float = DEFAULT_GIVE_UP_S, verify_s: float = DEFAULT_VERIFY_S,
    max_generations: int = DEFAULT_MAX_GENERATIONS, poll_s: float = 0.2,
) -> HandoffResult:
    """Perform the reload named by ``nonce`` (see the module docstring). Blocks on the home's reload
    lock, so concurrent handoffs run one after another; a handoff whose marker is gone or names
    another nonce does nothing."""
    launchctl = launchctl or SystemLaunchctl()
    gateways = gateways or SystemGateways()
    with reload_lock(home):
        marker = read_marker(home)
        if not marker or marker.get("nonce") != nonce or marker.get("state") not in ("requested", "waiting"):
            log(f"reload handoff {nonce}: superseded or abandoned before it started; nothing to do")
            return _finish(home, nonce, HandoffResult("abandoned", "marker gone or superseded"), write=False)
        me = me or _self_identity()
        marker.update(state="waiting", helper_pid=me.pid if me else os.getpid(),
                      helper_birth=me.birth if me else None, claimed_at=wall())
        _atomic_write_json(marker_path(home), marker)
        label, domain = marker["label"], marker["domain"]
        target, plist = f"{domain}/{label}", marker["plist"]
        log(f"reload handoff {nonce}: claimed for {target}; parking every gateway of this home")

        signalled: set = set()
        generations = 0
        ambiguous_since: Optional[float] = None
        while True:
            ident = gateways.current()
            if ident is not None:
                ambiguous_since = None
                if ident not in signalled:
                    if generations >= max_generations:
                        return _give_up(home, nonce, marker, log,
                                        f"{generations} gateway generations did not park; the service "
                                        "was left running on its current definition")
                    generations += 1
                    signalled.add(ident)
                    sent = gateways.request_restart(ident)
                    log(f"reload handoff {nonce}: gateway pid {ident.pid} asked to restart when idle "
                        f"(signal {'sent' if sent else 'not deliverable'}); waiting for it to exit, no deadline")
                while gateways.alive(ident):
                    sleep(poll_s)
                log(f"reload handoff {nonce}: gateway pid {ident.pid} has exited")
                continue
            state = launchctl.state(label)
            if state.absent_and_staying_absent:
                break
            # Unknown answer, a process the identity files do not name yet (a successor starting up,
            # which parks on the marker), or a KeepAlive revival still to come: wait, never stop.
            now = clock()
            ambiguous_since = now if ambiguous_since is None else ambiguous_since
            if now - ambiguous_since >= give_up_s:
                return _give_up(home, nonce, marker, log,
                                f"launchd state for {target} stayed unproven for {int(give_up_s)}s "
                                f"({state}); nothing was booted out")
            sleep(poll_s)

        # Proven: nothing runs for the label and launchd will not start it by itself. The successor
        # must not park, so the marker goes first; the lock still serializes other Hermes actors.
        with contextlib.suppress(OSError):
            marker_path(home).unlink()
        plist_text = ""
        with contextlib.suppress(OSError):
            plist_text = Path(plist).read_text(encoding="utf-8")
        result = HandoffResult("failed", "")
        deadline = clock() + verify_s
        if state.loaded:
            launchctl.bootout(target)
            result.booted_out = True
            log(f"reload handoff {nonce}: {target} had no process and no pending revival; booted out")
            # The old definition must be gone before bootstrap, or "loaded" below would be the old one.
            while not _proven_unloaded(launchctl.state(label)):
                if clock() >= deadline:
                    result.detail = f"{target} stayed registered after bootout; new definition not loaded"
                    log(f"reload handoff {nonce}: FAILED: {result.detail}")
                    return _finish(home, nonce, result)
                sleep(poll_s)
        started = wall()
        registered = False
        while clock() < deadline:
            launchctl.bootstrap(domain, plist)
            after = launchctl.state(label)
            if after.known and after.loaded:
                registered = True
                break
            sleep(1.0)
        if not registered:
            result.detail = f"bootstrap of {plist} never registered {target} within {int(verify_s)}s"
            log(f"reload handoff {nonce}: FAILED: {result.detail}")
            return _finish(home, nonce, result)
        result.bootstrapped_at = started
        kicked = False
        while clock() < deadline:
            ident = gateways.current()
            after = launchctl.state(label)
            # Start times are whole seconds on some hosts; a successor must not predate the bootstrap.
            if ident is not None and ident.birth >= started - 1.0 and after.known and after.pid:
                result.status, result.successor = "reloaded", ident
                result.detail = (f"successor gateway pid {ident.pid} started under the new definition "
                                 f"(plist sha256 {_sha256(plist_text)[:12]})")
                log(f"reload handoff {nonce}: {result.detail}")
                return _finish(home, nonce, result)
            if not kicked and after.known and after.loaded and after.pid is None:
                # RunAtLoad normally starts it; a plain kickstart starts a job that is not running
                # and is a no-op for one that is.
                launchctl.kickstart(target)
                kicked = True
            sleep(poll_s)
        result.detail = f"no gateway started under the new definition of {target} within {int(verify_s)}s"
        log(f"reload handoff {nonce}: FAILED: {result.detail}")
        return _finish(home, nonce, result)


def _proven_unloaded(state: JobState) -> bool:
    return state.known and not state.loaded


def _give_up(home: Path, nonce: str, marker: dict, log, detail: str) -> HandoffResult:
    """Stop without touching the service: put the previous plist back (so the next restart sees it
    stale and retries) and drop the marker (so no gateway keeps parking)."""
    previous = marker.get("previous")
    if isinstance(previous, str):
        with contextlib.suppress(OSError):
            Path(marker["plist"]).write_text(previous, encoding="utf-8")
    with contextlib.suppress(OSError):
        marker_path(home).unlink()
    log(f"reload handoff {nonce}: FAILED without any stop: {detail}")
    return _finish(home, nonce, HandoffResult("failed", detail))


def _finish(home: Path, nonce: str, result: HandoffResult, *, write: bool = True) -> HandoffResult:
    if write:
        payload = {"nonce": nonce, "status": result.status, "detail": result.detail,
                   "booted_out": result.booted_out, "bootstrapped_at": result.bootstrapped_at,
                   "finished_at": time.time()}
        if result.successor:
            payload.update(successor_pid=result.successor.pid, successor_birth=result.successor.birth)
        with contextlib.suppress(OSError):
            _atomic_write_json(result_path(home), payload)
    return result


# -------------------------------------------------------------------------------- the gateway's side

def should_park(home: Path, *, gateways_alive: Optional[Callable[[Identity], bool]] = None) -> bool:
    """True when a launchd-supervised gateway of ``home`` must exit 0 (not 75, not start): a claimed
    reload handoff is waiting for the label to go quiet. A marker whose helper is gone never parks
    anything, so a dead helper cannot leave the service down."""
    marker = read_marker(home)
    if not marker or marker.get("state") != "waiting":
        return False
    pid, birth = marker.get("helper_pid"), marker.get("helper_birth")
    if not isinstance(pid, int) or birth is None:
        return False
    alive = gateways_alive or SystemGateways().alive
    try:
        return bool(alive(Identity(pid, float(birth))))
    except Exception:
        return False


def supervised_gateway_should_park(home: Path) -> bool:
    """:func:`should_park`, for a gateway launchd runs from this home's plist only."""
    if os.environ.get("HERMES_SUPERVISED_CHILD") != "1" or sys.platform != "darwin":
        return False
    return should_park(home)


# ------------------------------------------------------------------------------------- the CLI's side

@dataclass
class HandoffRequest:
    nonce: str
    joined: bool  # an earlier request was already in progress; this one waits on it


def request_handoff(
    home: Path, *, label: str, domain: str, plist: Path, previous: Optional[str],
    launch: Callable[[str], bool], claim_timeout_s: float = DEFAULT_CLAIM_TIMEOUT_S,
    sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
    on_abandon: Callable[[str], None] = lambda _n: None,
) -> Optional[HandoffRequest]:
    """Record a reload request and launch its helper (``launch(nonce)``), or join the one in progress.

    Returns None when no helper could take it. Either the launch failed, or the helper never claimed
    its marker in ``claim_timeout_s``. In both cases the request is withdrawn under the lock, so a
    helper that starts late finds nothing to do, and the previous plist is restored. Nothing was
    booted out."""
    with reload_lock(home, blocking=False, timeout=2.0) as held:
        existing = read_marker(home)
        if existing and existing.get("state") in ("requested", "waiting"):
            if not (held and _stale(existing, claim_timeout_s)):
                return HandoffRequest(existing["nonce"], joined=True)
            _recover_stale(home, existing)
        if not held:
            # A helper holds the lock between dropping its marker and verifying its successor. It
            # bootstraps the plist on disk, which is this same generated text, so leave the file as
            # it is: restoring the old text here could race that bootstrap. Untracked, so None.
            return None
        nonce = uuid.uuid4().hex
        _atomic_write_json(marker_path(home), {
            "nonce": nonce, "state": "requested", "label": label, "domain": domain,
            "plist": str(plist), "previous": previous, "requested_at": time.time()})
    launched = False
    with contextlib.suppress(Exception):
        launched = bool(launch(nonce))
    if launched:
        deadline = clock() + claim_timeout_s
        while clock() < deadline:
            marker = read_marker(home)
            if not marker or marker.get("nonce") != nonce or marker.get("state") != "requested":
                return HandoffRequest(nonce, joined=False)  # claimed (or already finished)
            sleep(0.1)
    if _withdraw(home, nonce, plist, previous):
        on_abandon(nonce)
        return None
    return HandoffRequest(nonce, joined=False)  # claimed at the last moment


def _stale(marker: dict, claim_timeout_s: float) -> bool:
    """Called with the reload lock HELD by the caller. A claimed helper holds that lock from claim to
    finish and the kernel releases it when the helper dies, so a ``waiting`` marker seen under the
    lock belongs to a dead helper. A ``requested`` marker is stale once its claim window is long past."""
    if marker.get("state") == "waiting":
        return True
    requested_at = marker.get("requested_at")
    return not isinstance(requested_at, (int, float)) or time.time() - requested_at > 3 * claim_timeout_s


def _recover_stale(home: Path, marker: dict) -> None:
    """Undo a dead request: the previous plist goes back (launchd still holds that definition, as
    nothing was booted out before the marker would have been dropped), and the marker goes."""
    previous, plist = marker.get("previous"), marker.get("plist")
    if isinstance(previous, str) and plist:
        with contextlib.suppress(OSError):
            Path(plist).write_text(previous, encoding="utf-8")
    with contextlib.suppress(OSError):
        marker_path(home).unlink()
    _finish(home, str(marker.get("nonce")), HandoffResult("abandoned", "reload helper died; request recovered"))


def live_request(home: Path, *, claim_timeout_s: float = DEFAULT_CLAIM_TIMEOUT_S) -> Optional[str]:
    """The nonce of a reload request that is still being worked on, or None. A dead helper's request
    is recovered here (old plist restored, marker dropped), so nothing joins it forever."""
    marker = read_marker(home)
    if not marker or marker.get("state") not in ("requested", "waiting"):
        return None
    with reload_lock(home, blocking=False, timeout=0.5) as held:
        marker = read_marker(home)
        if not marker or marker.get("state") not in ("requested", "waiting"):
            return None
        if held and _stale(marker, claim_timeout_s):
            _recover_stale(home, marker)
            return None
        return marker.get("nonce")


def _withdraw(home: Path, nonce: str, plist: Path, previous: Optional[str]) -> bool:
    with reload_lock(home, blocking=False, timeout=5.0) as held:
        if not held:
            return False  # the helper holds the lock: it claimed after all
        marker = read_marker(home)
        if not marker or marker.get("nonce") != nonce or marker.get("state") != "requested":
            return False
        with contextlib.suppress(OSError):
            marker_path(home).unlink()
        if previous is not None:
            with contextlib.suppress(OSError):
                Path(plist).write_text(previous, encoding="utf-8")
        _finish(home, nonce, HandoffResult("abandoned", "reload helper never started"))
        return True


def wait_for_result(home: Path, nonce: str, timeout: float, *, sleep: Callable[[float], None] = time.sleep,
                    clock: Callable[[], float] = time.monotonic,
                    on_progress: Optional[Callable[[], None]] = None) -> Optional[dict]:
    deadline = clock() + max(timeout, 0.0)
    while True:
        result = read_result(home)
        if result and result.get("nonce") == nonce:
            return result
        if clock() >= deadline:
            return None
        if on_progress is not None:
            on_progress()
        sleep(0.5)


# ---------------------------------------------------------------------------------- helper process

def main(argv: Optional[list] = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Hermes launchd reload handoff (internal)")
    parser.add_argument("--home", required=True)
    parser.add_argument("--nonce", required=True)
    parser.add_argument("--log", required=True)
    parser.add_argument("--submit-label", default=None)
    args = parser.parse_args(argv)

    def _log(message: str) -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S %z")
        with contextlib.suppress(OSError), open(args.log, "a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {message}\n")

    try:
        result = run_handoff(Path(args.home), args.nonce, log=_log)
    except Exception as exc:  # never let a crash look like success
        _log(f"reload handoff {args.nonce}: FAILED with {exc.__class__.__name__}: {exc}")
        result = HandoffResult("failed", str(exc))
    finally:
        if args.submit_label:
            # A submitted job stays registered after it exits; removing our own label ends it.
            with contextlib.suppress(Exception):
                subprocess.run(["launchctl", "remove", args.submit_label], capture_output=True,
                               timeout=10, check=False)
    return 0 if result.status in ("reloaded", "abandoned") else 1


if __name__ == "__main__":
    raise SystemExit(main())
