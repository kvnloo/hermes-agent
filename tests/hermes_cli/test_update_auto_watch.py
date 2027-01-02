"""Continuous ETag-conditional watch mode, coalescing, circuit breaker, and trigger event hook."""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import plistlib
import subprocess
import threading
from types import SimpleNamespace

import pytest

from hermes_cli import update_auto as auto
from hermes_cli import update_auto_idle as idle
from hermes_cli import update_auto_precheck as precheck
from hermes_cli import update_auto_schedule as scheduler
from hermes_cli import update_auto_schedule_common as common
from hermes_cli import update_auto_schedule_launchd as launchd
from hermes_cli import update_auto_schedule_systemd as systemd
from hermes_cli import update_auto_state as state
from hermes_cli import update_auto_watch as watch
from hermes_cli.subcommands.update import build_update_parser

SHA_1 = "1" * 40
SHA_2 = "2" * 40
SHA_3 = "3" * 40
SHA_OLD = "0" * 40


def _args(*parts: str):
    parser = argparse.ArgumentParser()
    build_update_parser(parser.add_subparsers(), cmd_update=lambda args: pytest.fail("manual updater ran"))
    return parser.parse_args(["update", "auto", *parts])


@pytest.fixture
def watch_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("updates:\n  auto:\n    idle_wait_minutes: 0\n", encoding="utf-8")
    root = tmp_path / "checkout"
    (root / ".git").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    context = state.AutoUpdateContext(root, home, home / "logs" / "update_receipts")
    monkeypatch.setattr(state.AutoUpdateContext, "current", classmethod(lambda cls: context))
    monkeypatch.setattr(auto, "require_source_install", lambda c: None)
    monkeypatch.setattr(auto, "recovery_owed", lambda c: False)
    monkeypatch.setattr(auto, "recovery_needed", lambda c, sha: False)
    monkeypatch.setattr(idle, "live_work", lambda p: None)
    return context


# ---- Interval parsing & scheduler rendering ----


@pytest.mark.parametrize("raw,expected", [
    ("60s", (60, "1m")),
    ("90s", (90, "90s")),
    ("5m", (300, "5m")),
    ("60m", (3600, "1h")),
    ("1h", (3600, "1h")),
    ("24h", (86400, "24h")),
])
def test_interval_parsing_and_canonical_formatting(raw, expected):
    assert scheduler.validate_interval(raw) == expected


@pytest.mark.parametrize("bad", ["", "0m", "59s", "25h", "-5m", "5.5m", "1d", "5m\n", "abc", 300])
def test_invalid_intervals_are_rejected(bad):
    with pytest.raises(ValueError):
        scheduler.validate_interval(bad)


def test_scheduler_spec_requires_exactly_one_cadence_and_forbids_plan_times_with_interval(tmp_path):
    identity = "v2-" + "a" * 24
    cmd = ["/opt/hermes", "update", "auto", "run-scheduled"]
    with pytest.raises(ValueError):
        scheduler.SchedulerSpec(identity, cmd, tmp_path)
    with pytest.raises(ValueError):
        scheduler.SchedulerSpec(identity, cmd, tmp_path, "04:00", interval_seconds=300)
    with pytest.raises(ValueError):
        scheduler.SchedulerSpec(identity, cmd, tmp_path, None, ("21:00",), interval_seconds=300)
    spec = scheduler.SchedulerSpec(identity, cmd, tmp_path, interval_seconds=300)
    assert spec.schedule is None and spec.interval_seconds == 300 and spec.plan_times == ()


def test_launchd_and_systemd_render_interval_cadence(tmp_path):
    spec = scheduler.SchedulerSpec(
        "v2-" + "b" * 24,
        ["/opt/hermes", "update", "auto", "run-scheduled", "--scheduler-identity", "v2-" + "b" * 24],
        tmp_path / "home",
        interval_seconds=300,
    )
    plist = plistlib.loads(launchd.render(spec))
    assert plist["StartInterval"] == 300
    assert "StartCalendarInterval" not in plist
    assert plist["RunAtLoad"] is False

    _service, timer_bytes = systemd.render(spec)
    timer_text = timer_bytes.decode("utf-8")
    assert "OnActiveSec=300s" in timer_text
    assert "OnUnitInactiveSec=300s" in timer_text
    assert "OnBootSec=" not in timer_text
    assert "OnUnitActiveSec=" not in timer_text
    assert "OnCalendar=" not in timer_text
    assert "Persistent=true" not in timer_text


def test_parser_enforces_time_or_every_and_accepts_trigger():
    every_args = _args("enable", "--every", "5m")
    assert every_args.every == "5m" and every_args.time is None
    trigger_args = _args("trigger")
    assert trigger_args.auto_subcommand == "trigger"
    with pytest.raises(SystemExit):
        _args("enable")
    with pytest.raises(SystemExit):
        _args("enable", "--time", "04:00", "--every", "5m")


