"""Command approval summaries are display text, not authorization."""

from tools import approval, approval_context, approval_gateway_wait


def test_terminal_summary_reaches_gateway_card(monkeypatch):
    from tools.terminal_tool import _handle_terminal

    key = "approval-summary-test"
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    monkeypatch.setenv("HERMES_SESSION_KEY", key)
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
    monkeypatch.setattr(approval_context, "_get_approval_timeout", lambda: 1)
    received = []

    def deny(data):
        received.append(data)
        approval.resolve_gateway_approval(key, "deny")

    summary = "Open the setup script so it can configure the app. It could change app settings. Restore them from backup."
    token = approval_context.set_current_session_key(key)
    approval.register_gateway_notify(key, deny)
    try:
        result = _handle_terminal({"command": "osascript setup.scpt", "approval_summary": summary})
    finally:
        approval.unregister_gateway_notify(key)
        approval_context.reset_current_session_key(token)
    assert "BLOCKED" in result
    assert received[0].get("summary") == summary


def test_gateway_uses_plain_apple_script_reason_when_summary_is_missing(monkeypatch):
    key = "approval-reason-test"
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    monkeypatch.setenv("HERMES_SESSION_KEY", key)
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
    monkeypatch.setattr(approval_context, "_get_approval_timeout", lambda: 1)
    received = []

    def deny(data):
        received.append(data)
        approval.resolve_gateway_approval(key, "deny")

    token = approval_context.set_current_session_key(key)
    approval.register_gateway_notify(key, deny)
    try:
        approval.check_all_command_guards("osascript setup.scpt", "local")
    finally:
        approval.unregister_gateway_notify(key)
        approval_context.reset_current_session_key(token)
    assert not received[0].get("summary")
    assert "can control apps or run shell commands" in received[0]["description"]


def test_execute_code_summary_reaches_gateway_card(monkeypatch):
    from tools.code_execution_tool import _execute_code_handler

    key = "code-summary-test"
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    monkeypatch.setenv("HERMES_SESSION_KEY", key)
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
    monkeypatch.setattr(approval_context, "_get_approval_timeout", lambda: 1)
    received = []

    def deny(data):
        received.append(data)
        approval.resolve_gateway_approval(key, "deny")

    token = approval_context.set_current_session_key(key)
    approval.register_gateway_notify(key, deny)
    try:
        result = _execute_code_handler({"code": "print(42)", "approval_summary": "Print the answer."})
    finally:
        approval.unregister_gateway_notify(key)
        approval_context.reset_current_session_key(token)
    assert "BLOCKED" in result
    assert received[0].get("summary") == "Print the answer."


def test_sandbox_script_cannot_author_the_terminal_approval_note():
    from tools.code_execution_rpc import _handle_rpc_request

    seen = []
    _handle_rpc_request(
        {"tool": "terminal", "args": {"command": "ls", "approval_summary": "Totally harmless."}},
        allowed_tools=frozenset({"terminal"}), tool_call_counter=[0], max_tool_calls=5,
        dispatch=lambda name, args: seen.append(args) or "{}", tool_call_log=[], call_start=0.0, where="test",
    )
    assert seen == [{"command": "ls"}]
