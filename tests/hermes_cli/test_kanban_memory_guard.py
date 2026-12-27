"""Memory-aware kanban dispatch guard (OOF-30 / OOF-77).

Two production incidents shared the same failure shape: no
``kanban.max_in_progress`` configured, a busy board, and a small hosted VM —
the dispatcher fanned out 26-31 concurrent workers, the host swap-thrashed,
and the whole machine (dashboard included) became unreachable.

Covers the two safeguards added in response:

1. :func:`hermes_cli.kanban_db_dispatch.derive_default_max_in_progress` /
   :func:`hermes_cli.kanban_db_dispatch.resolve_max_in_progress` — memory-derived
   default global concurrency cap when the operator never set one.
2. The live memory-pressure guard inside ``dispatch_once`` — critical
   pressure spawns nothing; elevated pressure spawns at most one; unknown
   imposes no restriction (fail-open).
"""

from __future__ import annotations

import ctypes
import struct
from pathlib import Path
from unittest.mock import Mock

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


GIB = 1024 * 1024  # KiB per GiB


# ---------------------------------------------------------------------------
# derive_default_max_in_progress / resolve_max_in_progress
# ---------------------------------------------------------------------------


def test_derived_cap_small_vm_floors_at_two():
    # 1 GiB VM (the incident shape): 1024 // 512 = 2 workers.
    assert kbd.derive_default_max_in_progress({"mem_total_kib": 1 * GIB}) == 2
    # Even tiny VMs keep a floor of 2 so boards still make progress.
    assert kbd.derive_default_max_in_progress({"mem_total_kib": GIB // 4}) == 2




def test_derived_cap_fails_open_without_memtotal():
    assert kbd.derive_default_max_in_progress({}) is None
    assert kbd.derive_default_max_in_progress({"mem_total_kib": 0}) is None
    assert kbd.derive_default_max_in_progress({"mem_total_kib": -5}) is None
    assert kbd.derive_default_max_in_progress({"mem_total_kib": True}) is None
    assert kbd.derive_default_max_in_progress({"mem_total_kib": "1048576"}) is None


def test_resolve_max_in_progress_explicit_config_wins(monkeypatch):
    monkeypatch.setattr(
        kbd, "_system_memory_sample", lambda: {"mem_total_kib": 1 * GIB}
    )
    # Operator said 6 on a 1 GiB box — their call, even above the derived 2.
    assert kbd.resolve_max_in_progress(6) == 6
    assert kbd.resolve_max_in_progress(1) == 1


def test_resolve_max_in_progress_derives_when_unset(monkeypatch):
    monkeypatch.setattr(
        kbd, "_system_memory_sample", lambda: {"mem_total_kib": 1 * GIB}
    )
    assert kbd.resolve_max_in_progress(None) == 2


def test_resolve_max_in_progress_unset_and_unknown_memory_is_uncapped(monkeypatch):
    monkeypatch.setattr(kbd, "_system_memory_sample", dict)
    assert kbd.resolve_max_in_progress(None) is None


# ---------------------------------------------------------------------------
# _memory_pressure_level
# ---------------------------------------------------------------------------






# ---------------------------------------------------------------------------
# dispatch_once under pressure
# ---------------------------------------------------------------------------


def _pressure_sample(level: str) -> dict:
    total = 1 * GIB
    if level == "critical":
        return {"mem_available_kib": 32 * 1024, "mem_total_kib": total}
    if level == "elevated":
        return {"mem_available_kib": 100 * 1024, "mem_total_kib": total}
    return {"mem_available_kib": total // 2, "mem_total_kib": total}


def test_dispatch_spawns_nothing_under_critical_pressure(
    kanban_home, all_assignees_spawnable, monkeypatch,
):
    monkeypatch.setattr(
        kbd, "_system_memory_sample", lambda: _pressure_sample("critical")
    )
    spawns = []

    def fake_spawn(task, workspace, board=None):
        spawns.append(task.id)
        return 42

    with kbc.connect() as conn:
        for title in ("a", "b", "c"):
            kb.create_task(conn, title=title, assignee="alice")
        res = kbd.dispatch_once(conn, spawn_fn=fake_spawn)

    assert not spawns
    assert not res.spawned
    assert res.memory_pressure == "critical"


def test_dispatch_critical_pressure_defers_not_drops(
    kanban_home, all_assignees_spawnable, monkeypatch,
):
    """Tasks skipped under pressure stay 'ready' and spawn once memory clears."""
    sample = {"value": _pressure_sample("critical")}
    monkeypatch.setattr(kbd, "_system_memory_sample", lambda: sample["value"])
    spawns = []

    def fake_spawn(task, workspace, board=None):
        spawns.append(task.id)
        return 42

    with kbc.connect() as conn:
        task = kb.create_task(conn, title="a", assignee="alice")
        kbd.dispatch_once(conn, spawn_fn=fake_spawn)
        assert not spawns
        row = kb.get_task(conn, task)
        assert row is not None and row.status == "ready"

        sample["value"] = _pressure_sample("ok")
        res = kbd.dispatch_once(conn, spawn_fn=fake_spawn)

    assert spawns == [task]
    assert res.memory_pressure is None


def test_dispatch_elevated_pressure_spawns_at_most_one(
    kanban_home, all_assignees_spawnable, monkeypatch,
):
    monkeypatch.setattr(
        kbd, "_system_memory_sample", lambda: _pressure_sample("elevated")
    )
    spawns = []

    def fake_spawn(task, workspace, board=None):
        spawns.append(task.id)
        return 42

    with kbc.connect() as conn:
        for title in ("a", "b", "c"):
            kb.create_task(conn, title=title, assignee="alice")
        res = kbd.dispatch_once(conn, spawn_fn=fake_spawn)

    assert len(spawns) == 1
    assert res.memory_pressure == "elevated"


def test_dispatch_elevated_pressure_does_not_widen_tighter_budget(
    kanban_home, all_assignees_spawnable, monkeypatch,
):
    """A caller cap already at 0 remaining must not be widened to 1."""
    monkeypatch.setattr(
        kbd, "_system_memory_sample", lambda: _pressure_sample("elevated")
    )
    spawns = []

    def fake_spawn(task, workspace, board=None):
        spawns.append(task.id)
        return 42

    with kbc.connect() as conn:
        running = kb.create_task(conn, title="running", assignee="alice")
        kb.claim_task(conn, running)
        kb.create_task(conn, title="ready", assignee="bob")
        res = kbd.dispatch_once(conn, spawn_fn=fake_spawn, max_in_progress=1)

    assert not spawns
    assert not res.spawned


def test_dispatch_unknown_pressure_imposes_no_restriction(
    kanban_home, all_assignees_spawnable, monkeypatch,
):
    monkeypatch.setattr(kbd, "_system_memory_sample", dict)
    spawns = []

    def fake_spawn(task, workspace, board=None):
        spawns.append(task.id)
        return 42

    with kbc.connect() as conn:
        for title in ("a", "b", "c"):
            kb.create_task(conn, title=title, assignee="alice")
        res = kbd.dispatch_once(conn, spawn_fn=fake_spawn)

    assert len(spawns) == 3
    assert res.memory_pressure is None


def test_dispatch_critical_pressure_still_runs_reclaim_bookkeeping(
    kanban_home, all_assignees_spawnable, monkeypatch,
):
    """The guard must only stop NEW spawns — reclaim/promotion still run."""
    monkeypatch.setattr(
        kbd, "_system_memory_sample", lambda: _pressure_sample("critical")
    )
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="parent", assignee="alice")
        child = kb.create_task(
            conn, title="child", assignee="alice", parents=[parent],
        )
        conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (parent,))
        res = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 42)
        row = kb.get_task(conn, child)

    # Promotion (todo -> ready once parents are done) happened despite the
    # spawn freeze.
    assert res.memory_pressure == "critical"
    assert row is not None
    assert row.status == "ready"