# ---- Policy validation ----


@pytest.mark.parametrize("field,bad", [
    ("settle_minutes", -1),
    ("settle_minutes", ".inf"),
    ("settle_minutes", ".nan"),
    ("settle_minutes", "true"),
    ("cooldown_minutes", -5),
    ("max_defer_minutes", ".inf"),
    ("max_consecutive_failures", -1),
    ("max_consecutive_failures", 1.5),
    ("max_consecutive_failures", "false"),
])
def test_watch_policy_rejects_invalid_values(tmp_path, field, bad):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(f"updates:\n  auto:\n    {field}: {bad}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=field):
        watch.read_watch_policy(home)


# ---- Pure gate logic: coalescing, cap, cooldown, failed-SHA skip, circuit breaker ----


def _probe(target_sha: str | None, *, current_sha: str = SHA_OLD, available: bool = True,
           etag: str | None = '"e1"', not_modified: bool = False,
           repo: str | None = "NousResearch/hermes-agent", branch: str | None = "main") -> watch.WatchProbe:
    return watch.WatchProbe(
        supported=True, update_available=available, current_sha=current_sha,
        target_sha=target_sha, etag=etag, not_modified=not_modified,
        repository=repo, branch=branch, channel="main",
    )


def test_trailing_edge_coalescing_waits_for_burst_then_leaps_to_latest():
    policy = watch.WatchPolicy(settle_minutes=5, cooldown_minutes=30, max_defer_minutes=120, max_consecutive_failures=2)
    # t=0: first commit arrives -> coalescing
    d1 = watch.evaluate_watch_gate({}, _probe(SHA_1, etag='"e1"'), policy, now_ts=1000.0)
    assert d1.action == "coalescing"
    assert d1.watch_state["firstSeenAt"] == 1000.0 and d1.watch_state["lastChangedAt"] == 1000.0

    # t=180s: second commit arrives -> resets trailing settle clock, keeps firstSeenAt
    d2 = watch.evaluate_watch_gate(d1.watch_state, _probe(SHA_2, etag='"e2"'), policy, now_ts=1180.0)
    assert d2.action == "coalescing"
    assert d2.watch_state["firstSeenAt"] == 1000.0 and d2.watch_state["lastChangedAt"] == 1180.0

    # t=400s: 304 Not Modified on SHA_2 -> only 220s quiet (< 300s) -> still coalescing
    d3 = watch.evaluate_watch_gate(d2.watch_state, _probe(SHA_2, etag='"e2"', not_modified=True), policy, now_ts=1400.0)
    assert d3.action == "coalescing" and d3.remaining_s == pytest.approx(80.0)

    # t=480s: 304 Not Modified on SHA_2 -> 300s quiet (>= 5m) -> apply straight to SHA_2
    d4 = watch.evaluate_watch_gate(d3.watch_state, _probe(SHA_2, etag='"e2"', not_modified=True), policy, now_ts=1480.0)
    assert d4.action == "apply"
    assert d4.watch_state["targetSha"] == SHA_2


def test_starvation_cap_forces_apply_during_nonstop_merge_stream():
    policy = watch.WatchPolicy(settle_minutes=5, cooldown_minutes=0, max_defer_minutes=10, max_consecutive_failures=2)
    d1 = watch.evaluate_watch_gate({}, _probe(SHA_1), policy, now_ts=1000.0)
    assert d1.action == "coalescing"
    # Even when a brand new SHA arrives right at t=1600 (10m after firstSeenAt), max_defer_minutes allows apply.
    d2 = watch.evaluate_watch_gate(d1.watch_state, _probe(SHA_2), policy, now_ts=1600.0)
    assert d2.action == "apply"


def test_cooldown_blocks_until_elapsed_and_bypass_settle_still_respects_cooldown():
    policy = watch.WatchPolicy(settle_minutes=5, cooldown_minutes=30, max_defer_minutes=120, max_consecutive_failures=2)
    state_after_apply, tripped = watch.record_watch_outcome({}, SHA_1, "success", policy, now_ts=1000.0)
    assert not tripped and state_after_apply["lastAppliedAt"] == 1000.0

    # At t=1500 (500s < 1800s), even trigger (bypass_settle=True) waits for cooldown
    d1 = watch.evaluate_watch_gate(state_after_apply, _probe(SHA_2), policy, now_ts=1500.0, bypass_settle=True)
    assert d1.action == "cooldown" and d1.remaining_s == pytest.approx(1300.0)

    # At t=2800 (1800s >= 1800s), bypass_settle=True applies immediately
    d2 = watch.evaluate_watch_gate(d1.watch_state, _probe(SHA_2), policy, now_ts=2800.0, bypass_settle=True)
    assert d2.action == "apply"


def test_failed_sha_skipped_until_new_commit_and_two_failures_trip_circuit_breaker():
    policy = watch.WatchPolicy(settle_minutes=0, cooldown_minutes=0, max_defer_minutes=0, max_consecutive_failures=2)

    # Failure #1 on SHA_1
    s1, tripped1 = watch.record_watch_outcome({}, SHA_1, "update_failed", policy, now_ts=1000.0)
    assert not tripped1 and s1["failedSha"] == SHA_1 and s1["consecutiveFailures"] == 1

    # Same SHA_1 is skipped without re-running the updater
    d_skip = watch.evaluate_watch_gate(s1, _probe(SHA_1), policy, now_ts=1100.0)
    assert d_skip.action == "skipped_failed_sha"

    # Newer commit SHA_2 is eligible to try
    d_retry = watch.evaluate_watch_gate(d_skip.watch_state, _probe(SHA_2), policy, now_ts=1200.0)
    assert d_retry.action == "apply"

    # Failure #2 on SHA_2 trips the circuit breaker
    s2, tripped2 = watch.record_watch_outcome(d_retry.watch_state, SHA_2, "backup_failed", policy, now_ts=1250.0)
    assert tripped2 and s2["consecutiveFailures"] == 2 and s2["pausedReason"]

    # Even a third commit SHA_3 (or up-to-date) stays paused until manual recovery
    d_paused = watch.evaluate_watch_gate(s2, _probe(SHA_3), policy, now_ts=1300.0)
    assert d_paused.action == "paused_failures"
    d_paused_current = watch.evaluate_watch_gate(s2, _probe(SHA_OLD, available=False), policy, now_ts=1350.0)
    assert d_paused_current.action == "paused_failures"

    # Reset clears the breaker
    s_reset = watch.reset_watch_failures(s2)
    d_resumed = watch.evaluate_watch_gate(s_reset, _probe(SHA_3), policy, now_ts=1400.0)
    assert d_resumed.action == "apply"


# ---- Real HTTP ETag 304 + real git repo probe ----


def test_real_etag_304_probe_and_local_ahead_detection(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    repo = tmp_path / "hermes-agent"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "-c", "commit.gpgsign=false", *args],
            cwd=repo, text=True,
        ).strip()

    git("init", "-b", "main")
    git("commit", "--allow-empty", "-m", "base")
    base_sha = git("rev-parse", "HEAD")
    git("commit", "--allow-empty", "-m", "local-ahead")
    ahead_sha = git("rev-parse", "HEAD")
    git("reset", "--hard", base_sha)
    git("remote", "add", "origin", "https://github.com/NousResearch/hermes-agent.git")

    from hermes_cli.update_channel import install_id
    (home / "config.yaml").write_text(
        json.dumps({"update": {"installs": {install_id(repo): {"path": str(repo), "channel": "main"}}}}),
        encoding="utf-8",
    )

    seen_headers: list[str | None] = []
    server_state = {"etag": '"etag-v1"', "sha": SHA_2}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            inm = self.headers.get("If-None-Match")
            seen_headers.append(inm)
            if inm == server_state["etag"]:
                self.send_response(304)
                self.send_header("ETag", server_state["etag"])
                self.end_headers()
                return
            body = server_state["sha"].encode("utf-8")
            self.send_response(200)
            self.send_header("ETag", server_state["etag"])
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        real_request = watch.urllib.request.Request

        def rewrite_request(url, *args, **kwargs):
            return real_request(url.replace("https://api.github.com", base_url), *args, **kwargs)

        monkeypatch.setattr(watch.urllib.request, "Request", rewrite_request)
        monkeypatch.setattr("hermes_cli.github_api.github_token", lambda: None)
        monkeypatch.setattr("hermes_cli.update_auto_run.require_source_install", lambda c: None)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setattr(Path, "home", lambda: tmp_path)

        context = state.AutoUpdateContext(repo, home, home / "logs" / "update_receipts")

        # Tick 1: 200 OK with ETag and new remote SHA_2
        p1 = watch.probe_watch_target(context, {})
        assert p1.not_modified is False
        assert p1.update_available is True
        assert p1.target_sha == SHA_2
        assert p1.etag == '"etag-v1"'
        assert seen_headers[-1] is None

        # Tick 2: sends If-None-Match -> 304 Not Modified, preserves target_sha
        saved = {"repository": p1.repository, "branch": p1.branch, "etag": p1.etag, "targetSha": p1.target_sha}
        p2 = watch.probe_watch_target(context, saved)
        assert p2.not_modified is True
        assert p2.update_available is True
        assert p2.target_sha == SHA_2
        assert seen_headers[-1] == '"etag-v1"'

        # Local HEAD ahead of remote tip (remote tip is ancestor of HEAD) -> up to date
        git("reset", "--hard", ahead_sha)
        server_state["etag"] = '"etag-v2"'
        server_state["sha"] = base_sha
        p3 = watch.probe_watch_target(context, saved)
        assert p3.not_modified is False
        assert p3.target_sha == base_sha
        assert p3.update_available is False
    finally:
        server.shutdown()
        server.server_close()


