"""macOS memory-pressure admission guard (faked probe output, no real host)."""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_mem_guard as mg

VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               {free}.
Pages active:                            400000.
Pages purgeable:                          {purg}.
"""
SWAP = "vm.swapusage: total = {t}M  used = {u}M  free = {f}M  (encrypted)"
MEMP = "System-wide memory free percentage: {p}%"
RAM = 16 * 1024 ** 3  # 16 GiB -> 1,048,576 pages of 16 KiB


def _fake_run(free_pct_ram, swap_pct=0, kernel=None, free_reported=None):
    pages = int(RAM / 16384 * free_pct_ram / 100)
    outputs = {
        "vm_stat": VM_STAT.format(free=pages, purg=0),
        "memory_pressure": MEMP.format(
            p=free_reported if free_reported is not None else int(free_pct_ram)),
    }

    def run(argv):
        key = argv[0]
        if key == "sysctl":
            name = argv[-1]
            if name == "hw.memsize":
                return str(RAM)
            if name == "vm.swapusage":
                return SWAP.format(t=2048, u=2048 * swap_pct / 100, f=0)
            if name == "kern.memorystatus_vm_pressure_level":
                return None if kernel is None else str(kernel)
        return outputs.get(key)
    return run


# ---- parsers ---------------------------------------------------------------

def test_parse_vm_stat_and_swap_and_pressure():
    vm = mg.parse_vm_stat(VM_STAT.format(free=1000, purg=250))
    assert vm == {"page_size": 16384, "free": 1000, "purgeable": 250}
    sw = mg.parse_swapusage(SWAP.format(t="4096.00", u="1024.00", f="3072.00"))
    assert sw == {"total_mb": 4096.0, "used_mb": 1024.0}
    assert mg.parse_swapusage("vm.swapusage: total = 2.00G  used = 1.00G") == {
        "total_mb": 2048.0, "used_mb": 1024.0}
    assert mg.parse_memory_pressure(MEMP.format(p=37)) == 37.0
    assert mg.parse_vm_stat("garbage") is None
    assert mg.parse_memory_pressure("nope") is None


def test_purgeable_counts_as_available():
    s = mg.probe_macos(lambda argv: {
        "vm_stat": VM_STAT.format(free=0, purg=int(RAM / 16384 * 0.5)),
        "memory_pressure": None,
    }.get(argv[0]) if argv[0] != "sysctl" else (
        str(RAM) if argv[-1] == "hw.memsize" else None))
    assert s is not None and s.avail_pct == pytest.approx(50.0, abs=0.1)


# ---- classification ---------------------------------------------------------

@pytest.mark.parametrize("kw,expected", [
    (dict(free_pct_ram=40), mg.GREEN),
    (dict(free_pct_ram=15), mg.YELLOW),
    (dict(free_pct_ram=5), mg.RED),
    (dict(free_pct_ram=40, swap_pct=75), mg.YELLOW),
    (dict(free_pct_ram=40, swap_pct=95), mg.YELLOW),   # swap alone is not red
    (dict(free_pct_ram=12, swap_pct=95), mg.RED),
    (dict(free_pct_ram=40, kernel=2), mg.YELLOW),
    (dict(free_pct_ram=40, kernel=4), mg.RED),
])
def test_classify(kw, expected):
    assert mg.classify(mg.probe_macos(_fake_run(**kw))) == expected


def test_probe_failure_is_unknown():
    assert mg.probe_macos(lambda argv: None) is None
    assert mg.classify(None) == mg.UNKNOWN


# ---- heavy / light ------------------------------------------------------------

def test_is_heavy_task():
    assert mg.is_heavy_task("build [heavy] thing")
    assert mg.is_heavy_task("x", "tags: local")
    assert mg.is_heavy_task("x", "", ["heavy"])
    assert mg.is_heavy_task("x", "#heavy run")
    assert not mg.is_heavy_task("plain card")
    assert not mg.is_heavy_task("[heavy] but [io]")
    assert not mg.is_heavy_task("the local branch is heavyweight")


# ---- controller: AIMD + hysteresis ------------------------------------------------

class Rig:
    def __init__(self, platform="darwin"):
        self.t = 0.0
        self.sample = mg.Sample(50, 0, 50, 1)
        self.reaps = 0
        self.g = mg.MemAdmissionGuard(
            probe=lambda: self.sample, clock=lambda: self.t,
            reaper=lambda: setattr(self, "reaps", self.reaps + 1),
            platform=platform)

    def tick(self, running=10, ceiling=64, dt=10.0):
        self.t += dt
        return self.g.evaluate(running, ceiling)

    def set(self, level):
        self.sample = {"g": mg.Sample(50, 0, 50, 1),
                       "y": mg.Sample(15, 0, 15, 1),
                       "r": mg.Sample(3, 0, 3, 1)}[level]


def test_non_macos_is_noop():
    r = Rig(platform="linux")
    assert r.tick() is None


def test_green_admits_to_ceiling():
    r = Rig()
    a = r.tick(running=10, ceiling=64)
    assert (a.level, a.limit, a.allow_heavy, a.allow_any) == ("green", 64, True, True)


def test_yellow_pauses_heavy_and_decreases_multiplicatively():
    r = Rig()
    r.tick()
    r.set("y")
    a = r.tick(running=20)
    assert a.level == "yellow" and a.allow_any and not a.allow_heavy
    assert a.limit == 10  # 20 * 0.5
    a = r.tick(running=10)
    assert a.limit == 5


def test_red_holds_all_and_reaps_once_per_interval():
    r = Rig()
    r.set("r")
    a = r.tick()
    assert a.level == "red" and not a.allow_any
    assert r.reaps == 1
    r.tick()
    assert r.reaps == 1           # rate-limited
    r.tick(dt=mg.REAP_INTERVAL_S)
    assert r.reaps == 2


def test_hysteresis_recovery_is_gradual():
    r = Rig()
    r.set("y")
    r.tick(running=20)            # limit 10
    r.set("g")
    for _ in range(mg.GREEN_STREAK_TO_RECOVER - 1):
        a = r.tick(running=5)
        assert a.level == "yellow" and not a.allow_heavy   # not yet
    a = r.tick(running=5)
    assert a.level == "green" and a.allow_heavy
    assert a.limit == 12          # 10 + INCREASE_STEP
    a = r.tick(running=5)
    assert a.limit == 14          # additive increase continues


def test_red_clears_only_after_streak_and_passes_through_yellow():
    r = Rig()
    r.set("r")
    r.tick()
    r.set("g")
    a = r.tick()
    assert a.level == "red"       # one good sample is not enough
    a = r.tick()
    assert a.level == "yellow" and a.allow_any and not a.allow_heavy


def test_samples_deduped_within_interval():
    r = Rig()
    r.tick()
    r.set("r")
    a = r.tick(dt=1.0)            # within MIN_EVAL_INTERVAL_S: reuse decision
    assert a.level == "green"


def test_unknown_probe_fails_open():
    r = Rig()
    r.sample = None
    assert r.tick() is None


def test_limit_clamped_to_ceiling():
    r = Rig()
    assert r.tick(ceiling=4).limit == 4


# ---- dispatcher integration --------------------------------------------------------

@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _adm(level, limit=64):
    return mg.Admission(level, limit, allow_heavy=level == "green",
                        allow_any=level != "red")


def _dispatch(monkeypatch, adm, titles, **kw):
    monkeypatch.setattr(kbd, "_mem_admission", lambda *_a, **_k: adm)
    spawns = []

    def fake_spawn(task, workspace, board=None):
        spawns.append(task.title)
        return 42

    with kbc.connect() as conn:
        for t in titles:
            kb.create_task(conn, title=t, assignee="alice")
        res = kbd.dispatch_once(conn, spawn_fn=fake_spawn, **kw)
        rows = {r["title"]: r["status"] for r in conn.execute(
            "SELECT title, status FROM tasks")}
    return res, spawns, rows


def test_dispatch_red_holds_spawns_and_keeps_cards_ready(
        kanban_home, all_assignees_spawnable, monkeypatch):
    res, spawns, rows = _dispatch(monkeypatch, _adm("red"), ["a", "b [io]"])
    assert spawns == [] and res.memory_pressure == "critical"
    assert set(rows.values()) == {"ready"}


def test_dispatch_yellow_spawns_light_only(
        kanban_home, all_assignees_spawnable, monkeypatch):
    res, spawns, rows = _dispatch(
        monkeypatch, _adm("yellow"), ["h [heavy]", "l [light]", "plain"])
    assert sorted(spawns) == ["l [light]", "plain"]
    assert len(res.skipped_heavy_memory) == 1
    assert rows["h [heavy]"] == "ready"      # deferred, not dropped
    assert res.memory_pressure == "elevated"


def test_dispatch_yellow_limit_caps_total(
        kanban_home, all_assignees_spawnable, monkeypatch):
    _, spawns, _ = _dispatch(monkeypatch, _adm("yellow", limit=2),
                             ["a", "b", "c", "d"])
    assert len(spawns) == 2


def test_dispatch_green_admits_heavy(
        kanban_home, all_assignees_spawnable, monkeypatch):
    _, spawns, _ = _dispatch(monkeypatch, _adm("green"), ["h [heavy]", "l"])
    assert len(spawns) == 2


def test_dispatch_none_admission_is_unchanged(
        kanban_home, all_assignees_spawnable, monkeypatch):
    _, spawns, _ = _dispatch(monkeypatch, None, ["h [heavy]", "l"])
    assert len(spawns) == 2
