"""Approval transport plugin contract and fail-closed host routing."""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest
import hermes_yaml as yaml

from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest
from approval import context as approval_context, prompt as approval_prompt


def _manifest(name: str = "fixture-approval") -> PluginManifest:
    return PluginManifest(
        name=name,
        version="1.0.0",
        description="fixture",
        source="user",
        key=name,
    )


def _context(manager: PluginManager, name: str = "fixture-approval") -> PluginContext:
    return PluginContext(_manifest(name), manager)


def _request():
    from hermes_cli.approval_transport import ApprovalRequest

    return ApprovalRequest.create(
        command="rm -rf /tmp/example",
        description="recursive delete",
        pattern_key="rm_recursive",
        pattern_keys=("rm_recursive",),
        session_key="session-a",
        surface="cli",
        allow_session=True,
        allow_permanent=True,
    )


def test_context_registers_owned_approval_transport():
    manager = PluginManager()
    callback = lambda request: request.respond("deny")

    _context(manager).register_approval_transport("phone", callback)

    registered = manager.get_approval_transport("phone")
    assert registered is not None
    assert registered.name == "phone"
    assert registered.plugin_id == "fixture-approval"
    assert registered.present is callback


def test_transport_names_are_unique_and_builtin_is_reserved():
    manager = PluginManager()
    _context(manager, "first").register_approval_transport("phone", lambda request: None)

    with pytest.raises(ValueError, match="already registered"):
        _context(manager, "second").register_approval_transport("phone", lambda request: None)
    with pytest.raises(ValueError, match="reserved"):
        _context(manager).register_approval_transport("builtin", lambda request: None)


def test_force_reload_clears_transport_registry(monkeypatch):
    manager = PluginManager()
    _context(manager).register_approval_transport("phone", lambda request: None)
    manager._discovered = True
    monkeypatch.setattr(manager, "_discover_and_load_inner", lambda: None)

    manager.discover_and_load(force=True)

    assert manager.get_approval_transport("phone") is None


def test_transport_registry_is_manager_and_profile_isolated(monkeypatch, tmp_path):
    first = PluginManager()
    second = PluginManager()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "work"))
    _context(first).register_approval_transport("phone", lambda request: None)

    assert first.get_approval_transport("phone") is not None
    assert second.get_approval_transport("phone") is None
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "personal"))
    assert first.get_approval_transport("phone") is None


def test_host_accepts_bound_sync_and_async_decisions():
    from hermes_cli.approval_transport import invoke_approval_transport

    request = _request()
    sync_result = invoke_approval_transport(
        lambda received: received.respond("session"), request, timeout_seconds=1
    )

    async def present(received):
        await asyncio.sleep(0)
        return received.respond("once")

    async_result = invoke_approval_transport(present, request, timeout_seconds=1)

    assert sync_result.choice == "session"
    assert sync_result.failure is None
    assert async_result.choice == "once"
    assert async_result.failure is None


def test_host_rejects_scope_not_offered_by_request():
    from hermes_cli.approval_transport import ApprovalRequest, invoke_approval_transport

    request = ApprovalRequest.create(
        command="dangerous",
        description="dangerous",
        pattern_key="danger",
        pattern_keys=("danger",),
        session_key="session-a",
        surface="cli",
        allow_session=False,
        allow_permanent=False,
    )

    result = invoke_approval_transport(
        lambda received: received.respond("always"), request, timeout_seconds=1
    )

    assert result.choice == "deny"
    assert result.failure == "invalid"


@pytest.mark.parametrize(
    ("present", "failure"),
    [
        (lambda request: {"choice": "once"}, "invalid"),
        (lambda request: request.respond("bogus"), "invalid"),
        (
            lambda request: type(request.respond("once"))(
                request_id="stale",
                request_digest=request.digest,
                choice="once",
            ),
            "stale",
        ),
        (
            lambda request: type(request.respond("once"))(
                request_id=request.request_id,
                request_digest="changed",
                choice="once",
            ),
            "stale",
        ),
    ],
)
def test_host_rejects_invalid_or_stale_decisions(present, failure):
    from hermes_cli.approval_transport import invoke_approval_transport

    result = invoke_approval_transport(present, _request(), timeout_seconds=1)

    assert result.choice == "deny"
    assert result.failure == failure


