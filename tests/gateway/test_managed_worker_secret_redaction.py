"""A managed worker scrubs tool output against its owner's exact-value secret-source registry.

The worker resolves no secret source itself (``load_hermes_dotenv`` / ``hydrate_profile_secret_sources``
return early under a bound worker config), so before this fix a value applied by a ``secrets.command``
source reached the worker's environment but never its redactor: ``cat`` of the file the helper reads
printed the raw value in a kanban worker's terminal and execute_code results.
"""
import json
import os
import stat
from types import SimpleNamespace

import pytest

CANARY = "zz-canary-value-7Qm2v9"


@pytest.fixture(autouse=True)
def _clean_registries():
    from agent import redact_secret_sources
    from agent.secret_sources import registry
    from hermes_cli import env_loader
    registry._reset_registry_for_tests()
    env_loader.reset_secret_source_cache()
    redact_secret_sources._VALUES_BY_HOME.clear()
    yield
    registry._reset_registry_for_tests()
    env_loader.reset_secret_source_cache()
    redact_secret_sources._VALUES_BY_HOME.clear()


def _home_with_command_source(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    helper = tmp_path / "helper.sh"
    helper.write_text(f"#!/bin/sh\nprintf 'EXAMPLE_SERVICE_TOKEN={CANARY}\\n'\n", encoding="utf-8")
    helper.chmod(helper.stat().st_mode | stat.S_IXUSR)
    (home / "config.yaml").write_text(
        f"secrets:\n  command:\n    enabled: true\n    command: {helper}\n", encoding="utf-8")
    return home


def _bootstrap(home):
    from gateway import session_managed_worker as smw
    from gateway.session_local import _bypass_policy
    policy = _bypass_policy({'cwd': str(home), 'model': 'safe-fixture', 'provider': 'custom',
                             'base_url': 'http://127.0.0.1:9/v1', 'ignore_user_config': True}, private_secrets={})
    live = SimpleNamespace(source=SimpleNamespace(user_id='u', chat_id='c'), route='route')
    authority = SimpleNamespace(sessions={'sid': live}, runner=None, profile_id=str(home))
    scope = {'profile_id': str(home), 'session_id': 'sid', 'execution_id': 'x', 'generation': 1,
             'pid': os.getpid(), 'birth': 0, 'secret': 's', 'epoch': 1}
    return smw._bootstrap(authority, SimpleNamespace(session_id='sid'), {'payload': {'text': 'hi'}}, policy, scope)


def test_worker_adopts_the_owners_secret_source_values(tmp_path, monkeypatch):
    from agent import managed_worker as worker
    from agent import redact_secret_sources
    from agent.redact_secret_sources import REDACTED_SECRET_SOURCE_VALUE

    home = _home_with_command_source(tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr('gateway.session_policy.launch_key', lambda authority, policy: None)
    # The owner builds the frame; the worker receives it over the bootstrap pipe as JSON.
    wire = worker.validate_bootstrap(json.loads(json.dumps(_bootstrap(home))))

    # The worker process starts with an empty registry and resolves no secret source itself.
    # Run its real start-up until it binds the turn scope, just before the owner RPC.
    redact_secret_sources._VALUES_BY_HOME.clear()

    class _StopBeforeTurn(Exception):
        pass

    def _stop(*args, **kwargs):
        raise _StopBeforeTurn

    monkeypatch.setattr(worker, 'bind_worker_policy', lambda frame: None)
    monkeypatch.setattr('hermes_scope.push_state', _stop)
    with pytest.raises(_StopBeforeTurn):
        worker.execute(wire, SimpleNamespace(send=lambda kind, **payload: None))

    scrubbed = redact_secret_sources.redact_secret_source_values(f"token: {CANARY}\n")
    assert CANARY not in scrubbed and REDACTED_SECRET_SOURCE_VALUE in scrubbed


def test_bootstrap_without_sources_carries_no_redaction_field(tmp_path, monkeypatch):
    from agent.managed_worker import validate_bootstrap

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr('gateway.session_policy.launch_key', lambda authority, policy: None)
    wire = json.loads(json.dumps(_bootstrap(home)))
    assert 'redact_v1' not in wire
    assert validate_bootstrap(wire) is wire
    for bad in ('value', [1], [''], {'K': 'v'}):
        with pytest.raises(ValueError):
            validate_bootstrap({**wire, 'redact_v1': bad})
