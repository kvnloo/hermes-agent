"""``kanban_pre_claim``: the dispatcher asks plugins before it claims a row.

``kanban_task_claimed`` fires after the claim commits and its return is
discarded, so a plugin could only watch a card it wanted to keep off this host
spawn anyway. ``kanban_pre_claim`` runs per ready/review row BEFORE the claim:
a callback that returns ``{"action": "defer", "reason": ...}`` leaves the card
in its column, unclaimed, with no run and no failure counted. The dispatcher
asks again on the next tick, so the card moves as soon as the plugin stops
deferring it. A callback that raises or returns anything else is ignored: a
broken plugin must never stop the board.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.plugins import VALID_HOOKS, get_plugin_manager


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def pre_claim(monkeypatch):
    """Install one pre-claim callback; ``calls`` records its kwargs."""
    mgr = get_plugin_manager()
    saved = {k: list(v) for k, v in mgr._hooks.items()}
    calls: list[dict] = []

    def install(fn):
        def cb(**kw):
            calls.append(kw)
            return fn(**kw)
        mgr._hooks.setdefault("kanban_pre_claim", []).append(cb)

    try:
        yield install, calls
    finally:
        mgr._hooks = saved


def _events(conn, tid, kind):
    return [r for r in conn.execute(
        "SELECT kind, payload FROM task_events WHERE task_id = ? AND kind = ?", (tid, kind))]


def test_hook_is_a_valid_hook_name():
    assert "kanban_pre_claim" in VALID_HOOKS


def test_defer_leaves_the_card_ready_unclaimed_and_unfailed(kanban_home, all_assignees_spawnable, pre_claim):
    install, calls = pre_claim
    install(lambda **kw: {"action": "defer", "reason": "placement: boat"})
    spawned = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="OpenMC fix", assignee="alice")
        res = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: spawned.append(a) or 4242)
        row = conn.execute("SELECT status, claim_lock, consecutive_failures FROM tasks WHERE id = ?",
                           (tid,)).fetchone()
        runs = conn.execute("SELECT count(*) FROM task_runs WHERE task_id = ?", (tid,)).fetchone()[0]
        deferred = _events(conn, tid, "claim_deferred")
    assert spawned == []
    assert res.spawned == []
    assert res.claim_deferred == [(tid, "placement: boat")]
    assert (row["status"], row["claim_lock"], row["consecutive_failures"] or 0) == ("ready", None, 0)
    assert runs == 0
    assert len(deferred) == 1 and "placement: boat" in deferred[0]["payload"]
    assert calls[0]["task_id"] == tid and calls[0]["assignee"] == "alice" and calls[0]["lane"] == "ready"


def test_repeat_defers_write_one_event_until_the_reason_changes(kanban_home, all_assignees_spawnable, pre_claim):
    install, _ = pre_claim
    reason = {"r": "placement: boat"}
    install(lambda **kw: {"action": "defer", "reason": reason["r"]})
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="OpenMC fix", assignee="alice")
        for _ in range(3):
            kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 4242)
        assert len(_events(conn, tid, "claim_deferred")) == 1
        reason["r"] = "placement: boat unavailable"
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 4242)
        assert len(_events(conn, tid, "claim_deferred")) == 2


def test_the_card_spawns_on_the_first_tick_after_the_plugin_stops_deferring(
        kanban_home, all_assignees_spawnable, pre_claim):
    install, _ = pre_claim
    state = {"defer": True}
    install(lambda **kw: {"action": "defer", "reason": "placement: wait"} if state["defer"] else None)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="z0live gate", assignee="alice")
        assert kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 4242).spawned == []
        state["defer"] = False
        res = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 4242)
    assert [r[0] for r in res.spawned] == [tid]


def test_none_or_other_returns_do_not_defer(kanban_home, all_assignees_spawnable, pre_claim):
    install, _ = pre_claim
    install(lambda **kw: None)
    install(lambda **kw: {"action": "allow"})
    install(lambda **kw: "defer")
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="z0live gate", assignee="alice")
        res = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 4242)
    assert [r[0] for r in res.spawned] == [tid]


def test_a_raising_callback_fails_open(kanban_home, all_assignees_spawnable, pre_claim):
    install, _ = pre_claim

    def boom(**kw):
        raise RuntimeError("plugin bug")

    install(boom)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="z0live gate", assignee="alice")
        res = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 4242)
    assert [r[0] for r in res.spawned] == [tid]


def test_only_the_deferred_card_waits(kanban_home, all_assignees_spawnable, pre_claim):
    install, _ = pre_claim
    with kbc.connect() as conn:
        boat = kb.create_task(conn, title="OpenMC fix", assignee="alice")
        studio = kb.create_task(conn, title="z0live gate", assignee="bob")
        install(lambda **kw: {"action": "defer", "reason": "placement: boat"} if kw["task_id"] == boat else None)
        res = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 4242)
    assert [r[0] for r in res.spawned] == [studio]
    assert [d[0] for d in res.claim_deferred] == [boat]


def test_no_subscriber_means_no_hook_call_and_normal_dispatch(kanban_home, all_assignees_spawnable):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="z0live gate", assignee="alice")
        res = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 4242)
    assert [r[0] for r in res.spawned] == [tid]
    assert res.claim_deferred == []


def test_vetoed_review_card_does_not_hold_the_only_slot(kanban_home, all_assignees_spawnable, pre_claim):
    """Regression (t_71affed8): a review row the pre-claim veto refuses must not reserve the ready
    lane's last spawn slot, tick after tick."""
    install, _ = pre_claim
    with kbc.connect() as conn:
        review = kb.create_task(conn, title="capped review", assignee="alice")
        ready = kb.create_task(conn, title="eligible ready", assignee="bob")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='review', priority=5 WHERE id=?", (review,))
        install(lambda **kw: {"action": "defer", "reason": "cap"} if kw["task_id"] == review else None)
        res = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 4242, max_spawn=1)
    assert [r[0] for r in res.spawned] == [ready]  # first tick, not "within 2"