def test_host_timeout_and_exception_deny_without_waiting_forever():
    from hermes_cli.approval_transport import invoke_approval_transport

    def hangs(_request):
        time.sleep(1)

    def crashes(_request):
        raise RuntimeError("transport offline")

    started = time.monotonic()
    timeout = invoke_approval_transport(hangs, _request(), timeout_seconds=0.02)
    exception = invoke_approval_transport(crashes, _request(), timeout_seconds=1)

    assert time.monotonic() - started < 0.5
    assert (timeout.choice, timeout.failure) == ("deny", "timeout")
    assert (exception.choice, exception.failure) == ("deny", "error")


def test_host_transport_wait_is_interruptible_and_pollable():
    from hermes_cli.approval_transport import invoke_approval_transport

    polls = []

    def hangs(_request):
        time.sleep(1)

    result = invoke_approval_transport(
        hangs,
        _request(),
        timeout_seconds=1,
        poll_interval=0.01,
        on_poll=lambda: polls.append(1),
        is_interrupted=lambda: len(polls) >= 1,
    )

    assert result.choice == "deny"
    assert result.failure == "interrupted"
    assert polls


def test_host_rejects_decision_completed_after_deadline(monkeypatch):
    import hermes_cli.approval_transport as transport_module

    main_thread = threading.get_ident()

    def clock():
        # The host starts at t=0 with a one-second budget. The worker reports
        # completion at t=2 before the host dequeues the result. Acceptance is
        # bound to completion time, not to a queue/scheduler race.
        return 0.0 if threading.get_ident() == main_thread else 2.0

    monkeypatch.setattr(transport_module.time, "monotonic", clock)

    result = transport_module.invoke_approval_transport(
        lambda request: request.respond("once"),
        _request(),
        timeout_seconds=1,
    )

    assert result.choice == "deny"
    assert result.failure == "timeout"


def test_host_caps_hung_transport_workers():
    from hermes_cli.approval_transport import (
        _MAX_ACTIVE_TRANSPORT_WORKERS,
        invoke_approval_transport,
    )

    release = threading.Event()

    def hangs(_request):
        release.wait()

    try:
        results = [
            invoke_approval_transport(hangs, _request(), timeout_seconds=0.001)
            for _ in range(_MAX_ACTIVE_TRANSPORT_WORKERS + 1)
        ]
    finally:
        release.set()

    assert results[-1].choice == "deny"
    assert results[-1].failure == "busy"


def _configure_manual_guard(monkeypatch, approval_module, manager, *, fallback=None):
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
    monkeypatch.setattr(approval_module, "_is_interactive_cli", lambda: True)
    monkeypatch.setattr(approval_module, "_is_gateway_approval_context", lambda: False)
    monkeypatch.setattr(approval_module, "detect_hardline_command", lambda command: (False, ""))
    monkeypatch.setattr(approval_module, "_check_sudo_stdin_guard", lambda command: (False, ""))
    monkeypatch.setattr(approval_module, "_match_user_deny_rule", lambda command: None)
    monkeypatch.setattr(approval_module, "_command_matches_permanent_allowlist", lambda command: False)
    monkeypatch.setattr(approval_module, "detect_dangerous_command", lambda command: (True, "danger", "dangerous"))
    monkeypatch.setattr(
        approval_module,
        "get_current_session_key",
        lambda *args, **kwargs: "session-a",
    )
    monkeypatch.setattr(approval_module, "is_approved", lambda *args: False)
    monkeypatch.setattr(approval_prompt, "get_plugin_manager", lambda: manager)
    monkeypatch.setattr(approval_context, "_get_approval_transport_config", lambda: ("phone", fallback))


def test_cli_selected_transport_replaces_builtin_prompt(monkeypatch):
    from approval import gate as approval

    manager = PluginManager()
    seen = []
    _context(manager).register_approval_transport(
        "phone", lambda request: seen.append(request) or request.respond("once")
    )
    _configure_manual_guard(monkeypatch, approval, manager)

    def builtin(*args, **kwargs):
        raise AssertionError("builtin prompt must not materialize")

    result = approval.check_all_command_guards(
        "rm -rf /tmp/example", "local", approval_callback=builtin
    )

    assert result["approved"] is True
    assert result["user_approved"] is True
    assert len(seen) == 1
    assert seen[0].command == "rm -rf /tmp/example"
    assert seen[0].allowed_choices == ("once", "session", "always", "deny")