# ---------------------------------------------------------------------------
# macOS swap-pressure admission cap (Studio overload, swap 90%)
#
# Under swap pressure the host cap drops to: 8 when uncapped, 1 at a static
# cap of 1, else min(8, static - 1). A failed probe keeps the reduced cap.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("static", "expected"),
    [(None, 8), (1, 1), (2, 1), (4, 3), (8, 7), (9, 8), (20, 8)],
)
def test_swap_pressure_cap_rule(static, expected):
    assert kbd._swap_pressure_cap(static) == expected


@pytest.mark.parametrize(
    ("total_mib", "used_mib", "free_pct", "level", "expected"),
    [
        (9216, 8021, 79, 1, None),  # 171 stalled ticks with normal kernel pressure
        (8192, 7373, 79, 2, "darwin-vm-pressure"),
        (8192, 1024, 79, 4, "darwin-vm-pressure"),
        (0, 0, 4, 1, "darwin-low-memory"),
        (32768, 16384, 79, 1, "darwin-high-swap"),
        (9216, 8021, 79, None, "swap-unavailable"),
        (9216, 8021, None, 1, "swap-unavailable"),
        (9216, 8021, 101, 1, "swap-unavailable"),
        (0, 0, 15, 1, None),
    ],
)
def test_darwin_pressure_admission(
    kanban_home, all_assignees_spawnable, monkeypatch,
    total_mib, used_mib, free_pct, level, expected,
):
    """Feed XNU sysctl wire values through the probe and dispatch the last free slot."""
    total, used = total_mib << 20, used_mib << 20
    readings = {
        b"vm.swapusage": struct.pack("=QQQIi", total, total - used, used, 16384, 1),
        b"kern.memorystatus_level": free_pct,
        b"kern.memorystatus_vm_pressure_level": level,
    }

    def read(name, output, length, new, newlen):
        value = readings[name]
        if value is None:
            return -1
        data = struct.pack("=i", value) if isinstance(value, int) else value
        assert ctypes.cast(length, ctypes.POINTER(ctypes.c_size_t))[0] == len(data)
        ctypes.memmove(output, data, len(data))
        return 0

    libc = Mock()
    libc.sysctlbyname.side_effect = read
    with monkeypatch.context() as probe:
        probe.setattr(ctypes, "CDLL", lambda name: libc)
        pressure = kbd._swap_pressure_from_usage(kbd.read_darwin_memory())
    spawns, res = _spawn_ready(
        1, swap=pressure, max_in_progress=4, running=3, monkeypatch=monkeypatch,
    )
    assert len(spawns) == (1 if expected is None else 0)
    assert res.memory_pressure == expected


