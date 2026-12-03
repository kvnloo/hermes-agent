"""Admission-safe launchd reload handoff (t_730c3f59).

A simulated launchd drives the real handoff. ``bootout`` kills whatever process runs for the label
right then, ``KeepAlive`` revives any non-zero exit after a throttle, and ``RunAtLoad`` starts the
bootstrapped definition. The invariant every case checks: **no process is ever killed by a
bootout**, including a KeepAlive successor that took work before the reload got to it. No real
``launchctl`` runs here.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import pytest

from hermes_cli import gateway_launchd_handoff as h

HELPER = h.Identity(999, 5.0)
LABEL, DOMAIN = "ai.hermes.gateway", "gui/501"


@dataclass
class Proc:
    pid: int
    birth: float
    definition: str
    honours_marker: bool  # new code parks on the marker; the old runtime exits 75 regardless
    work_s: float = 0.0
    restart_at: Optional[float] = None
    admitted: bool = False
    identified_at: float = 0.0  # when its PID record becomes readable


@dataclass
class World:
    home: Path
    plist: Path
    revive_after: float = 0.5
    successor_honours_marker: bool = True
    successor_work_s: float = 0.0
    unknown_until: float = -1.0
    identify_delay: float = 0.0
    run_at_load: bool = True
    t: float = 10.0
    loaded: bool = True
    definition: str = "old"
    proc: Optional[Proc] = None
    last_exit: Optional[int] = None
    exited_at: Optional[float] = None
    next_pid: int = 200
    killed: list = field(default_factory=list)
    calls: list = field(default_factory=list)
    history: list = field(default_factory=list)

    # ------------------------------------------------------------------ processes
    def start(self, *, honours: bool, work_s: float = 0.0) -> Proc:
        self.next_pid += 1
        proc = Proc(self.next_pid, self.t, self.definition, honours, work_s,
                    identified_at=self.t + self.identify_delay)
        self.history.append(proc)
        if honours and h.should_park(self.home, gateways_alive=lambda i: i == HELPER):
            # Startup check before any admission: park at once (exit 0).
            self._exit(0)
            return proc
        proc.admitted = True  # it serves: chats and kanban workers can be admitted from now on
        self.proc = proc
        return proc

    def _exit(self, code):
        self.proc = None
        self.last_exit = code
        self.exited_at = self.t

    def tick(self, dt: float) -> None:
        self.t += dt
        p = self.proc
        if p and p.restart_at is not None and self.t >= p.restart_at + p.work_s:
            parks = p.honours_marker and h.should_park(self.home, gateways_alive=lambda i: i == HELPER)
            self._exit(0 if parks else 75)
        if (self.proc is None and self.loaded and self.last_exit not in (None, 0)
                and self.t >= self.exited_at + self.revive_after):
            self.start(honours=self.successor_honours_marker, work_s=self.successor_work_s)

    # ------------------------------------------------------------------ adapters
    def launchctl(self):
        world = self

        class _L:
            def state(self, label):
                world.calls.append(("list", world.t))
                if world.t < world.unknown_until:
                    return h.JobState(known=False)
                if not world.loaded:
                    return h.JobState(known=True, loaded=False)
                return h.JobState(True, True, world.proc.pid if world.proc else None, world.last_exit)

            def bootout(self, target):
                world.calls.append(("bootout", world.t))
                if world.proc is not None:
                    world.killed.append(world.proc)
                    world.proc = None
                world.loaded = False
                return 0

            def bootstrap(self, domain, plist):
                world.calls.append(("bootstrap", world.t))
                if world.loaded:
                    return 5
                world.loaded = True
                world.definition = Path(plist).read_text()
                world.last_exit = None
                if world.run_at_load:
                    world.start(honours=True)
                return 0

            def kickstart(self, target):
                world.calls.append(("kickstart", world.t))
                if world.loaded and world.proc is None:
                    world.start(honours=True)
                return 0

        return _L()

    def gateways(self):
        world = self

        class _G:
            def current(self):
                p = world.proc
                if p is None or world.t < p.identified_at:
                    return None
                return h.Identity(p.pid, p.birth)

            def alive(self, ident):
                p = world.proc
                return p is not None and (p.pid, p.birth) == (ident.pid, ident.birth)

            def request_restart(self, ident):
                if not self.alive(ident):
                    return False
                world.proc.restart_at = world.t
                return True

        return _G()

    def run(self, nonce, **kw):
        kw.setdefault("give_up_s", 60.0)
        kw.setdefault("verify_s", 30.0)
        return h.run_handoff(self.home, nonce, launchctl=self.launchctl(), gateways=self.gateways(),
                             sleep=self.tick, clock=lambda: self.t, wall=lambda: self.t, me=HELPER, **kw)


@pytest.fixture
def world(tmp_path):
    home = tmp_path / "home"
    plist = tmp_path / f"{LABEL}.plist"
    plist.write_text("new")  # the CLI already rewrote it; launchd still holds "old"
    w = World(home=home, plist=plist)
    return w


def _write_request(world, previous="old") -> str:
    nonce = "n1"
    h._atomic_write_json(h.marker_path(world.home), {
        "nonce": nonce, "state": "requested", "label": LABEL, "domain": DOMAIN,
        "plist": str(world.plist), "previous": previous, "requested_at": time.time()})
    return nonce


def _assert_reloaded(world, result):
    assert result.status == "reloaded", result.detail
    assert world.killed == [], [(p.pid, p.admitted) for p in world.killed]
    assert world.proc is not None and world.proc.definition == "new"
    assert result.successor == h.Identity(world.proc.pid, world.proc.birth)
    assert not h.marker_path(world.home).exists()


def test_old_runtime_exit_75_successor_parks_before_admitting(world):
    """First deployment: the old runtime exits 75 and KeepAlive revives a successor on the old
    definition. The successor checks the marker before admitting anything and parks."""
    world.proc = old = Proc(100, 1.0, "old", honours_marker=False, work_s=3.0, admitted=True)
    result = world.run(_write_request(world))
    _assert_reloaded(world, result)
    successors = [p for p in world.history if p.definition == "old"]
    assert successors and not any(p.admitted for p in successors)
    # Bootout only once nothing ran for the label and nothing was about to be revived.
    bootout_t = next(t for verb, t in world.calls if verb == "bootout")
    assert bootout_t > old.restart_at + old.work_s


def test_replacement_already_live_before_reregistration_is_parked_not_killed(world):
    """The revived successor is already serving (admitted work) before the helper starts: it gets
    its own graceful restart, finishes its work, parks, and only then is the label booted out."""
    world.proc = Proc(150, 9.0, "old", honours_marker=True, work_s=4.0, admitted=True)
    live = world.proc
    result = world.run(_write_request(world))
    _assert_reloaded(world, result)
    bootout_t = next(t for verb, t in world.calls if verb == "bootout")
    assert bootout_t >= live.restart_at + live.work_s


def test_successor_that_ignores_the_marker_is_never_booted_out(world):
    """A runtime that never parks (each exit revived, each successor serving) exhausts the
    generation budget: the helper gives up with the service running, restores the old plist."""
    world.successor_honours_marker = False
    world.successor_work_s = 1.0
    world.proc = Proc(100, 1.0, "old", honours_marker=False, work_s=1.0, admitted=True)
    result = world.run(_write_request(world), max_generations=3)
    assert result.status == "failed"
    assert world.killed == []
    assert not any(verb == "bootout" for verb, _ in world.calls)
    assert world.plist.read_text() == "old"  # the next restart sees it stale again and retries
    assert not h.marker_path(world.home).exists()  # nothing keeps parking


def test_delayed_successor_is_waited_for_not_raced(world):
    """KeepAlive throttles the revival (30 s live). During that window launchd shows no PID but a
    non-zero last exit: a revival is coming, so absence is not proven and there is no bootout."""
    world.revive_after = 30.0
    world.proc = Proc(100, 1.0, "old", honours_marker=False, work_s=1.0, admitted=True)
    result = world.run(_write_request(world))
    _assert_reloaded(world, result)
    successor = next(p for p in world.history if p.definition == "old")
    bootout_t = next(t for verb, t in world.calls if verb == "bootout")
    assert bootout_t >= successor.birth  # waited out the throttle; the successor parked first


def test_unknown_launchd_state_never_implies_safe_bootout(world):
    """launchctl never answers definitively: give up without any stop, old plist back."""
    world.unknown_until = 1e9
    world.proc = None
    world.last_exit = 0
    result = world.run(_write_request(world), give_up_s=5.0)
    assert result.status == "failed"
    assert not any(verb in ("bootout", "bootstrap", "kickstart") for verb, _ in world.calls)
    assert world.plist.read_text() == "old"


def test_unidentified_running_pid_is_never_booted_out(world):
    """launchd runs a process whose gateway PID record is not readable yet: no identity, no stop.
    The helper waits until it is identified, asks it to restart, and it parks."""
    world.identify_delay = 3.0
    world.proc = None
    world.last_exit = 75
    world.exited_at = world.t
    world.revive_after = 0.2
    result = world.run(_write_request(world))
    _assert_reloaded(world, result)


def test_bootstrap_without_run_at_load_kickstarts_plainly_and_verifies_a_fresh_successor(world):
    world.run_at_load = False
    world.proc = None
    world.last_exit = 0
    result = world.run(_write_request(world))
    _assert_reloaded(world, result)
    assert [v for v, _ in world.calls if v == "kickstart"] == ["kickstart"]
    assert result.successor.birth >= result.bootstrapped_at - 1.0


def test_helper_launch_failure_restores_the_plist_and_touches_nothing(world):
    def _boom(_nonce):
        raise OSError("launchctl submit unavailable")

    abandoned = []
    req = h.request_handoff(world.home, label=LABEL, domain=DOMAIN, plist=world.plist, previous="old",
                            launch=_boom, on_abandon=abandoned.append, sleep=lambda _s: None)
    assert req is None and len(abandoned) == 1
    assert world.plist.read_text() == "old"
    assert not h.marker_path(world.home).exists()
    # A helper that somehow starts later for that nonce does nothing at all.
    late = world.run(abandoned[0])
    assert late.status == "abandoned" and world.calls == []


def test_helper_identity_failure_withdraws_the_request(world):
    """``launchctl submit`` returned but the helper never claimed its marker (wrong python, lost
    job): the request is withdrawn under the lock, so a late helper finds nothing to do."""
    clock = {"t": 0.0}

    def _sleep(s):
        clock["t"] += s

    req = h.request_handoff(world.home, label=LABEL, domain=DOMAIN, plist=world.plist, previous="old",
                            launch=lambda _n: True, sleep=_sleep, clock=lambda: clock["t"],
                            claim_timeout_s=2.0)
    assert req is None
    assert world.plist.read_text() == "old"
    result = h.read_result(world.home)
    assert result["status"] == "abandoned"
    assert world.run(result["nonce"]).status == "abandoned"
    assert world.calls == []


def test_concurrent_restart_joins_the_handoff_in_progress(world):
    first = _write_request(world)
    launched = []
    req = h.request_handoff(world.home, label=LABEL, domain=DOMAIN, plist=world.plist, previous="new",
                            launch=lambda n: launched.append(n) or True, sleep=lambda _s: None)
    assert req == h.HandoffRequest(first, joined=True)
    assert launched == []  # no second helper


def test_a_dead_helpers_request_is_recovered_not_joined_forever(world):
    """A helper killed mid-wait leaves a ``waiting`` marker but no lock holder (the kernel released
    its flock). The next restart restores the old plist and drops the marker instead of joining a
    request nobody works on, and no gateway parks for it."""
    nonce = _write_request(world, previous="old")
    marker = h.read_marker(world.home)
    marker.update(state="waiting", helper_pid=999_999, helper_birth=1.0)
    h._atomic_write_json(h.marker_path(world.home), marker)
    assert h.live_request(world.home) is None
    assert world.plist.read_text() == "old"
    assert h.read_marker(world.home) is None
    assert h.read_result(world.home)["nonce"] == nonce


def test_a_live_helpers_request_is_joined(world):
    """The same marker while its helper holds the lock: in progress, joined."""
    nonce = _write_request(world)
    entered, release = threading.Event(), threading.Event()

    def _helper():
        with h.reload_lock(world.home):
            entered.set()
            release.wait(5)

    t = threading.Thread(target=_helper)
    t.start()
    try:
        assert entered.wait(5)
        marker = h.read_marker(world.home)
        marker.update(state="waiting", helper_pid=1, helper_birth=1.0)
        h._atomic_write_json(h.marker_path(world.home), marker)
        assert h.live_request(world.home) == nonce
    finally:
        release.set()
        t.join(5)


def test_two_helpers_for_one_request_reload_once(world):
    world.proc = Proc(100, 1.0, "old", honours_marker=True, work_s=1.0, admitted=True)
    nonce = _write_request(world)
    assert world.run(nonce).status == "reloaded"
    assert world.run(nonce).status == "abandoned"
    assert [v for v, _ in world.calls].count("bootout") == 1
    assert [v for v, _ in world.calls].count("bootstrap") == 1
    assert world.killed == []


def test_handoffs_are_serialized_by_the_home_lock(tmp_path):
    """A second helper blocks on the lock until the first is done; it never interleaves."""
    home = tmp_path / "home"
    order = []
    entered = threading.Event()
    release = threading.Event()

    def _first():
        with h.reload_lock(home):
            order.append("first-in")
            entered.set()
            release.wait(5)
            order.append("first-out")

    t1 = threading.Thread(target=_first)
    t1.start()
    assert entered.wait(5)
    t2 = threading.Thread(target=lambda: h.run_handoff(home, "nobody", log=lambda m: order.append("second")))
    t2.start()
    time.sleep(0.2)
    assert order == ["first-in"]  # the second is waiting on the lock
    release.set()
    t1.join(5)
    t2.join(5)
    assert order == ["first-in", "first-out", "second"]


def test_should_park_only_for_a_live_claimed_helper(tmp_path):
    home = tmp_path / "home"
    assert h.should_park(home) is False
    h._atomic_write_json(h.marker_path(home), {"nonce": "x", "state": "requested"})
    assert h.should_park(home, gateways_alive=lambda _i: True) is False
    h._atomic_write_json(h.marker_path(home), {"nonce": "x", "state": "waiting",
                                               "helper_pid": 999, "helper_birth": 5.0})
    assert h.should_park(home, gateways_alive=lambda i: i == HELPER) is True
    assert h.should_park(home, gateways_alive=lambda _i: False) is False  # dead helper: never park


@pytest.mark.parametrize("rc,out,expected", [
    (113, "", h.JobState(True, False)),
    (0, '{\n\t"LastExitStatus" = 0;\n\t"Label" = "x";\n};', h.JobState(True, True, None, 0)),
    (0, '{\n\t"LastExitStatus" = 19200;\n\t"PID" = 4242;\n};', h.JobState(True, True, 4242, 19200)),
    (0, "", h.JobState(False)),
    (5, "", h.JobState(False)),
])
def test_launchctl_list_parsing_is_conservative(rc, out, expected):
    assert h.parse_launchctl_list(rc, out) == expected


def test_system_launchctl_never_sends_kickstart_kill(monkeypatch):
    seen = []

    def _run(argv, **_kw):
        seen.append(argv)

        class R:
            returncode, stdout = 0, ""
        return R()

    monkeypatch.setattr(h.subprocess, "run", _run)
    lc = h.SystemLaunchctl()
    lc.kickstart("gui/501/x")
    assert seen == [["launchctl", "kickstart", "gui/501/x"]]