# ---- End-to-end CLI dispatch (enable --every, run-scheduled, trigger, owed recovery, disable) ----


@pytest.mark.platforms("linux")
def test_enable_every_switch_and_disable_via_real_systemd_transaction(watch_env, monkeypatch):
    from tests.hermes_cli.test_update_auto_schedule_systemd import FakeSystemd

    context = watch_env
    info = scheduler.paths(auto._spec(context, None, interval_seconds=300))
    manager = FakeSystemd(info)
    monkeypatch.setattr(common, "locate_command", lambda name: SimpleNamespace(command=("/fake/" + name,)))
    monkeypatch.setattr(common.subprocess, "run", manager.run)

    # Enable continuous watch mode every 5m
    opts = _args("enable", "--every", "5m")
    opts.func(opts)
    saved = state.read_status(context)
    assert saved["enabled"] is True
    assert saved["mode"] == "watch"
    assert saved["schedule"] is None
    assert saved["interval"] == "5m"
    assert saved["intervalSeconds"] == 300
    timer_text = info["path"].read_text(encoding="utf-8-sig")
    assert "OnActiveSec=300s" in timer_text and "OnUnitInactiveSec=300s" in timer_text

    # Switch cleanly to daily --time 04:00 without orphaning units
    opts2 = _args("enable", "--time", "04:00")
    opts2.func(opts2)
    saved2 = state.read_status(context)
    assert saved2["mode"] == "scheduled" and saved2["schedule"] == "04:00" and saved2["intervalSeconds"] is None
    assert "OnCalendar=*-*-* 04:00:00" in info["path"].read_text(encoding="utf-8-sig")

    # Switch back to --every 15m, then disable
    opts3 = _args("enable", "--every", "15m")
    opts3.func(opts3)
    assert state.read_status(context)["intervalSeconds"] == 900
    opts4 = _args("disable")
    opts4.func(opts4)
    saved4 = state.read_status(context)
    assert saved4["enabled"] is False and saved4["mode"] == "manual" and saved4["intervalSeconds"] is None
    assert not manager.active


