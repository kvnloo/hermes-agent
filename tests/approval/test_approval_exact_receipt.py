"""An exact grant receipt (Kevin's approval of a printed `Runs: <cmd>`) lifts approvals.deny and the headless
dangerous-command guard for that command only. Everything else keeps denying (t_14895aa0)."""

import importlib.util
import os
from pathlib import Path

import pytest

from approval import context as approval_context
from approval import gate as mod
from approval import receipt

CORE = Path(os.path.expanduser("~/workspace/repos/home/tools/grant_receipt.py"))
pytestmark = pytest.mark.skipif(not CORE.exists(), reason="home grant_receipt.py not on this host")

FORCE = "git push --force origin feature"
RESTART = "hermes gateway restart"
TASK = "t_rcpt0001"


@pytest.fixture
def grants(monkeypatch, tmp_path):
    ledger = tmp_path / "approvals.jsonl"
    monkeypatch.setenv("GRANT_RECEIPT_LEDGER", str(ledger))
    monkeypatch.setenv("GRANT_RECEIPT_CORE", str(CORE))
    monkeypatch.setenv("HERMES_KANBAN_TASK", TASK)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    spec = importlib.util.spec_from_file_location("grant_receipt_test", CORE)
    gr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gr)
    return gr


@pytest.fixture
def deny_force(monkeypatch):
    cfg = {"mode": "manual", "deny": ["*git push --force*"]}
    monkeypatch.setattr(approval_context, "_get_approval_config", lambda: cfg)


def test_force_push_denied_without_receipt(grants, deny_force):
    assert mod._user_deny_block(FORCE)["approved"] is False


def test_exact_receipt_lifts_the_force_push_deny_for_that_command_only(grants, deny_force):
    grants.issue("ok", command=FORCE, task=TASK)
    assert mod._user_deny_block(FORCE) is None
    assert mod._user_deny_block("git push --force origin main")["approved"] is False
    assert mod._user_deny_block("git push --force-with-lease origin feature")["approved"] is False


def test_receipt_for_another_card_does_not_lift(grants, deny_force):
    grants.issue("ok", command=FORCE, task="t_someone_else")
    assert mod._user_deny_block(FORCE)["approved"] is False


def test_card_level_receipt_does_not_lift(grants, deny_force):
    grants.issue("ok", task=TASK)
    assert mod._user_deny_block(FORCE)["approved"] is False


def test_unreadable_receipt_core_fails_closed(grants, deny_force, monkeypatch):
    grants.issue("ok", command=FORCE, task=TASK)
    monkeypatch.setenv("GRANT_RECEIPT_CORE", "/nonexistent/grant_receipt.py")
    assert mod._user_deny_block(FORCE)["approved"] is False


def test_no_card_or_session_means_no_receipt(grants, deny_force, monkeypatch):
    grants.issue("ok", command=FORCE, task=TASK)
    monkeypatch.delenv("HERMES_KANBAN_TASK")
    assert receipt.exact_receipt_covers(FORCE) is False


class _Deny:
    name = "single_query"

    def mode(self):
        return "deny"

    def block_message(self, subject, noun, advice):
        return f"BLOCKED: {subject}"


def test_headless_guard_lifts_the_approved_gateway_restart_only(grants):
    ctx = _Deny()
    assert mod._unattended_deny(RESTART, ctx)["approved"] is False
    grants.issue("ok", command=RESTART, task=TASK)
    assert mod._unattended_deny(RESTART, ctx) is None
    assert mod._unattended_deny("hermes gateway stop", ctx)["approved"] is False
