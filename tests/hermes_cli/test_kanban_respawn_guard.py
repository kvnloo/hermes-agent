"""The respawn guard's ``blocker_auth`` evidence (``hermes_cli.kanban_db_respawn_guard``).

A quota/auth ``tasks.last_failure_error`` stamp left by an older run must not park a card a newer
run superseded (#119070; live write-up shimpeiws/hermes-setup#545), and clearing the stamp stays
the operator's retry. Cooldown order, the ``crashed`` exclusion and the curated pattern live in
``test_kanban_db.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _seed_ended_run(conn, tid, *, outcome, error=None, ended_at=5_000_000):
    """Claim ``tid`` and close its run with ``outcome``/``error``; the caller
    then resets the task row."""
    kb.claim_task(conn, tid)
    run_id = kb.get_task(conn, tid).current_run_id
    conn.execute(
        "UPDATE task_runs SET outcome=?, status='failed', ended_at=?, error=? WHERE id=?",
        (outcome, ended_at, error, run_id),
    )


def test_respawn_guard_ignores_stale_stamp_after_later_run(kanban_home):
    """A quota/auth ``last_failure_error`` left by an OLDER failure must not
    park the card once a later run ended without that diagnosis.

    The stamp is written only on failures and cleared only on success, an
    unblock, a manual reclaim, ``assign_task`` to another profile or a board transfer, so a run that ends
    ``blocked`` (observation timeout) or ``review_requested`` leaves the stale
    quota string behind.
    Judging the stamp instead of the latest run's own ``error`` parked ready
    cards forever — observed live in shimpeiws/hermes-setup#545 and the same
    wedge as upstream #119070 in the review lane.
    """
    with kbc.connect() as conn:
        stale_stamp = "pid 1 exited rate-limited (quota wall) — requeued"

        # Latest run ended ``blocked`` with no error text: the quota stamp is
        # stale and the card must be allowed to respawn.
        timed_out = kb.create_task(conn, title="timed out", assignee="a")
        _seed_ended_run(conn, timed_out, outcome="blocked")
        conn.execute(
            "UPDATE tasks SET status='ready', current_run_id=NULL, "
            "claim_lock=NULL, claim_expires=NULL, worker_pid=NULL, "
            "last_failure_error=? WHERE id=?",
            (stale_stamp, timed_out),
        )

        # Same stale stamp on the review lane after a ``review_requested``
        # run — the #119070 wedge.
        handed_off = kb.create_task(conn, title="handed off", assignee="a")
        _seed_ended_run(conn, handed_off, outcome="review_requested")
        conn.execute(
            "UPDATE tasks SET status='review', current_run_id=NULL, "
            "claim_lock=NULL, claim_expires=NULL, worker_pid=NULL, "
            "last_failure_error=? WHERE id=?",
            (stale_stamp, handed_off),
        )

        conn.commit()

        assert kbd.check_respawn_guard(conn, timed_out) is None
        assert kbd.check_respawn_guard(conn, handed_off, lane="review") is None


def test_respawn_guard_cleared_stamp_lets_operator_retry(kanban_home):
    """``unblock_task`` NULLs ``last_failure_error`` — the operator's "retry".

    A card blocked by a quota/auth ``gave_up`` run must respawn after a real
    unblock even though the run's recorded ``error`` still matches the blocker
    pattern: otherwise the cleared stamp buys nothing and the card re-parks on
    the next tick with no CLI escape left.
    """
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="auth gave up", assignee="a")
        _seed_ended_run(
            conn, tid, outcome="gave_up", error="provider authentication failed",
        )
        conn.execute(
            "UPDATE tasks SET status='blocked', current_run_id=NULL, "
            "claim_lock=NULL, claim_expires=NULL, worker_pid=NULL, "
            "consecutive_failures=2, last_failure_error=? WHERE id=?",
            ("provider authentication failed", tid),
        )
        conn.commit()

        # Guarded while still blocked-fresh: fresh auth evidence, stamp set.
        assert kbd.check_respawn_guard(conn, tid) == "blocker_auth"

        assert kb.unblock_task(conn, tid)
        assert kb.get_task(conn, tid).status == "ready"
        assert kbd.check_respawn_guard(conn, tid) is None


_PR = "see https://github.com/example/repo/pull/{n}"


def test_active_pr_ignores_pr_url_from_another_author(kanban_home):
    """A PR URL pasted by an unrelated bot must not hold the card forever."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="poteto")
        kb.add_comment(conn, tid, author="NEON", body=_PR.format(n=636))
        assert kbd.check_respawn_guard(conn, tid) is None


