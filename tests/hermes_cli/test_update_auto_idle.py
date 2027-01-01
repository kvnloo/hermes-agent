"""Scheduled updates wait for idle gateways instead of moving the checkout under live turns."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import update_auto as auto, update_auto_idle as idle, update_auto_state as state
from hermes_cli import update_auto_precheck as precheck


@pytest.fixture
def context(tmp_path, monkeypatch):
    root = tmp_path / "home"
    root.mkdir()
    (root / "config.yaml").write_text("updates:\n  auto:\n    idle_wait_minutes: 0.005\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HERMES_GATEWAY_LOCK_DIR", str(tmp_path / "host-state"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    install = Path(precheck.__file__).resolve().parents[1]
    ctx = state.AutoUpdateContext(install, root, root / "logs" / "update_receipts")
    monkeypatch.setattr(auto, "_configured_spec", lambda *a: SimpleNamespace(schedule="04:00", plan_times=[]))
    monkeypatch.setattr(auto.scheduler, "scheduled_action", lambda *a: "run")
    monkeypatch.setattr(auto, "check_update", lambda *a: {"updateAvailable": True, "currentSha": "old"})
    monkeypatch.setattr(auto, "recovery_needed", lambda *a: False)
    return ctx


def _slot(ctx, monkeypatch, answers):
    """Run one scheduled slot against a gateway whose ``active-work`` answers come from ``answers``."""
    calls = []
    monkeypatch.setattr(idle, "live_work", lambda home: answers.pop(0) if len(answers) > 1 else answers[0])
    monkeypatch.setattr(auto, "_run", lambda *a: calls.append("updater") or 0)
    status = {**state.default_status(ctx), "enabled": True}
    with state.operation_lock(ctx):
        assert auto._scheduled(ctx, status, SimpleNamespace(scheduler_identity=ctx.identity)) == 0
    return calls


def test_a_slot_skips_the_update_while_a_turn_is_still_running(context, monkeypatch):
    turn = {"active_agents": 1, "active_work": [{"kind": "chat", "session": "agent:main:telegram:dm:42"}]}
    assert _slot(context, monkeypatch, [turn]) == []
    saved = state.read_status(context)
    assert saved["status"] == "deferred_busy"
    assert saved["busy"] == ["default: chat turn agent:main:telegram:dm:42"]


def test_a_slot_updates_once_the_gateway_goes_idle(context, monkeypatch):
    turn = {"active_agents": 1, "active_work": [{"kind": "chat", "session": "s"}]}
    assert _slot(context, monkeypatch, [turn, {"active_agents": 0, "active_work": []}]) == ["updater"]


def test_a_wedged_cron_alone_does_not_hold_the_slot(context, monkeypatch):
    # The control socket counts every running cron in active_agents, wedged ones included.
    wedged = {"active_agents": 1, "active_work": [{"kind": "cron", "job_id": "j", "wedged": True}]}
    assert _slot(context, monkeypatch, [wedged]) == ["updater"]


def test_a_count_without_named_units_still_holds_the_slot(context, monkeypatch):
    # gateway_state.json from an older gateway can carry a count and no units.
    assert _slot(context, monkeypatch, [{"active_agents": 2, "active_work": []}]) == []
    assert state.read_status(context)["busy"] == ["default: 2 active agent run(s)"]


def test_a_failed_earlier_run_does_not_skip_the_idle_gate(context, monkeypatch):
    # A refused or failed receipt sends the slot to the updater, but owes no recovery.
    monkeypatch.setattr(auto, "recovery_needed", precheck.recovery_needed)
    context.receipt_directory.mkdir(parents=True)
    for name in ("latest.json", "latest-update.json"):
        (context.receipt_directory / name).write_text(
            '{"outcome": "refused", "finished_at": "x"}', encoding="utf-8"
        )
    turn = {"active_agents": 1, "active_work": [{"kind": "chat", "session": "s"}]}
    assert _slot(context, monkeypatch, [turn]) == []
    assert state.read_status(context)["status"] == "deferred_busy"


def test_an_owed_restart_runs_the_updater_while_busy(context, monkeypatch):
    monkeypatch.setattr(auto, "recovery_needed", precheck.recovery_needed)
    (context.home / "serve_restart_pending").mkdir()
    (context.home / "serve_restart_pending" / "owed").write_text("{}", encoding="utf-8")
    turn = {"active_agents": 1, "active_work": [{"kind": "chat", "session": "s"}]}
    assert _slot(context, monkeypatch, [turn]) == ["updater"]


@pytest.mark.parametrize("budget", [".inf", ".nan", "-1"])
def test_an_unbounded_or_negative_wait_is_refused(context, budget):
    (context.home / "config.yaml").write_text(
        f"updates:\n  auto:\n    idle_wait_minutes: {budget}\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="idle_wait_minutes"):
        idle.idle_wait_minutes(context.home)


def test_a_recovery_only_slot_is_not_gated(context, monkeypatch):
    # No update to apply: the updater only settles the earlier run and moves no code.
    monkeypatch.setattr(auto, "recovery_needed", precheck.recovery_needed)
    monkeypatch.setattr(auto, "check_update", lambda *a: {"updateAvailable": False, "currentSha": "old"})
    context.receipt_directory.mkdir(parents=True)
    for name in ("latest.json", "latest-update.json"):
        (context.receipt_directory / name).write_text(
            '{"outcome": "failed", "finished_at": "x"}', encoding="utf-8"
        )
    turn = {"active_agents": 1, "active_work": [{"kind": "chat", "session": "s"}]}
    assert _slot(context, monkeypatch, [turn]) == ["updater"]
