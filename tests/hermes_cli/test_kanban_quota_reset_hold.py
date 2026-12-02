"""An exit-75 card waits for the provider's reset on its own route, then retries boundedly.

Driven through the real seams: a managed run's ``worker_result`` receipt, the dead-worker
sweep (``detect_crashed_workers``), ``check_respawn_guard`` and ``dispatch_once``.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd

HOUR = 3600
CODEX_WEEKLY_REMAINING = 136 * HOUR  # what t_7e81cccf's Codex 429 advertised


@pytest.fixture
def conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, all_assignees_spawnable):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kbd._recent_worker_exits.clear()
    kb.init_db()
    with kbc.connect() as c:
        yield c


@pytest.fixture
def clock(monkeypatch):
    """Wall clock the dispatcher reads; tests move it explicitly."""
    state = {"now": float(int(time.time()))}
    monkeypatch.setattr(time, "time", lambda: state["now"])
    return state


def _dead_pid() -> int:
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


def _quota_wall(conn, tid, *, resets_at=None, include_hint=True, review=False, pin_skipped_lane=None):
    """One managed attempt that the provider refused: claim, receipt, sweep. Returns the run id.
    ``pin_skipped_lane``: what the worker's receipt says about its admitted route (None: omit)."""
    host = kb._claimer_id().split(":", 1)[0]
    task = (kb.claim_review_task if review else kb.claim_task)(conn, tid, claimer=f"{host}:owner")
    assert task is not None
    interpreter = _dead_pid()
    kbd._set_worker_pid(conn, tid, _dead_pid())
    receipt = {"pid": interpreter, "claim_lock": task.claim_lock,
               "exit_code": kb.KANBAN_RATE_LIMIT_EXIT_CODE, "last_output": ""}
    if include_hint:
        receipt["resets_at"] = resets_at
    if pin_skipped_lane is not None:
        receipt["pin_skipped_lane"] = pin_skipped_lane
    with kb.write_txn(conn):
        kb._append_event(conn, tid, "worker_bound", {"pid": interpreter, "claim_lock": task.claim_lock,
                                                     "started_at": "x"}, run_id=task.current_run_id)
        kb._append_event(conn, tid, "worker_result", receipt, run_id=task.current_run_id)
    kbd.detect_crashed_workers(conn)
    assert tid in kbd.detect_crashed_workers._last_rate_limited
    return task.current_run_id


def _spawned(conn, **kw):
    spawns: list[str] = []

    def fake_spawn(task, workspace, board=None):
        spawns.append(task.id)
        return 42

    res = kbd.dispatch_once(conn, spawn_fn=fake_spawn, **kw)
    return spawns, res


def test_provider_reset_holds_the_card_until_it_passes(conn, clock):
    tid = kb.create_task(conn, title="codex weekly wall", assignee="w")
    start = clock["now"]
    _quota_wall(conn, tid, resets_at=start + CODEX_WEEKLY_REMAINING)

    task = kb.get_task(conn, tid)
    assert (task.status, task.consecutive_failures) == ("ready", 0)  # exit 75 is not a failure

    # The old loop: a claim every ~365 s. Now nothing is claimed anywhere before the reset.
    for elapsed in (301, 365, 2 * HOUR, 135 * HOUR, CODEX_WEEKLY_REMAINING + 30):
        clock["now"] = start + elapsed
        spawns, res = _spawned(conn)
        assert spawns == [], elapsed
        assert (tid, "quota_reset_hold") in res.respawn_guarded, elapsed

    clock["now"] = start + CODEX_WEEKLY_REMAINING + 61
    spawns, _ = _spawned(conn)
    assert spawns == [tid]


def test_unaffected_card_on_the_same_profile_still_runs(conn, clock):
    held = kb.create_task(conn, title="held", assignee="w")
    _quota_wall(conn, held, resets_at=clock["now"] + CODEX_WEEKLY_REMAINING)
    other = kb.create_task(conn, title="fresh", assignee="w")

    clock["now"] += 10
    spawns, _ = _spawned(conn)
    assert spawns == [other]