def test_active_pr_still_holds_for_cards_own_pr(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="poteto")
        kb.add_comment(conn, tid, author="poteto", body=_PR.format(n=1))
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"


def test_active_pr_counts_a_profile_that_ran_the_card(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="a")
        _seed_ended_run(conn, tid, outcome="crashed")
        with kb.write_txn(conn):
            conn.execute("UPDATE task_runs SET profile='ranner' WHERE task_id=?", (tid,))
            conn.execute("UPDATE tasks SET status='ready', current_run_id=NULL, claim_lock=NULL WHERE id=?", (tid,))
        kb.add_comment(conn, tid, author="ranner", body=_PR.format(n=2))
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"


def test_long_guard_hold_warns_naming_the_card(kanban_home, caplog, monkeypatch):
    import logging
    import hermes_cli.profiles as profmod
    monkeypatch.setattr(profmod, "profile_exists", lambda name: True)
    kbd._guard_hold_warned.clear()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="poteto")
        kb.add_comment(conn, tid, author="poteto", body=_PR.format(n=3))
        old = int(__import__("time").time()) - 3 * 3600
        with kb.write_txn(conn):
            conn.execute("UPDATE task_events SET created_at=? WHERE task_id=?", (old - 10, tid))
        kb._append_event(conn, tid, "respawn_guarded", {"reason": "active_pr"})
        with kb.write_txn(conn):
            conn.execute("UPDATE task_events SET created_at=? WHERE task_id=? AND kind='respawn_guarded'", (old, tid))
        with caplog.at_level(logging.WARNING):
            kbd.dispatch_once(conn, dry_run=True)
    assert any(tid in r.getMessage() and "held by respawn guard" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("with_reviewer", [True, False])
def test_timeout_with_own_partial_pr_cannot_spin_or_duplicate(kanban_home, monkeypatch, with_reviewer):
    from types import SimpleNamespace

    from hermes_cli import profiles

    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: lambda name: name in {"dev", "reviewer"})
    names = ["dev", "foreign"] + (["reviewer"] if with_reviewer else [])
    monkeypatch.setattr(profiles, "list_profiles", lambda **kw: [SimpleNamespace(name=n) for n in names])
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="two deliverables", assignee="dev")
        kb.add_comment(conn, tid, author="dev", body=f"First: {_PR.format(n=2)}. Second waiting for capacity.")
        with kb.write_txn(conn):
            kb._synthesize_ended_run(conn, tid, outcome="timed_out", error="Iteration budget exhausted (150/150)")
        kbd.dispatch_once(conn, dry_run=True)
        pending = kb.get_task(conn, tid)
        assert pending is not None and pending.status == "ready"
        kbd.dispatch_once(conn, spawn_fn=lambda *_: pytest.fail("duplicate implementation"))
        task = kb.get_task(conn, tid)
        assert task is not None
        if with_reviewer:
            assert (task.status, task.assignee) == ("review", "reviewer")
        else:
            assert (task.status, task.block_kind) == ("blocked", "needs_input")
        payload = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind IN "
                               "('review_requested','blocked')", (tid,)).fetchone()[0]
        assert "timed out" in payload and "deliverables" in payload


def test_active_pr_repeats_only_after_new_event(kanban_home, monkeypatch):
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: lambda name: True)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="one deliverable", assignee="dev")
        for count in (1, 2):
            kb.add_comment(conn, tid, author="dev", body=_PR.format(n=count))
            for _ in range(3):
                res = kbd.dispatch_once(conn, spawn_fn=lambda *_: pytest.fail("duplicate implementation"))
                assert dict(res.respawn_guarded)[tid] == "active_pr"
            assert conn.execute("SELECT COUNT(*) FROM task_events WHERE task_id=? AND kind='respawn_guarded'",
                                (tid,)).fetchone()[0] == count
