"""R7 per-seat circuit breaker: one quota wall stops admission to that seat until its reset."""
from __future__ import annotations

import json
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_seat_breaker as sb

POLICY = {
    "claude_seats": {
        "dirs": {"claude": "~/.claude-sub2", "claude3": "~/.claude", "claude4": "~/.claude-sub3"},
        "fable": "claude",
        "workers": {"never": ["claude"], "schedule": [{"lanes": ["claude4", "claude3"]}]},
        "profiles": {"*": [{"lane": "claude4"}]},
    }
}


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_SEAT_BREAKER_FILE", str(tmp_path / "seat_breaker.json"))
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "0")
    monkeypatch.delenv("HERMES_KANBAN_SEAT_REROUTE", raising=False)
    (tmp_path / "routing.json").write_text(json.dumps(POLICY))
    monkeypatch.setenv("HERMES_ROUTING_POLICY", str(tmp_path / "routing.json"))
    monkeypatch.setenv("HERMES_SEAT_HEALTH_FILE", str(tmp_path / "health.json"))
    monkeypatch.setattr(kb, "_pid_alive", lambda _pid: False)
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: None)
    kb.init_db()
    return tmp_path


def _wall(conn, tid, pid):
    """Claim ``tid``, then let its worker die with the quota-wall exit code and reap it."""
    host = kb._claimer_id().split(":", 1)[0]
    kb.claim_task(conn, tid, claimer=f"{host}:w{pid}")
    conn.execute("UPDATE tasks SET worker_pid=? WHERE id=?", (pid, tid))
    conn.commit()
    kbd._record_worker_exit(pid, kb.KANBAN_RATE_LIMIT_EXIT_CODE << 8)
    kbd.detect_crashed_workers(conn)


_PID = [90000]


def _run(conn, spawned):
    pid = _PID

    def spawn(task, workspace, board=None):
        pid[0] += 1
        spawned.append(task.id)
        return pid[0]
    return kbd.dispatch_once(conn, spawn_fn=spawn, max_spawn=200, max_in_progress=500, failure_limit=3)


def test_lane_follows_routing_json(env):
    assert sb.lane_for("anyone", time.time()) == "claude4"
    assert sb.alternates("claude4", time.time()) == ["claude3"]  # never Fable's lane, never the tripped one


def test_88_cards_admit_at_most_one_run_to_tripped_seat(env):
    with kbc.connect() as conn:
        tids = [kb.create_task(conn, title=f"c{i}", assignee="tek") for i in range(88)]
        _wall(conn, tids[0], 70001)  # first quota wall trips claude4
        st = sb.snapshot()["lanes"]["claude4"]
        assert st["state"] == "open" and st["until"] > time.time() + 800
        spawned: list[str] = []
        for _ in range(5):  # five ticks of 87 ready cards
            res = _run(conn, spawned)
        assert spawned == []                      # nothing admitted while open
        assert len(res.seat_held) >= 80
        assert kb.get_task(conn, tids[1]).status == "ready"      # held, not failed/requeued
        assert kb.get_task(conn, tids[1]).consecutive_failures == 0
        runs = conn.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0]
        assert runs == 1                          # no run rows for held cards


def test_half_open_admits_one_probe_then_closes_or_retrips(env):
    with kbc.connect() as conn:
        tids = [kb.create_task(conn, title=f"c{i}", assignee="tek") for i in range(10)]
        _wall(conn, tids[0], 70001)
        first_until = sb.snapshot()["lanes"]["claude4"]["until"]
        later = first_until + 1
        d1 = sb.check("tek", "p1", now=later)
        d2 = sb.check("tek", "p2", now=later)
        assert (d1.action, d1.probe) == ("allow", True) and d2.action == "hold"
        # probe hits the wall again: re-trip with a longer backoff
        sb.on_rate_limited("p1", "tek", now=later)
        row = sb.snapshot()["lanes"]["claude4"]
        assert row["state"] == "open" and row["trips"] == 2
        assert row["until"] - later == pytest.approx(2 * sb.BASE_BACKOFF_SECONDS, abs=1)
        # next reset: probe succeeds (still running after the confirm window) -> closed
        later2 = row["until"] + 1
        assert sb.check("tek", tids[1], now=later2).probe
        kb.claim_task(conn, tids[1], claimer="h:w")
        conn.execute("UPDATE task_runs SET started_at=? WHERE task_id=?", (int(later2) + 1, tids[1]))
        sb.reconcile(conn, now=later2 + sb.PROBE_CONFIRM_SECONDS + 5)
        assert "claude4" not in sb.snapshot()["lanes"]
        assert sb.check("tek", "z", now=later2).action == "allow"


def test_backoff_doubles_and_caps(env):
    assert [sb._backoff(n) for n in (1, 2, 3, 4, 5, 6, 7)] == [900, 1800, 3600, 7200, 14400, 18000, 18000]