def test_review_reservation_falls_back_to_ready_when_review_defers_late(
        kanban_home, all_assignees_spawnable, pre_claim, monkeypatch):
    """Even if the reservation saw the review row as spawnable, a refusal afterwards frees the slot."""
    install, _ = pre_claim
    monkeypatch.setattr(kbd, "_any_spawnable_review", lambda *a, **k: True)
    with kbc.connect() as conn:
        review = kb.create_task(conn, title="capped review", assignee="alice")
        ready = kb.create_task(conn, title="eligible ready", assignee="bob")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='review' WHERE id=?", (review,))
        install(lambda **kw: {"action": "defer", "reason": "cap"} if kw["task_id"] == review else None)
        res = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 4242, max_spawn=1)
    assert [r[0] for r in res.spawned] == [ready]


def test_describe_suppression_counts_claim_deferred_sources():
    """Pre-claim deferrals must appear in dispatcher-stuck telemetry so zero-spawn ticks
    name the holding subsystem instead of logging a bare 'stuck' warning."""
    res = kbd.DispatchResult(
        claim_deferred=[
            ("t_1", "placement: Studio Data free is at or below 3% / 15 GiB"),
            ("t_2", "Placement: Studio disk reserve is low"),
            ("t_3", "kanban-spend-guard: quota-first hold for 'director'"),
            ("t_4", "spend-guard: budget cap"),
            ("t_5", "stop-the-line: source_update active"),
            ("t_6", "skill dream-loop disabled on poteto"),
            ("t_7", "arbitrary-prefix: secret-detail"),
            ("t_8", ""),
            ("t_9", None),
            ("t_10", 12345),
        ],
    )
    summary = kbd.describe_suppression([res])
    assert summary == (
        "claim_deferred/kanban-spend-guard=1, "
        "claim_deferred/placement=2, "
        "claim_deferred/plugin=5, "
        "claim_deferred/spend-guard=1, "
        "claim_deferred/stop-the-line=1"
    )
    assert "secret-detail" not in summary
    assert "arbitrary-prefix" not in summary


def test_describe_suppression_combines_claim_deferred_with_other_holds():
    res = kbd.DispatchResult(
        respawn_guarded=[("t_1", "active_pr")],
        claim_deferred=[("t_2", "placement: boat")],
        memory_pressure="elevated",
    )
    assert kbd.describe_suppression([res]) == (
        "active_pr=1, claim_deferred/placement=1, memory_pressure=elevated"
    )


def test_describe_suppression_empty_result_stays_empty():
    """Negative control: an empty DispatchResult produces an empty suppression string."""
    assert kbd.describe_suppression([]) == ""
    assert kbd.describe_suppression([None, kbd.DispatchResult()]) == ""


def test_describe_suppression_end_to_end_from_pre_claim_deferral(
        kanban_home, all_assignees_spawnable, pre_claim):
    """End-to-end: a forced placement deferral populates res.claim_deferred, creates no
    worker, and describe_suppression names claim_deferred/placement=1."""
    install, _ = pre_claim
    install(lambda **kw: {"action": "defer", "reason": "placement: Studio Data free is at or below 3% / 15 GiB"})
    spawned = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="blocked by disk floor", assignee="alice")
        res = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: spawned.append(a) or 4242)
    assert spawned == []
    assert res.spawned == []
    assert res.claim_deferred == [(tid, "placement: Studio Data free is at or below 3% / 15 GiB")]
    assert kbd.describe_suppression([res]) == "claim_deferred/placement=1"