def test_watch_run_scheduled_and_trigger_full_lifecycle(watch_env, monkeypatch):
    context = watch_env
    (context.home / "config.yaml").write_text(
        "updates:\n  auto:\n    idle_wait_minutes: 0\n    settle_minutes: 5\n    cooldown_minutes: 0\n    max_consecutive_failures: 2\n",
        encoding="utf-8",
    )
    # Configure watch mode directly (platform-independent)
    spec = auto._spec(context, None, interval_seconds=300)
    info = scheduler.paths(spec)
    with state.operation_lock(context):
        state.write_status(context, {
            **state.default_status(context),
            "enabled": True, "mode": "watch", "schedule": None,
            "interval": "5m", "intervalSeconds": 300,
            "schedulerType": info["backend"], "schedulerPath": str(info["path"]),
        })

    clock = {"now": 1000.0}
    monkeypatch.setattr(auto.time, "time", lambda: clock["now"])
    probe_state = {"probe": _probe(SHA_1, etag='"e1"')}
    monkeypatch.setattr(auto, "probe_watch_target", lambda ctx, w: probe_state["probe"])

    runs: list[tuple[str, str]] = []
    next_result = {"status": "update_failed", "code": 12}

    def fake_run_update(ctx, status, args):
        runs.append((probe_state["probe"].target_sha or "", next_result["status"]))
        status["status"] = next_result["status"]
        state.write_status(ctx, status)
        return next_result["code"]

    monkeypatch.setattr(auto, "run_update", fake_run_update)

    # Tick 1 (run-scheduled): new SHA_1 -> coalescing (no updater spawned)
    opts = _args("run-scheduled", "--scheduler-identity", context.identity)
    opts.func(opts)
    assert runs == []
    assert state.read_status(context)["status"] == "coalescing"

    # Tick 2 (trigger): bypasses settle_minutes -> applies immediately, fails #1 on SHA_1
    t_opts = _args("trigger")
    with pytest.raises(SystemExit) as exc:
        t_opts.func(t_opts)
    assert exc.value.code == 12
    assert runs == [(SHA_1, "update_failed")]
    s1 = state.read_status(context)
    assert s1["watch"]["failedSha"] == SHA_1 and s1["watch"]["consecutiveFailures"] == 1

    # Tick 3 (trigger on same SHA_1): skipped_failed_sha -> no updater spawned
    t_opts.func(t_opts)
    assert len(runs) == 1
    assert state.read_status(context)["status"] == "skipped_failed_sha"

    # Tick 4 (new SHA_2 fails #2): trips circuit breaker -> paused_failures
    probe_state["probe"] = _probe(SHA_2, etag='"e2"')
    with pytest.raises(SystemExit) as exc2:
        t_opts.func(t_opts)
    assert exc2.value.code == 12
    s2 = state.read_status(context)
    assert s2["status"] == "paused_failures" and s2["watch"]["consecutiveFailures"] == 2

    # Tick 5 (new SHA_3 while paused): stays paused_failures, updater NOT called
    probe_state["probe"] = _probe(SHA_3, etag='"e3"')
    t_opts.func(t_opts)
    assert len(runs) == 2
    assert state.read_status(context)["status"] == "paused_failures"

    # Owed recovery bypasses non-owed paused_failures AND clears breaker on success!
    monkeypatch.setattr(auto, "recovery_owed", lambda c: True)
    next_result.update(status="success", code=0)
    t_opts.func(t_opts)
    assert len(runs) == 3
    s_owed = state.read_status(context)
    assert s_owed["watch"]["consecutiveFailures"] == 0 and s_owed["watch"]["pausedReason"] is None
    monkeypatch.setattr(auto, "recovery_owed", lambda c: False)

    # Manual run-now success clears paused_failures so trigger works again
    with state.operation_lock(context):
        st = state.read_status(context)
        st["status"] = "paused_failures"
        st["watch"]["consecutiveFailures"] = 2
        st["watch"]["pausedReason"] = "paused"
        state.write_status(context, st)
    run_now = _args("run-now")
    run_now.func(run_now)
    s_recovered = state.read_status(context)
    assert s_recovered["watch"]["consecutiveFailures"] == 0
    assert s_recovered["watch"]["pausedReason"] is None