def test_reported_reset_time_wins_over_backoff(env):
    reset = time.time() + 3 * 3600
    (env / "health.json").write_text(json.dumps({"seats": {str(__import__("os").path.expanduser("~/.claude-sub3")): {"state": "capped", "until": reset}}}))
    sb.on_rate_limited("t1", "tek")
    row = sb.snapshot()["lanes"]["claude4"]
    assert row["until"] == reset and row["source"] == "reported"


def test_reopens_after_reset_and_survives_restart(env):
    sb.on_rate_limited("t1", "tek")
    until = sb.snapshot()["lanes"]["claude4"]["until"]
    # a "restart" is a fresh process reading the same file: no in-memory state is involved
    import importlib
    importlib.reload(sb)
    assert sb.check("tek", "a", now=time.time()).action == "hold"
    assert sb.check("tek", "b", now=until + 1).probe


def test_reroutes_to_healthy_seat_only_when_enabled(env, monkeypatch):
    sb.on_rate_limited("t1", "tek")
    assert sb.check("tek", "a").action == "hold"
    monkeypatch.setenv("HERMES_KANBAN_SEAT_REROUTE", "1")
    d = sb.check("tek", "b")
    assert d.action == "allow" and d.lane == "claude3" and d.seat_dir.endswith(".claude")
    assert sb.spawn_env("b") == {"HERMES_KANBAN_SEAT_DIR": d.seat_dir}
    sb.on_rate_limited("c", "tek")  # in-flight claude4 worker finishing later does not escalate
    assert sb.snapshot()["lanes"]["claude4"]["trips"] == 1


def test_hold_logs_once_per_state_change(env, caplog):
    sb.on_rate_limited("t1", "tek")
    with caplog.at_level("INFO", logger="hermes_cli.kanban_seat_breaker"):
        for i in range(50):
            sb.check("tek", f"x{i}")
    assert len([r for r in caplog.records if "holding admission" in r.message]) == 1


def test_disabled_and_no_policy_fail_open(env, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_SEAT_BREAKER", "0")
    sb.on_rate_limited("t1", "tek")
    assert sb.check("tek", "a").action == "allow"
    monkeypatch.setenv("HERMES_KANBAN_SEAT_BREAKER", "1")
    monkeypatch.setenv("HERMES_ROUTING_POLICY", str(env / "missing.json"))
    assert sb.check("tek", "a").action == "allow"


def test_after_reset_dispatch_admits_exactly_one_probe(env):
    with kbc.connect() as conn:
        tids = [kb.create_task(conn, title=f"c{i}", assignee="tek") for i in range(88)]
        _wall(conn, tids[0], 70001)
        path = sb.state_path()
        data = json.loads(path.read_text())
        data["lanes"]["claude4"]["until"] = time.time() - 1  # the reset time has passed
        path.write_text(json.dumps(data))
        spawned: list[str] = []
        _run(conn, spawned)
        assert len(spawned) == 1                  # one probe, 86 others held
        assert _run(conn, spawned).seat_held and len(spawned) == 1


CODEX = {"model_override": "gpt-x", "provider_override": "openai-codex"}


def test_codex_card_neither_trips_nor_waits_on_a_claude_lane(env):
    with kbc.connect() as conn:
        codex = kb.create_task(conn, title="codex", assignee="tek", **CODEX)
        spawned: list[str] = []
        _run(conn, spawned)
        assert spawned == [codex]
        kbd._record_worker_exit(_PID[0], kb.KANBAN_RATE_LIMIT_EXIT_CODE << 8)
        conn.execute("UPDATE tasks SET worker_pid=? WHERE id=?", (_PID[0], codex))
        conn.commit()
        kbd.detect_crashed_workers(conn)
        assert kb.get_task(conn, codex).status == "ready"
        assert sb.snapshot()["lanes"] == {}
        # a real Claude wall still trips, and the held lane does not hold the codex card
        claude = kb.create_task(conn, title="claude", assignee="tek")
        _wall(conn, claude, 70002)
        assert sb.snapshot()["lanes"]["claude4"]["state"] == "open"
        spawned.clear()
        res = _run(conn, spawned)
        assert spawned == [codex]
        assert [t for t, _ in res.seat_held] == [claude]


def test_exit_is_charged_to_the_provider_the_run_was_admitted_on(env):
    with kbc.connect() as conn:  # the card was re-pinned while its run was live
        tid = kb.create_task(conn, title="repinned", assignee="tek", **CODEX)
        sb.check("tek", "a")  # admitted on the Claude seat
        sb.on_rate_limited("a", "tek", task=kb.get_task(conn, tid))
    assert "claude4" in sb.snapshot()["lanes"]


def test_profile_provider_counts_when_the_card_names_none(env):
    profile = env / ".hermes" / "profiles" / "judge"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text("model:\n  provider: openai-codex\n  default: gpt-x\n")
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="j", assignee="judge")
        assert sb.run_provider(kb.get_task(conn, tid)) == "openai-codex"
        _wall(conn, tid, 70003)
        assert sb.snapshot()["lanes"] == {}
