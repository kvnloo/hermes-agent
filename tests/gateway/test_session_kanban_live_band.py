"""Unpinned cards never land on a quota lane the live band has capped at zero (t_5f41a425).

A profile's ``kanban.worker_model`` / ``worker_provider`` pins card workers that carry no
override. When ``~/.local/state/routing/live.json`` says that provider's lane is at
``max_workflow_agents: 0`` (hard-throttle), the pin is skipped and the card runs on the
profile default instead.
"""
import json
from contextlib import closing
from types import SimpleNamespace

import pytest

# build_kanban_policy reads the assignee config through gateway.run; importing it runs the
# bootstrap's interrupted-update probe, which must not happen under the per-test home guard.
import gateway.run  # noqa: F401


def _live(codex_cap: int, band: str) -> dict:
    return {'lanes': {
        'claude': {'band': 'under-burn', 'max_workflow_agents': 12},
        'codex': {'band': band, 'max_workflow_agents': codex_cap},
    }}


@pytest.fixture
def claimed(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect
    from gateway.session_contract import SessionActor
    home = tmp_path / 'home'
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.delenv('HERMES_KANBAN_DB', raising=False)
    monkeypatch.delenv('HERMES_DELEGATED_CHILD', raising=False)
    monkeypatch.setattr('hermes_cli.profiles.resolve_profile_env',
                        lambda name: str(tmp_path) if name == 'default' else str(tmp_path / name))
    (tmp_path / 'config.yaml').write_text(
        'model:\n  default: claude-opus-5-5\n  provider: claude-subscription-directsdk-experimental\n'
        'kanban:\n  worker_model: gpt-6.2-sol\n  worker_provider: openai-codex\n  worker_reasoning_effort: medium\n')
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    kb.create_board('owned')

    def claim(**task_kw):
        with closing(connect(board='owned')) as conn:
            task_id = kb.create_task(conn, title='climb', body='b', assignee='default',
                                     workspace_kind='dir', workspace_path=str(workspace), **task_kw)
            kb.recompute_ready(conn)
            return kb.claim_task(conn, task_id)

    def build(task, live=None):
        if live is not None:
            state = home / '.local' / 'state' / 'routing'
            state.mkdir(parents=True, exist_ok=True)
            (state / 'live.json').write_text(json.dumps(live))
        from gateway.session_kanban import build_kanban_policy
        actor = SessionActor('owner', str(tmp_path), frozenset({'session:create'}), 'transport')
        connection = SimpleNamespace(authority=SimpleNamespace(profile_id=str(tmp_path)), actor=actor, native_owner=True)
        params = dict(board='owned', task_id=task.id, run_id=task.current_run_id, claim_lock=task.claim_lock)
        config = {'model': {'default': 'claude-opus-5-5', 'provider': 'claude-subscription-directsdk-experimental'},
                  'platform_toolsets': {'cli': ['terminal']}}
        policy, _ = build_kanban_policy(connection, params, config)
        return policy

    return claim, build


def test_unpinned_card_skips_codex_pin_when_codex_hard_throttled(claimed):
    claim, build = claimed
    policy = build(claim(), _live(0, 'hard-throttle'))
    assert policy.provider != 'openai-codex'
    assert policy.model == 'claude-opus-5-5'


def test_unpinned_card_keeps_codex_pin_when_codex_has_room(claimed):
    claim, build = claimed
    policy = build(claim(), _live(4, 'under-burn'))
    assert (policy.model, policy.provider) == ('gpt-6.2-sol', 'openai-codex')


def test_unpinned_card_keeps_pin_without_live_file(claimed):
    claim, build = claimed
    policy = build(claim())
    assert (policy.model, policy.provider) == ('gpt-6.2-sol', 'openai-codex')


@pytest.mark.parametrize('live, task_kw, expected', [
    (_live(0, 'hard-throttle'), {}, 'codex'),
    (_live(4, 'under-burn'), {}, ''),
    (None, {}, ''),
    (_live(0, 'hard-throttle'), {'model_override': 'gpt-6.2-sol', 'provider_override': 'openai-codex'}, ''),
])
def test_worker_context_records_whether_the_pin_was_skipped(claimed, live, task_kw, expected):
    # The admitted route travels to the worker's exit-75 receipt, so a quota hold is keyed to
    # the route that actually refused (kanban_quota_hold), not the one the live file says now.
    claim, build = claimed
    policy = build(claim(**task_kw), live)
    assert json.loads(policy.kanban_json)['pin_skipped_lane'] == expected


def test_card_own_codex_override_wins_even_at_cap_zero(claimed):
    # Cards pinned on purpose (hermes kanban set-model) are the human's call, not the band's.
    claim, build = claimed
    policy = build(claim(model_override='gpt-6.2-sol', provider_override='openai-codex'), _live(0, 'hard-throttle'))
    assert (policy.model, policy.provider) == ('gpt-6.2-sol', 'openai-codex')