@pytest.mark.parametrize("hint", [
    pytest.param(None, id="no-hint"),
    pytest.param("in a while", id="malformed-text"),
    pytest.param(True, id="malformed-bool"),
    pytest.param(-5, id="malformed-negative"),
    pytest.param("STALE", id="stale"),
    pytest.param("MILLISECONDS", id="malformed-ms-epoch"),
])
def test_unusable_hint_keeps_the_short_first_cooldown(conn, clock, hint):
    tid = kb.create_task(conn, title="no usable hint", assignee="w")
    start = clock["now"]
    if hint == "STALE":
        hint = start - 10
    elif hint == "MILLISECONDS":
        hint = (start + HOUR) * 1000
    _quota_wall(conn, tid, resets_at=hint, include_hint=hint is not None)

    clock["now"] = start + 299
    assert kbd.check_respawn_guard(conn, tid) == "rate_limit_cooldown"
    clock["now"] = start + 301
    assert kbd.check_respawn_guard(conn, tid) is None


def test_repeated_refusals_back_off_exponentially_and_stay_bounded(conn, clock):
    tid = kb.create_task(conn, title="keeps refusing", assignee="w")
    waits = []
    for _ in range(12):
        ended = clock["now"]
        _quota_wall(conn, tid, include_hint=False)
        expected = min(300 * 2 ** len(waits), 6 * HOUR)
        clock["now"] = ended + expected - 1
        assert kbd.check_respawn_guard(conn, tid) == "rate_limit_cooldown"
        clock["now"] = ended + expected + 1
        assert kbd.check_respawn_guard(conn, tid) is None
        waits.append(expected)
    assert waits[:5] == [300, 600, 1200, 2400, 4800]
    assert max(waits) == 6 * HOUR  # never longer than the ceiling between probes
    assert kb.get_task(conn, tid).consecutive_failures == 0


def test_refusal_after_the_reset_falls_back_to_bounded_backoff(conn, clock):
    tid = kb.create_task(conn, title="reset lied", assignee="w")
    start = clock["now"]
    reset = start + 2 * HOUR
    _quota_wall(conn, tid, resets_at=reset)

    clock["now"] = reset + 61
    assert kbd.check_respawn_guard(conn, tid) is None
    _quota_wall(conn, tid, resets_at=reset)  # same, now-stale hint
    after = clock["now"]

    clock["now"] = after + 599
    assert kbd.check_respawn_guard(conn, tid) == "rate_limit_cooldown"
    clock["now"] = after + 601
    assert kbd.check_respawn_guard(conn, tid) is None


def test_post_reset_refusal_with_a_fresh_hint_holds_again(conn, clock):
    tid = kb.create_task(conn, title="new window", assignee="w")
    reset = clock["now"] + HOUR
    _quota_wall(conn, tid, resets_at=reset)
    clock["now"] = reset + 61
    _quota_wall(conn, tid, resets_at=clock["now"] + 5 * HOUR)

    clock["now"] += 4 * HOUR
    assert kbd.check_respawn_guard(conn, tid) == "quota_reset_hold"


def test_card_route_change_does_not_inherit_the_hold(conn, clock):
    tid = kb.create_task(conn, title="moved to another provider", assignee="w")
    _quota_wall(conn, tid, resets_at=clock["now"] + CODEX_WEEKLY_REMAINING)
    clock["now"] += 30
    assert kbd.check_respawn_guard(conn, tid) == "quota_reset_hold"

    conn.execute("UPDATE tasks SET model_override='claude-opus', provider_override='anthropic' WHERE id=?", (tid,))
    conn.commit()
    assert kbd.check_respawn_guard(conn, tid) is None


def test_profile_route_change_does_not_inherit_the_hold(conn, clock):
    home = Path(os.environ["HERMES_HOME"])
    (home / "config.yaml").write_text("kanban:\n  worker_model: gpt-sol\n  worker_provider: openai-codex\n")
    tid = kb.create_task(conn, title="profile route", assignee="default")
    _quota_wall(conn, tid, resets_at=clock["now"] + CODEX_WEEKLY_REMAINING)
    clock["now"] += 30
    assert kbd.check_respawn_guard(conn, tid) == "quota_reset_hold"

    (home / "config.yaml").write_text("kanban:\n  worker_model: claude-opus\n  worker_provider: anthropic\n")
    assert kbd.check_respawn_guard(conn, tid) is None


def _codex_pinned_profile(tmp_path_home: Path) -> None:
    (tmp_path_home / "config.yaml").write_text(
        "model: claude-opus\nkanban:\n  worker_model: gpt-sol\n  worker_provider: openai-codex\n")