def test_gateway_selected_transport_does_not_require_gateway_notifier(monkeypatch):
    from approval import gate as approval
    import approval.context as tools_approval_context

    manager = PluginManager()
    seen = []
    _context(manager).register_approval_transport(
        "phone", lambda request: seen.append(request) or request.respond("once")
    )
    _configure_manual_guard(monkeypatch, approval, manager)
    monkeypatch.setattr(approval, "_is_interactive_cli", lambda: False)
    monkeypatch.setattr(approval, "_is_gateway_approval_context", lambda: True)
    monkeypatch.setattr(tools_approval_context, "_is_gateway_approval_context", lambda: True)
    monkeypatch.setattr(approval, "_gateway_notify_cbs", {})

    result = approval.check_all_command_guards("rm -rf /tmp/example", "local")

    assert result["approved"] is True
    assert len(seen) == 1
    assert seen[0].surface == "gateway"


def test_execute_code_gateway_uses_selected_transport(monkeypatch):
    from approval import gate as approval
    import approval.context as tools_approval_context

    manager = PluginManager()
    seen = []
    _context(manager).register_approval_transport(
        "phone", lambda request: seen.append(request) or request.respond("once")
    )
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
    monkeypatch.setattr(approval, "_is_gateway_approval_context", lambda: True)
    monkeypatch.setattr(tools_approval_context, "_is_gateway_approval_context", lambda: True)
    monkeypatch.setattr(approval, "_is_cron_approval_context", lambda: False)
    monkeypatch.setattr(tools_approval_context, "_is_cron_approval_context", lambda: False)
    monkeypatch.setattr(
        approval, "get_current_session_key", lambda *args, **kwargs: "session-a"
    )
    monkeypatch.setattr(
        tools_approval_context, "get_current_session_key", lambda *args, **kwargs: "session-a"
    )
    monkeypatch.setattr(approval, "is_approved", lambda *args: False)
    monkeypatch.setattr(approval_prompt, "get_plugin_manager", lambda: manager)
    monkeypatch.setattr(
        approval_context, "_get_approval_transport_config", lambda: ("phone", None)
    )
    monkeypatch.setattr(approval, "_gateway_notify_cbs", {})

    result = approval.check_execute_code_guard("print('ok')", "local")

    assert result["approved"] is True
    assert len(seen) == 1
    assert seen[0].pattern_key == "execute_code"
    assert seen[0].surface == "gateway"


def test_transport_failure_denies_without_builtin_fallback(monkeypatch):
    from approval import gate as approval

    manager = PluginManager()
    _context(manager).register_approval_transport("phone", lambda request: {"choice": "once"})
    _configure_manual_guard(monkeypatch, approval, manager)
    builtin_calls = []

    result = approval.check_all_command_guards(
        "rm -rf /tmp/example",
        "local",
        approval_callback=lambda *args, **kwargs: builtin_calls.append(1) or "once",
    )

    assert result["approved"] is False
    assert result["outcome"] == "transport_invalid"
    assert builtin_calls == []


def test_transport_resolution_error_does_not_log_plugin_exception(monkeypatch, caplog):
    from approval import gate as approval

    monkeypatch.setattr(
        approval_context, "_get_approval_transport_config", lambda: ("phone", None)
    )

    def broken_manager():
        raise RuntimeError("plugin-owned-secret-value")

    monkeypatch.setattr(approval_prompt, "get_plugin_manager", broken_manager)

    result = approval._present_with_selected_transport(
        command="rm -rf /tmp/example",
        description="dangerous",
        pattern_key="rm_recursive",
        pattern_keys=["rm_recursive"],
        session_key="session-a",
        surface="cli",
        allow_session=True,
        allow_permanent=True,
    )

    assert result["choice"] == "deny"
    assert result["failure"] == "unavailable"
    assert "plugin-owned-secret-value" not in caplog.text


def test_redaction_failure_denies_before_transport_callback(monkeypatch):
    import agent.redact
    from approval import gate as approval

    manager = PluginManager()
    calls = []
    _context(manager).register_approval_transport(
        "phone", lambda request: calls.append(request) or request.respond("once")
    )
    _configure_manual_guard(monkeypatch, approval, manager)

    def redaction_failed(text, *, force=False):
        assert force is True
        if text in {"rm -rf /tmp/example", "dangerous"}:
            raise RuntimeError("redactor unavailable")
        return text

    monkeypatch.setattr(agent.redact, "redact_sensitive_text", redaction_failed)

    result = approval.check_all_command_guards("rm -rf /tmp/example", "local")

    assert result["approved"] is False
    assert result["outcome"] == "transport_error"
    assert calls == []


