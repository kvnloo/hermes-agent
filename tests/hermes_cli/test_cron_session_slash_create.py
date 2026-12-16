"""Slash-command halves of the cron-run create guard (#25752): none of them goes through the CLI's
own ``cronjob()`` call, so each must refuse under the ``HERMES_CRON_SESSION`` marker itself."""

import pytest

from cron import suggestions
from cron.jobs import list_jobs
from hermes_cli import gateway_setting_commands, gateway_side
from hermes_cli.blueprint_cmd import handle_blueprint_command
from hermes_cli.suggestions_cmd import handle_suggestions_command


@pytest.fixture
def cron_run_shell(monkeypatch):
    from gateway.session_context import reset_session_vars

    reset_session_vars()
    monkeypatch.setenv("HERMES_CRON_SESSION", "1")
    yield
    reset_session_vars()


def test_blueprint_and_suggestion_accept_create_nothing(cron_run_shell):
    handle_suggestions_command("catalog")
    pending = suggestions.list_pending()
    assert pending

    assert "loop prevention" in handle_blueprint_command("morning-brief time=08:00").text
    assert "loop prevention" in handle_suggestions_command("accept 1")

    assert list_jobs(include_disabled=True) == []
    assert suggestions.list_pending() == pending


def test_cron_add_is_not_forwarded_to_the_gateway_owner(cron_run_shell, monkeypatch):
    """The owner's environment has no cron marker, so a forwarded create would succeed there."""
    forwarded = []

    class Owner:
        def call(self, _method, **params):
            forwarded.append(params["command"])
            return {"output": ""}

        call_until = None

    class Cli:
        session_id = "s1"

    monkeypatch.setattr(gateway_side, "connection_for", lambda _cli: Owner())

    assert gateway_setting_commands.run(Cli(), "cron", '/cron add "every 1h" ping') is True
    assert forwarded == []
    gateway_setting_commands.run(Cli(), "cron", "/cron list")
    assert forwarded == ["cron list"]