def _codex_live_cap(cap: int) -> None:
    # Path.home() is tmp_path in the ``conn`` fixture; build_kanban_policy reads the same file.
    state = Path.home() / ".local" / "state" / "routing"
    state.mkdir(parents=True, exist_ok=True)
    (state / "live.json").write_text(json.dumps({"lanes": {"codex": {"max_workflow_agents": cap}}}))


def test_codex_cap_zero_releases_a_codex_hold_onto_the_profile_default(conn, clock):
    """At cap 0 build_kanban_policy skips the Codex pin (t_5f41a425), so the next worker runs on
    the profile default: a Codex hold must not keep the card off that other route."""
    _codex_pinned_profile(Path(os.environ["HERMES_HOME"]))
    _codex_live_cap(12)
    tid = kb.create_task(conn, title="codex wall, then band zeroes codex", assignee="default")
    _quota_wall(conn, tid, resets_at=clock["now"] + CODEX_WEEKLY_REMAINING)
    clock["now"] += 30
    assert kbd.check_respawn_guard(conn, tid) == "quota_reset_hold"

    _codex_live_cap(0)
    assert kbd.check_respawn_guard(conn, tid) is None

    _codex_live_cap(12)  # pin restored: back on the walled Codex route
    assert kbd.check_respawn_guard(conn, tid) == "quota_reset_hold"


def test_hold_is_keyed_to_the_route_the_worker_actually_ran(conn, clock):
    """Admitted at cap 0 (pin skipped, profile default refused), reclaimed after Codex reopened:
    the hold belongs to the profile-default route, not the Codex pin the live file now selects."""
    _codex_pinned_profile(Path(os.environ["HERMES_HOME"]))
    _codex_live_cap(12)
    tid = kb.create_task(conn, title="default route wall", assignee="default")
    _quota_wall(conn, tid, resets_at=clock["now"] + 5 * HOUR, pin_skipped_lane="codex")
    clock["now"] += 30
    assert kbd.check_respawn_guard(conn, tid) is None  # next worker runs on Codex, not the walled default

    _codex_live_cap(0)  # back to the walled default route
    assert kbd.check_respawn_guard(conn, tid) == "quota_reset_hold"


def test_reassignment_releases_the_hold(conn, clock):
    tid = kb.create_task(conn, title="handed over", assignee="w")
    _quota_wall(conn, tid, resets_at=clock["now"] + CODEX_WEEKLY_REMAINING)
    clock["now"] += 30
    assert kb.assign_task(conn, tid, "x")
    assert kbd.check_respawn_guard(conn, tid) is None


def test_review_lane_card_is_held_in_review(conn, clock):
    tid = kb.create_task(conn, title="review wall", assignee="w")
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='review' WHERE id=?", (tid,))
    _quota_wall(conn, tid, resets_at=clock["now"] + HOUR, review=True)

    task = kb.get_task(conn, tid)
    assert (task.status, task.consecutive_failures) == ("review", 0)  # back to its own lane
    clock["now"] += 30
    assert kbd.check_respawn_guard(conn, tid, lane="review") == "quota_reset_hold"
    clock["now"] += HOUR + 61
    assert kbd.check_respawn_guard(conn, tid, lane="review") is None


def test_legacy_rate_limited_run_without_metadata_keeps_the_cooldown(conn, clock):
    """Runs booked before this change (no ``quota_hold``) keep the plain cooldown spacing."""
    tid = kb.create_task(conn, title="legacy", assignee="w")
    kb.claim_task(conn, tid)
    run_id = kb.get_task(conn, tid).current_run_id
    now = int(clock["now"])
    conn.execute("UPDATE task_runs SET outcome='rate_limited', status='rate_limited', ended_at=? WHERE id=?",
                 (now, run_id))
    conn.execute("UPDATE tasks SET status='ready', current_run_id=NULL, claim_lock=NULL, claim_expires=NULL, "
                 "worker_pid=NULL, last_failure_error='pid 1 exited rate-limited (quota wall)' WHERE id=?", (tid,))
    conn.commit()
    clock["now"] = now + 100
    assert kbd.check_respawn_guard(conn, tid) == "rate_limit_cooldown"
    clock["now"] = now + 400
    assert kbd.check_respawn_guard(conn, tid) is None