def test_trigger_works_without_background_timer_enabled_and_rejects_target_overrides(watch_env, monkeypatch):
    context = watch_env
    assert state.read_status(context)["enabled"] is False
    monkeypatch.setattr(auto, "probe_watch_target", lambda ctx, w: _probe(SHA_OLD, available=False, etag='"e0"'))
    opts = _args("trigger")
    opts.func(opts)
    saved = state.read_status(context)
    assert saved["enabled"] is False and saved["mode"] == "manual" and saved["status"] == "up_to_date"
    assert saved["watch"]["etag"] == '"e0"'

    # --branch / --channel overrides are refused on trigger (security boundary)
    with pytest.raises(SystemExit):
        _args("trigger", "--branch", "feature")
    with pytest.raises(SystemExit):
        _args("trigger", "--channel", "canary")


# ---- Audit regression tests (P0 #1-#4, P1 #5-#10, P2 #11-#16) ----


def test_post_pull_failure_recovery_needed_does_not_loop_and_respects_gates(watch_env, monkeypatch):
    context = watch_env
    (context.home / "config.yaml").write_text(
        "updates:\n  auto:\n    idle_wait_minutes: 0\n    settle_minutes: 0\n    cooldown_minutes: 0\n    max_consecutive_failures: 2\n",
        encoding="utf-8",
    )
    # Simulate HEAD already at SHA_1 after a failed post-pull step (update_available=False, recovery_needed=True)
    monkeypatch.setattr(auto, "recovery_needed", lambda c, sha: True)
    monkeypatch.setattr(auto, "probe_watch_target", lambda ctx, w: _probe(SHA_1, current_sha=SHA_1, available=False))
    runs: list[int] = []

    def fail_update(ctx, status, args):
        runs.append(1)
        status.update(status="followup_required", error="uv sync failed", receiptPath="/r/1.json",
                      terminalReceipt={"outcome": "partial"}, exitCode=14)
        state.write_status(ctx, status)
        return 14

    monkeypatch.setattr(auto, "run_update", fail_update)
    opts = _args("trigger")

    # Attempt 1 fails on SHA_1 -> records failedSha=SHA_1, consecutiveFailures=1
    with pytest.raises(SystemExit) as exc:
        opts.func(opts)
    assert exc.value.code == 14 and len(runs) == 1
    s1 = state.read_status(context)
    assert s1["watch"]["failedSha"] == SHA_1 and s1["watch"]["consecutiveFailures"] == 1

    # Attempt 2 with same HEAD=SHA_1 -> skipped_failed_sha (NO infinite backup loop!) AND preserves receipt diagnostics!
    opts.func(opts)
    assert len(runs) == 1
    s2 = state.read_status(context)
    assert s2["status"] == "skipped_failed_sha"
    assert s2["receiptPath"] == "/r/1.json" and s2["terminalReceipt"] == {"outcome": "partial"} and s2["exitCode"] == 14