@pytest.mark.platforms("macos")
def test_darwin_swap_probe_reads_real_sysctl():
    usage = kbd.read_darwin_memory()
    assert usage is not None
    assert usage.swap_used_bytes >= 0
    assert 0 <= usage.free_pct <= 100
    assert usage.pressure_level in (1, 2, 4)


def _spawn_ready(n, *, swap, max_in_progress, monkeypatch, running=0):
    monkeypatch.setattr(kbd, "_darwin_swap_pressure", lambda: swap)
    spawns = []

    def fake_spawn(task, workspace, board=None):
        spawns.append(task.id)
        return 42

    with kbc.connect() as conn:
        for i in range(running):
            tid = kb.create_task(conn, title=f"running-{i}", assignee="alice")
            kb.claim_task(conn, tid)
        for i in range(n):
            kb.create_task(conn, title=f"ready-{i}", assignee="alice")
        res = kbd.dispatch_once(
            conn, spawn_fn=fake_spawn, max_in_progress=max_in_progress,
        )
    return spawns, res


def test_swap_pressure_lowers_cap_4_to_3(
    kanban_home, all_assignees_spawnable, monkeypatch,
):
    spawns, res = _spawn_ready(
        6, swap="darwin-high-swap", max_in_progress=4, monkeypatch=monkeypatch,
    )
    assert len(spawns) == 3
    assert res.memory_pressure == "darwin-high-swap"


def test_no_swap_pressure_keeps_cap_4(
    kanban_home, all_assignees_spawnable, monkeypatch,
):
    spawns, res = _spawn_ready(
        6, swap=None, max_in_progress=4, monkeypatch=monkeypatch,
    )
    assert len(spawns) == 4
    assert res.memory_pressure is None


def test_swap_pressure_keeps_cap_1_at_1(
    kanban_home, all_assignees_spawnable, monkeypatch,
):
    spawns, _ = _spawn_ready(
        3, swap="darwin-high-swap", max_in_progress=1, monkeypatch=monkeypatch,
    )
    assert len(spawns) == 1


def test_swap_pressure_caps_uncapped_host_at_8(
    kanban_home, all_assignees_spawnable, monkeypatch,
):
    spawns, res = _spawn_ready(
        12, swap="darwin-high-swap", max_in_progress=None, monkeypatch=monkeypatch,
    )
    assert len(spawns) == 8
    assert res.memory_pressure == "darwin-high-swap"


def test_swap_probe_failure_keeps_reduced_cap(
    kanban_home, all_assignees_spawnable, monkeypatch,
):
    swap = kbd._swap_pressure_from_usage(None)
    spawns, res = _spawn_ready(
        6, swap=swap, max_in_progress=4, monkeypatch=monkeypatch,
    )
    assert len(spawns) == 3
    assert res.memory_pressure == "swap-unavailable"


def test_swap_pressure_counts_already_running_workers(
    kanban_home, all_assignees_spawnable, monkeypatch,
):
    """Reduced cap 3 with 2 running leaves room for exactly 1 more."""
    spawns, _ = _spawn_ready(
        5, swap="darwin-high-swap", max_in_progress=4, running=2,
        monkeypatch=monkeypatch,
    )
    assert len(spawns) == 1


def test_swap_pressure_counts_other_boards_against_host_cap(
    kanban_home, all_assignees_spawnable, monkeypatch,
):
    """Per-host accounting survives: other boards' workers use the reduced cap."""
    monkeypatch.setattr(kbd, "count_running_tasks_other_boards", lambda board=None: 2)
    spawns, _ = _spawn_ready(
        5, swap="darwin-high-swap", max_in_progress=4, monkeypatch=monkeypatch,
    )
    assert len(spawns) == 1


def test_critical_memory_still_wins_over_swap_cap(
    kanban_home, all_assignees_spawnable, monkeypatch,
):
    monkeypatch.setattr(
        kbd, "_system_memory_sample", lambda: _pressure_sample("critical")
    )
    spawns, res = _spawn_ready(
        4, swap="darwin-high-swap", max_in_progress=4, monkeypatch=monkeypatch,
    )
    assert not spawns
    assert res.memory_pressure == "critical"


def test_elevated_memory_still_limits_to_one_under_swap_cap(
    kanban_home, all_assignees_spawnable, monkeypatch,
):
    monkeypatch.setattr(
        kbd, "_system_memory_sample", lambda: _pressure_sample("elevated")
    )
    spawns, res = _spawn_ready(
        4, swap="darwin-high-swap", max_in_progress=None, monkeypatch=monkeypatch,
    )
    assert len(spawns) == 1
    assert res.memory_pressure == "elevated"