def test_explicit_builtin_fallback_uses_existing_surface(monkeypatch):
    from approval import gate as approval

    manager = PluginManager()
    _context(manager).register_approval_transport("phone", lambda request: {"choice": "once"})
    _configure_manual_guard(monkeypatch, approval, manager, fallback="builtin")
    builtin_calls = []

    result = approval.check_all_command_guards(
        "rm -rf /tmp/example",
        "local",
        approval_callback=lambda *args, **kwargs: builtin_calls.append(1) or "once",
    )

    assert result["approved"] is True
    assert builtin_calls == [1]


def test_live_temp_home_fixture_plugin_routes_and_hardline_stays_core_owned(
    tmp_path, monkeypatch
):
    """Real discovery + config + guard path under an isolated HERMES_HOME."""
    import hermes_cli.plugins as plugins_module
    from approval import gate as approval

    home = tmp_path / "hermes-home"
    plugin_dir = home / "plugins" / "fixture-approval"
    bundled = tmp_path / "empty-bundled"
    plugin_dir.mkdir(parents=True)
    bundled.mkdir()
    (plugin_dir / "plugin.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "fixture-approval",
                "version": "1.0.0",
                "description": "approval transport fixture",
            }
        )
    )
    (plugin_dir / "__init__.py").write_text(
        """import json
import os
from pathlib import Path


def present(request):
    output = Path(os.environ["HERMES_HOME"]) / "transport-invocations.jsonl"
    with output.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "request_id": request.request_id,
            "digest": request.digest,
            "command": request.command,
            "surface": request.surface,
            "timeout_seconds": request.timeout_seconds,
        }) + "\\n")
    return request.respond("once")


def register(ctx):
    ctx.register_approval_transport("fixture", present)
"""
    )
    home.mkdir(exist_ok=True)
    (home / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "plugins": {"enabled": ["fixture-approval"]},
                "approvals": {"mode": "manual", "timeout": 2},
                "security": {
                    "approval": {"transport": "fixture"},
                },
            }
        )
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    monkeypatch.delenv("HERMES_GATEWAY_SESSION", raising=False)
    monkeypatch.setattr(approval, "_YOLO_MODE_FROZEN", False)
    manager = PluginManager()
    monkeypatch.setattr(plugins_module, "_plugin_manager", manager)
    token = approval_context.set_hermes_interactive_context(True)
    approval.clear_session("local")
    approval._permanent_approved.clear()
    try:
        routed = approval.check_all_command_guards(
            "rm -rf /tmp/hermes-approval-transport-fixture", "local"
        )
        manager.discover_and_load(force=True)
        reloaded = approval.check_all_command_guards(
            "rm -rf /tmp/hermes-approval-transport-fixture-reloaded", "local"
        )
        gateway_token = approval_context.set_hermes_interactive_context(False)
        monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
        try:
            gateway_routed = approval.check_all_command_guards(
                "rm -rf /tmp/hermes-approval-transport-fixture-gateway", "local"
            )
        finally:
            approval_context.reset_hermes_interactive_context(gateway_token)
        hardline = approval.check_all_command_guards("rm -rf /", "local")
    finally:
        approval_context.reset_hermes_interactive_context(token)

    records = [
        json.loads(line)
        for line in (home / "transport-invocations.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert routed["approved"] is True
    assert reloaded["approved"] is True
    assert gateway_routed["approved"] is True
    assert records[0]["request_id"]
    assert records[0]["digest"]
    assert records[0]["surface"] == "cli"
    assert records[0]["timeout_seconds"] == 2
    assert records[2]["surface"] == "gateway"
    assert hardline["approved"] is False
    assert len(records) == 3


def test_hardline_blocks_before_selected_transport(monkeypatch):
    from approval import gate as approval
    from approval.detection import patterns as approval_detection

    manager = PluginManager()
    calls = []
    _context(manager).register_approval_transport(
        "phone", lambda request: calls.append(request) or request.respond("once")
    )
    _configure_manual_guard(monkeypatch, approval, manager)
    monkeypatch.setattr(
        approval,
        "detect_hardline_command",
        lambda command: (True, "recursive delete of root filesystem"),
    )
    monkeypatch.setattr(
        approval_detection,
        "detect_hardline_command",
        lambda command: (True, "recursive delete of root filesystem"),
    )

    result = approval.check_all_command_guards("rm -rf /", "local")

    assert result["approved"] is False
    assert calls == []


def _configure_action_gate(monkeypatch, approval_module, manager, *, surface="gateway", fallback=None):
    """Configure manual-mode presence for ``_run_approval_gate`` / ``_ACTION_GATE``."""
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
    monkeypatch.setattr(approval_module, "_YOLO_MODE_FROZEN", False)
    monkeypatch.setattr(approval_module, "is_current_session_yolo_enabled", lambda: False)
    monkeypatch.setattr(approval_module, "_is_cron_approval_context", lambda: False)
    monkeypatch.setattr(approval_context, "_is_cron_approval_context", lambda: False)
    monkeypatch.setattr(approval_module, "_is_single_query_approval_context", lambda: False)
    monkeypatch.setattr(approval_context, "_is_single_query_approval_context", lambda: False)
    monkeypatch.setattr(approval_module, "_is_unattended_platform_approval_context", lambda: False)
    monkeypatch.setattr(approval_context, "_is_unattended_platform_approval_context", lambda: False)
    is_cli = surface == "cli"
    is_gateway = surface == "gateway"
    monkeypatch.setattr(approval_module, "_is_interactive_cli", lambda: is_cli)
    monkeypatch.setattr(approval_module, "_is_gateway_approval_context", lambda: is_gateway)
    monkeypatch.setattr(approval_context, "_is_gateway_approval_context", lambda: is_gateway)
    monkeypatch.delenv("HERMES_EXEC_ASK", raising=False)
    monkeypatch.setattr(
        approval_module, "get_current_session_key", lambda *args, **kwargs: "action-session"
    )
    monkeypatch.setattr(
        approval_context, "get_current_session_key", lambda *args, **kwargs: "action-session"
    )
    monkeypatch.setattr(approval_module, "_gateway_notify_cbs", {})
    monkeypatch.setattr(approval_prompt, "get_plugin_manager", lambda: manager)
    monkeypatch.setattr(approval_context, "_get_approval_transport_config", lambda: ("phone", fallback))
    approval_module.clear_session("action-session")
    approval_module._reset_denials("action-session")
    with approval_module._lock:
        approval_module._permanent_approved.discard("plugin_rule:send_message")


@pytest.mark.parametrize("surface", ["cli", "gateway"])
@pytest.mark.parametrize("choice", ["once", "session", "always"])
def test_action_gate_routes_through_selected_transport_and_persists_scopes(
    monkeypatch, surface, choice
):
    from approval import gate as approval

    manager = PluginManager()
    seen = []
    _context(manager).register_approval_transport(
        "phone", lambda request: seen.append(request) or request.respond(choice)
    )
    _configure_action_gate(monkeypatch, approval, manager, surface=surface)
    saved = []
    monkeypatch.setattr(approval, "save_permanent_allowlist", lambda patterns: saved.append(set(patterns)))

    def builtin(*args, **kwargs):
        raise AssertionError("builtin prompt must not materialize when transport is selected")

    result = approval.request_tool_approval(
        "send_message", "send external reply", rule_key="send_message", approval_callback=builtin
    )

    assert result == {"approved": True, "message": None}
    assert len(seen) == 1
    assert seen[0].pattern_key == "plugin_rule:send_message"
    assert seen[0].pattern_keys == ("plugin_rule:send_message",)
    assert seen[0].surface == surface
    assert seen[0].allowed_choices == ("once", "session", "always", "deny")
    if choice == "once":
        assert not approval.is_approved("action-session", "plugin_rule:send_message")
        assert saved == []
    elif choice == "session":
        assert approval.is_approved("action-session", "plugin_rule:send_message")
        assert not approval._is_permanently_approved("plugin_rule:send_message")
        assert saved == []
    else:
        assert approval.is_approved("action-session", "plugin_rule:send_message")
        assert approval._is_permanently_approved("plugin_rule:send_message")
        assert saved


def test_action_gate_transport_deny_reports_action_message_without_advancing_breaker(monkeypatch):
    from approval import gate as approval

    manager = PluginManager()
    _context(manager).register_approval_transport("phone", lambda request: request.respond("deny"))
    _configure_action_gate(monkeypatch, approval, manager, surface="gateway")

    result = approval.request_tool_approval("send_message", "needs review", rule_key="send_message")

    assert result["approved"] is False
    assert result["outcome"] == "denied"
    assert result["user_consent"] is False
    assert "denied this action through the selected approval transport" in result["message"]
    assert "action" in result["user_summary"].lower()
    assert "CIRCUIT BREAKER" not in result["message"]
    assert approval._denial_tally.get("action-session", 0) == 0


@pytest.mark.parametrize(
    ("mode", "expected_outcome"),
    [
        ("error", "transport_error"),
        ("timeout", "transport_timeout"),
        ("unavailable", "transport_unavailable"),
    ],
)
def test_action_gate_transport_failure_fails_closed_without_fallback(
    monkeypatch, mode, expected_outcome
):
    from approval import gate as approval

    manager = PluginManager()
    release = threading.Event()
    if mode == "error":
        _context(manager).register_approval_transport(
            "phone", lambda _req: (_ for _ in ()).throw(RuntimeError("offline"))
        )
    elif mode == "timeout":
        _context(manager).register_approval_transport("phone", lambda _req: release.wait())
    _configure_action_gate(monkeypatch, approval, manager, surface="cli", fallback=None)
    monkeypatch.setattr(approval_context, "_get_approval_timeout", lambda: 0.02)
    builtin_calls = []

    try:
        result = approval.request_tool_approval(
            "send_message",
            "needs review",
            rule_key="send_message",
            approval_callback=lambda *a, **k: builtin_calls.append(1) or "once",
        )
    finally:
        release.set()

    assert result["approved"] is False
    assert result["outcome"] == expected_outcome
    assert result["user_consent"] is False
    assert "Do NOT retry this action" in result["message"]
    assert "action" in result["user_summary"].lower()
    assert builtin_calls == []


def test_action_gate_transport_failure_uses_explicit_builtin_fallback(monkeypatch):
    from approval import gate as approval

    manager = PluginManager()
    _context(manager).register_approval_transport(
        "phone", lambda _req: (_ for _ in ()).throw(RuntimeError("offline"))
    )
    _configure_action_gate(monkeypatch, approval, manager, surface="cli", fallback="builtin")
    builtin_calls = []

    result = approval.request_tool_approval(
        "send_message",
        "needs review",
        rule_key="send_message",
        approval_callback=lambda *a, **k: builtin_calls.append(1) or "once",
    )

    assert result["approved"] is True
    assert builtin_calls == [1]


def test_action_gate_builtin_default_falls_through_unchanged(monkeypatch):
    from approval import gate as approval

    manager = PluginManager()
    transport_calls = []
    _context(manager).register_approval_transport(
        "phone", lambda req: transport_calls.append(req) or req.respond("once")
    )
    _configure_action_gate(monkeypatch, approval, manager, surface="cli")
    monkeypatch.setattr(approval_context, "_get_approval_transport_config", lambda: ("builtin", None))
    builtin_calls = []

    result = approval.request_tool_approval(
        "send_message",
        "needs review",
        rule_key="send_message",
        approval_callback=lambda *a, **k: builtin_calls.append(1) or "once",
    )

    assert result["approved"] is True
    assert transport_calls == []
    assert builtin_calls == [1]


def test_action_gate_manual_only_and_scan_incomplete_stay_one_shot_over_transport(monkeypatch):
    from approval import gate as approval
    from approval.detection.patterns import _SCAN_INCOMPLETE_DESCRIPTION, SMART_MANUAL_ONLY_DESCRIPTIONS

    manual_key = next(iter(SMART_MANUAL_ONLY_DESCRIPTIONS))
    for finding_key in (manual_key, _SCAN_INCOMPLETE_DESCRIPTION):
        manager = PluginManager()
        seen = []
        _context(manager).register_approval_transport(
            "phone", lambda req, seen=seen: seen.append(req) or req.respond("session")
        )
        _configure_action_gate(monkeypatch, approval, manager, surface="cli")
        monkeypatch.setattr(approval, "detect_hardline_command", lambda _cmd: (False, ""))
        monkeypatch.setattr(approval, "_match_user_deny_rule", lambda _cmd: None)
        monkeypatch.setattr(approval, "_command_matches_permanent_allowlist", lambda _cmd: False)
        monkeypatch.setattr(approval, "hardline_scan_incomplete", lambda _cmd: finding_key == _SCAN_INCOMPLETE_DESCRIPTION)
        monkeypatch.setattr(
            approval, "detect_dangerous_command", lambda _cmd, k=finding_key: (True, k, k)
        )

        # Returning wider scope ("session") must be rejected by the host validator.
        rejected = approval.check_dangerous_command("osascript -e 'quit'", "local")
        assert rejected["approved"] is False
        assert rejected["outcome"] == "transport_invalid"
        assert seen[-1].allowed_choices == ("once", "deny")

        # Exact "once" approves without persisting to session or permanent stores.
        manager2 = PluginManager()
        _context(manager2).register_approval_transport("phone", lambda req: req.respond("once"))
        monkeypatch.setattr(approval_prompt, "get_plugin_manager", lambda m=manager2: m)
        approved = approval.check_dangerous_command("osascript -e 'quit'", "local")
        assert approved["approved"] is True
        assert not approval.is_approved("action-session", finding_key)


def test_action_gate_detached_fork_blocks_before_selected_transport(monkeypatch):
    from agent.turn_facade import bind_detached_fork_origin
    from approval import gate as approval

    manager = PluginManager()
    calls = []
    _context(manager).register_approval_transport(
        "phone", lambda req: calls.append(req) or req.respond("once")
    )
    _configure_action_gate(monkeypatch, approval, manager, surface="gateway")

    with bind_detached_fork_origin("plugin_fork:sidecheck"):
        result = approval.request_tool_approval("send_message", "needs review", rule_key="send_message")

    assert result["approved"] is False
    assert "background task cannot ask the user" in result["message"]
    assert calls == []


@pytest.mark.parametrize(
    ("context_kind", "env", "expected_fragment"),
    [
        ("cron", {"HERMES_CRON_SESSION": "1"}, "cron"),
        ("single_query", {"HERMES_SINGLE_QUERY_SESSION": "1", "HERMES_INTERACTIVE": "1"}, "single-query"),
        ("unattended", {"HERMES_SESSION_PLATFORM": "webhook", "HERMES_EXEC_ASK": "1"}, "unattended platform"),
        ("no_human", {}, "no interactive user or gateway"),
    ],
)
def test_action_gate_unattended_and_no_human_block_before_selected_transport(
    monkeypatch, context_kind, env, expected_fragment
):
    from approval import gate as approval

    manager = PluginManager()
    calls = []
    _context(manager).register_approval_transport(
        "phone", lambda req: calls.append(req) or req.respond("once")
    )
    for var in (
        "HERMES_CRON_SESSION", "HERMES_SINGLE_QUERY_SESSION", "HERMES_INTERACTIVE",
        "HERMES_GATEWAY_SESSION", "HERMES_SESSION_PLATFORM", "HERMES_EXEC_ASK", "HERMES_YOLO_MODE",
    ):
        monkeypatch.delenv(var, raising=False)
    for var, value in env.items():
        monkeypatch.setenv(var, value)
    monkeypatch.setattr(approval, "_YOLO_MODE_FROZEN", False)
    monkeypatch.setattr(approval, "is_current_session_yolo_enabled", lambda: False)
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
    for getter in ("_get_cron_approval_mode", "_get_single_query_approval_mode", "_get_unattended_approval_mode"):
        monkeypatch.setattr(approval_context, getter, lambda: "deny")
    monkeypatch.setattr(approval_prompt, "get_plugin_manager", lambda: manager)
    monkeypatch.setattr(approval_context, "_get_approval_transport_config", lambda: ("phone", None))
    monkeypatch.setattr(approval, "get_current_session_key", lambda *a, **k: f"unattended-{context_kind}")
    monkeypatch.setattr(approval_context, "get_current_session_key", lambda *a, **k: f"unattended-{context_kind}")
    monkeypatch.setattr("tools.terminal_tool._get_approval_callback", lambda: None, raising=False)
    approval.clear_session(f"unattended-{context_kind}")

    result = approval.request_tool_approval("send_message", "needs review", rule_key="send_message")

    assert result["approved"] is False
    assert expected_fragment in result["message"].lower()
    assert calls == []


def test_action_gate_e2e_temp_home_routes_all_callers_through_selected_transport(
    tmp_path, monkeypatch
):
    """Real plugin discovery + config.yaml + all _run_approval_gate callers against temp HERMES_HOME."""
    import hermes_cli.plugins as plugins_module
    from approval import gate as approval
    from tools.computer_use import tool as cua_tool
    from tools.file_tools_write_guards import _check_approval_required_write

    home = tmp_path / "hermes-home"
    plugin_dir = home / "plugins" / "fixture-action-transport"
    bundled = tmp_path / "empty-bundled"
    plugin_dir.mkdir(parents=True)
    bundled.mkdir()
    (plugin_dir / "plugin.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "fixture-action-transport",
                "version": "1.0.0",
                "description": "action gate transport fixture",
            }
        )
    )
    (plugin_dir / "__init__.py").write_text(
        """import json
import os
from pathlib import Path


def _home():
    return Path(os.environ["HERMES_HOME"])


def pre_tool_call(tool_name, **kwargs):
    if tool_name == "fixture_gated_tool":
        return {"action": "approve", "message": "fixture_gated_tool needs review", "rule_key": "fixture-rule"}
    return None


def present(request):
    with (_home() / "action-transport.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "pattern_key": request.pattern_key,
            "surface": request.surface,
            "allowed_choices": list(request.allowed_choices),
        }) + "\\n")
    choice = (_home() / "transport-choice").read_text(encoding="utf-8").strip()
    return request.respond(choice)


def register(ctx):
    ctx.register_hook("pre_tool_call", pre_tool_call)
    ctx.register_approval_transport("fixture", present)
"""
    )
    (home / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "plugins": {"enabled": ["fixture-action-transport"]},
                "approvals": {"mode": "manual", "timeout": 2},
                "security": {"approval": {"transport": "fixture"}},
            }
        )
    )
    (home / "transport-choice").write_text("once", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    monkeypatch.delenv("HERMES_GATEWAY_SESSION", raising=False)
    monkeypatch.delenv("HERMES_CRON_SESSION", raising=False)
    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)
    monkeypatch.delenv("HERMES_SESSION_PLATFORM", raising=False)
    monkeypatch.delenv("HERMES_EXEC_ASK", raising=False)
    monkeypatch.setattr(approval, "_YOLO_MODE_FROZEN", False)
    manager = PluginManager()
    monkeypatch.setattr(plugins_module, "_plugin_manager", manager)
    manager.discover_and_load(force=True)
    approval.clear_session("local")
    approval._permanent_approved.clear()

    def _fail_builtin(*_a, **_k):
        raise AssertionError("builtin prompt must not materialize")

    monkeypatch.setattr(approval, "prompt_dangerous_approval", _fail_builtin)
    monkeypatch.setattr(approval_prompt, "prompt_dangerous_approval", _fail_builtin)
    token = approval_context.set_hermes_interactive_context(True)
    try:
        # 1. Plugin pre_tool_call escalation on CLI surface
        assert plugins_module.resolve_pre_tool_block("fixture_gated_tool", {}) is None
        # 2. Protected SSH config write via _check_approval_required_write
        ssh_cfg = tmp_path / ".ssh" / "config"
        ssh_cfg.parent.mkdir(parents=True, exist_ok=True)
        assert _check_approval_required_write([str(ssh_cfg)]) is None
        # 3. computer_use action gate
        assert cua_tool._request_approval("click", {"coordinate": [10, 20]}) is None
        # 4. check_dangerous_command
        assert approval.check_dangerous_command("rm -rf /tmp/action-e2e-dir", "local")["approved"] is True
        # 5. Transport deny on gateway surface returns refusal to model
        (home / "transport-choice").write_text("deny", encoding="utf-8")
        gw_token = approval_context.set_hermes_interactive_context(False)
        monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
        try:
            blocked = plugins_module.resolve_pre_tool_block("fixture_gated_tool", {})
        finally:
            approval_context.reset_hermes_interactive_context(gw_token)
    finally:
        approval_context.reset_hermes_interactive_context(token)

    assert blocked is not None
    assert "denied this action through the selected approval transport" in blocked
    records = [
        json.loads(line)
        for line in (home / "action-transport.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [r["pattern_key"] for r in records] == [
        "plugin_rule:fixture-rule",
        "ssh_config_write",
        "cua:click:background",
        "recursive delete",
        "plugin_rule:fixture-rule",
    ]
    assert [r["surface"] for r in records] == ["cli", "cli", "cli", "cli", "gateway"]