def test_paused_failures_short_circuits_without_network_probe_and_preserves_error(watch_env, monkeypatch):
    context = watch_env
    with state.operation_lock(context):
        state.write_status(context, {
            **state.default_status(context),
            "status": "paused_failures",
            "error": "Paused after 2 consecutive auto-update failures (last error: disk full)",
            "receiptPath": "/r/fail.json",
            "terminalReceipt": {"outcome": "failed"},
            "exitCode": 11,
            "watch": {"consecutiveFailures": 2, "failedSha": SHA_2, "pausedReason": "Paused after 2 failures"},
        })
    monkeypatch.setattr(auto, "probe_watch_target", lambda *a, **kw: pytest.fail("must not hit network while paused"))
    opts = _args("trigger")
    opts.func(opts)
    saved = state.read_status(context)
    assert saved["status"] == "paused_failures"
    assert "disk full" in saved["error"]
    assert saved["receiptPath"] == "/r/fail.json" and saved["exitCode"] == 11


def test_owed_recovery_repeated_failures_trip_owed_recovery_breaker(watch_env, monkeypatch):
    context = watch_env
    (context.home / "config.yaml").write_text(
        "updates:\n  auto:\n    idle_wait_minutes: 0\n    max_consecutive_failures: 2\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(auto, "recovery_owed", lambda c: True)
    monkeypatch.setattr(auto, "probe_watch_target", lambda *a, **kw: pytest.fail("must not probe during owed recovery or pause"))
    runs: list[int] = []

    def always_fail(ctx, status, args):
        runs.append(1)
        status.update(status="backup_failed", error="disk full", exitCode=11)
        state.write_status(ctx, status)
        return 11

    monkeypatch.setattr(auto, "run_update", always_fail)
    opts = _args("trigger")
    with pytest.raises(SystemExit):
        opts.func(opts)
    with pytest.raises(SystemExit):
        opts.func(opts)
    assert len(runs) == 2
    saved = state.read_status(context)
    assert saved["status"] == "paused_failures"
    assert saved["watch"]["owedRecoveryPaused"] is True
    assert "disk full" in saved["error"]

    # Third tick does NOT loop backups forever
    opts.func(opts)
    assert len(runs) == 2


def test_reconcile_run_updates_watch_failures_cooldown_and_manual_recovery(watch_env):
    from hermes_cli import update_auto_run as runner

    context = watch_env
    context.receipt_directory.mkdir(parents=True, exist_ok=True)

    # 1. Interrupted watch run that failed -> reconcile_run records failedSha & trips paused_failures
    (context.receipt_directory / "update_fail.json").write_text(json.dumps({
        "correlation_id": "corr-fail", "finished_at": "2027-01-01T00:00:00Z",
        "outcome": "failed", "exit_code": 12, "stop_reason": "venv build failed",
    }), encoding="utf-8")
    status = {
        **state.default_status(context),
        "status": "running", "runPending": True, "correlationId": "corr-fail",
        "pendingRunKind": "watch", "pendingTargetSha": SHA_2,
        "watch": {"consecutiveFailures": 1, "failedSha": SHA_1},
    }
    with state.operation_lock(context):
        assert runner.reconcile_run(context, status) is False
    assert status["status"] == "paused_failures"
    assert status["watch"]["consecutiveFailures"] == 2
    assert status["watch"]["failedSha"] == SHA_2
    assert "venv build failed" in status["error"]

    # 2. Interrupted unverified watch run already counted -> reconcile to failed does NOT double-count
    status_unv = {
        **state.default_status(context),
        "status": "unverified", "runPending": True, "correlationId": "corr-fail",
        "pendingRunKind": "watch", "pendingTargetSha": SHA_2, "watchOutcomeRecorded": True,
        "watch": {"consecutiveFailures": 1, "failedSha": SHA_2},
    }
    with state.operation_lock(context):
        assert runner.reconcile_run(context, status_unv) is False
    assert status_unv["watch"]["consecutiveFailures"] == 1

    # 3. Interrupted manual run-now that succeeded -> reconcile clears paused_failures!
    (context.receipt_directory / "update_ok.json").write_text(json.dumps({
        "correlation_id": "corr-ok", "finished_at": "2027-01-01T01:00:00Z",
        "outcome": "success", "exit_code": 0, "pre_update": {"sha": SHA_1}, "post_update": {"sha": SHA_2},
    }), encoding="utf-8")
    status_manual = {
        **state.default_status(context),
        "status": "running", "runPending": True, "correlationId": "corr-ok",
        "pendingRunKind": "manual",
        "watch": {"consecutiveFailures": 2, "failedSha": SHA_1, "pausedReason": "paused"},
    }
    with state.operation_lock(context):
        assert runner.reconcile_run(context, status_manual) is False
    assert status_manual["status"] == "success"
    assert status_manual["watch"]["consecutiveFailures"] == 0
    assert status_manual["watch"]["pausedReason"] is None


def test_stable_and_canary_probe_make_single_source_check_without_extra_resolve(watch_env, monkeypatch):
    from hermes_cli import source_check, source_releases, update_channel

    context = watch_env
    monkeypatch.setattr("hermes_cli.update_auto_run.require_source_install", lambda c: None)
    monkeypatch.setattr(source_releases, "resolve_source_target",
                        lambda *a, **kw: pytest.fail("stable/canary must not redundantly call resolve_source_target"))
    for ch in ("stable", "canary"):
        monkeypatch.setattr(update_channel, "read_channel_config", lambda home=None: {})
        monkeypatch.setattr(update_channel, "resolve_update_channel", lambda cfg, root, c=ch: c)
        calls: list[dict] = []
        monkeypatch.setattr(source_check, "check_for_updates", lambda **kw: calls.append(kw) or {
            "supported": True, "updateAvailable": False, "currentSha": SHA_1, "targetSha": SHA_1, "branch": None,
        })
        probe = watch.probe_watch_target(context, {})
        assert len(calls) == 1
        assert calls[0]["channel"] == ch and calls[0]["branch"] is None
        assert probe.channel == ch and probe.etag is None


def test_200_without_etag_clears_old_etag_and_malformed_etag_is_sanitized(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr("hermes_cli.update_auto_run.require_source_install", lambda c: None)
    monkeypatch.setattr("hermes_cli.update_channel.read_channel_config", lambda home=None: {})
    monkeypatch.setattr("hermes_cli.update_channel.resolve_update_channel", lambda *a: "main")
    monkeypatch.setattr("hermes_cli.source_check._git_stdout",
                        lambda args, **kw: "https://github.com/NousResearch/hermes-agent.git" if args[0] == "remote" else SHA_OLD)
    monkeypatch.setattr(watch, "_is_ancestor", lambda *a, **kw: False)
    sent_etags: list[str | None] = []

    def fake_sha(repo_name, branch, etag):
        sent_etags.append(etag)
        return 200, SHA_2, None  # 200 OK with no ETag header

    monkeypatch.setattr(watch, "_conditional_github_sha", fake_sha)
    context = state.AutoUpdateContext(repo, home, home / "logs" / "update_receipts")

    # 1. 200 without ETag clears old ETag (never pairs old ETag with new SHA)
    p1 = watch.probe_watch_target(context, {
        "channel": "main", "repository": "NousResearch/hermes-agent", "branch": "main",
        "etag": '"old-etag"', "targetSha": SHA_1,
    })
    assert sent_etags[-1] == '"old-etag"'
    assert p1.target_sha == SHA_2 and p1.etag is None

    # 2. Poisoned CR/LF or non-ASCII cached ETag is dropped instead of failing http.client
    p2 = watch.probe_watch_target(context, {
        "channel": "main", "repository": "NousResearch/hermes-agent", "branch": "main",
        "etag": "bad\r\ninjected", "targetSha": SHA_1,
    })
    assert sent_etags[-1] is None and p2.target_sha == SHA_2

    # 3. Spurious 304 when no If-None-Match was sent raises ValueError (not KeyError)
    monkeypatch.setattr(watch, "_conditional_github_sha", lambda r, b, e: (304, None, None))
    with pytest.raises(ValueError, match="no valid commit SHA"):
        watch.probe_watch_target(context, {})


def test_is_ancestor_skips_merge_base_when_commit_absent_locally(tmp_path, monkeypatch):
    from hermes_cli import source_check, update_downgrade_guard

    monkeypatch.setattr(update_downgrade_guard, "local_presence", lambda read, sha, args: "absent")
    monkeypatch.setattr(source_check, "_git_run",
                        lambda args, **kw: pytest.fail("merge-base must not run for absent commit"))
    assert watch._is_ancestor(tmp_path, "git", SHA_2) is False


def test_channel_switch_resets_coalescing_and_failed_sha_and_backward_clock_does_not_jam_cooldown():
    policy = watch.WatchPolicy(settle_minutes=5, cooldown_minutes=30, max_defer_minutes=10, max_consecutive_failures=2)
    prior = {
        "channel": "stable", "repository": None, "branch": None, "targetSha": SHA_1,
        "firstSeenAt": 100.0, "lastChangedAt": 100.0, "lastCheckedAt": 100.0,
        "failedSha": SHA_1, "consecutiveFailures": 1, "lastAppliedAt": 5000.0,
    }
    # Switch stable -> canary (both repository=None, branch=None) with same SHA_1: failedSha & firstSeenAt reset!
    canary_probe = watch.WatchProbe(
        supported=True, update_available=True, current_sha=SHA_OLD, target_sha=SHA_1,
        etag=None, not_modified=False, repository=None, branch=None, channel="canary",
    )
    # Also test backward clock step (now_ts=1000 < lastAppliedAt=5000): cooldown must NOT jam!
    d = watch.evaluate_watch_gate(prior, canary_probe, policy, now_ts=1000.0)
    assert d.action == "coalescing"
    assert d.watch_state["channel"] == "canary"
    assert d.watch_state["failedSha"] is None
    assert d.watch_state["firstSeenAt"] == 1000.0


def test_read_watch_policy_rejects_malformed_mapping_shapes_and_plan_shows_watch_interval(watch_env, capsys, monkeypatch):
    context = watch_env
    for raw in ("updates: true\n", "updates:\n  auto: []\n", "updates:\n  auto: false\n"):
        (context.home / "config.yaml").write_text(raw, encoding="utf-8")
        with pytest.raises(ValueError, match="mapping"):
            watch.read_watch_policy(context.home)

    # Restore valid config and verify `plan` prints watch cadence
    (context.home / "config.yaml").write_text("updates: {}\n", encoding="utf-8")
    with state.operation_lock(context):
        state.write_status(context, {
            **state.default_status(context),
            "enabled": True, "mode": "watch", "interval": "5m", "intervalSeconds": 300,
        })
    monkeypatch.setattr(auto, "check_update", lambda ctx, a: {
        "supported": True, "updateAvailable": True, "currentSha": SHA_OLD, "targetSha": SHA_1,
    })
    opts = _args("plan")
    opts.func(opts)
    assert "Scheduled time: every 5m" in capsys.readouterr().out


def test_conditional_github_sha_401_fallback_and_spent_403_no_retry(monkeypatch):
    import io
    import urllib.error

    calls: list[str | None] = []
    monkeypatch.setattr("hermes_cli.github_api.github_token", lambda: "ghp_" + "a" * 30)

    # 1. 401 on auth token retries anonymously with weak ETag preserved
    def fake_get_401(url, *, accept, token, etag):
        calls.append(token)
        if token is not None:
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(b""))
        return 304, None, 'W/"weak-etag"'

    monkeypatch.setattr(watch, "_conditional_github_get", fake_get_401)
    code, sha, etag = watch._conditional_github_sha("NousResearch/hermes-agent", "main", 'W/"weak-etag"')
    assert (code, sha, etag) == (304, None, 'W/"weak-etag"')
    assert len(calls) == 2 and calls[0] is not None and calls[1] is None

    # 2. 403 with x-ratelimit-remaining: 0 does NOT retry anonymously
    calls.clear()

    def fake_get_spent(url, *, accept, token, etag):
        calls.append(token)
        raise urllib.error.HTTPError(url, 403, "Forbidden", {"x-ratelimit-remaining": "0"}, io.BytesIO(b""))

    monkeypatch.setattr(watch, "_conditional_github_get", fake_get_spent)
    with pytest.raises(watch._GitHubProbeError) as raised:
        watch._conditional_github_sha("NousResearch/hermes-agent", "main", None)
    assert len(calls) == 1 and raised.value.authenticated is True


def test_watch_mode_respects_deferred_busy_and_parent_branch_override_is_rejected(watch_env, monkeypatch):
    context = watch_env
    (context.home / "config.yaml").write_text(
        "updates:\n  auto:\n    idle_wait_minutes: 0.001\n    settle_minutes: 0\n    cooldown_minutes: 0\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(auto, "probe_watch_target", lambda ctx, w: _probe(SHA_1))
    monkeypatch.setattr(idle, "live_work", lambda p: {"active_agents": 1, "active_work": [{"kind": "chat", "session": "s"}]})
    monkeypatch.setattr(idle, "_POLL_S", 0.001)
    monkeypatch.setattr(auto, "run_update", lambda *a: pytest.fail("updater must not run while gateway busy"))
    opts = _args("trigger")
    opts.func(opts)
    assert state.read_status(context)["status"] == "deferred_busy"

    # Parent-level `hermes update --branch foo auto trigger` must be rejected by _validate_options
    parser = argparse.ArgumentParser()
    build_update_parser(parser.add_subparsers(), cmd_update=lambda args: pytest.fail("manual updater ran"))
    parent_override = parser.parse_args(["update", "--branch", "foo", "auto", "trigger"])
    with pytest.raises(SystemExit):
        parent_override.func(parent_override)
