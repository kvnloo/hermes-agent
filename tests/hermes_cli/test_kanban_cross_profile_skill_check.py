"""Cross-profile forced-skill preflight reads the assignee's config, not the worker's frozen snapshot."""

import json
import os
import threading
from pathlib import Path

import pytest

from agent import safe_worker_policy as swp
from hermes_cli.kanban_db_skills import forced_skill_error


@pytest.fixture
def frozen_creator(tmp_path, monkeypatch):
    """A managed worker whose frozen config (the creator's) disables ``dream-loop``; the
    assignee profile ``director`` has it enabled."""
    root = tmp_path / '.hermes'
    creator, director = root / 'profiles' / 'creator', root / 'profiles' / 'director'
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setenv('HERMES_HOME', str(creator))
    for home, disabled in ((creator, ['dream-loop']), (director, [])):
        skill = home / 'skills' / 'devops' / 'dream-loop'
        skill.mkdir(parents=True)
        (skill / 'SKILL.md').write_text(
            '---\nname: dream-loop\ndescription: Test skill\n---\nBody.\n', encoding='utf-8')
        (home / 'config.yaml').write_text(
            'skills:\n  disabled: ' + json.dumps(disabled) + '\n', encoding='utf-8')
    frozen = {'skills': {'disabled': ['dream-loop']}}
    policy = swp._SafeWorkerPolicy(os.getpid(), False, False, json.dumps(frozen))
    monkeypatch.setattr(swp, '_policy', policy)
    return director


def test_assignee_enabled_skill_passes_under_creator_frozen_snapshot(frozen_creator):
    assert swp.worker_config_snapshot() is not None  # we really are a frozen worker
    assert forced_skill_error('director', ['dream-loop']) is None


def test_assignee_disabled_skill_still_rejected(frozen_creator):
    (frozen_creator / 'config.yaml').write_text(
        'skills:\n  disabled: ["dream-loop"]\n', encoding='utf-8')
    error = forced_skill_error('director', ['dream-loop'])
    assert error and 'dream-loop' in error


def test_bypass_is_scoped_and_thread_local(frozen_creator):
    seen = {}
    gate, done = threading.Event(), threading.Event()

    def other_thread():
        gate.wait(5)
        seen['other'] = swp.worker_config_snapshot()
        done.set()

    t = threading.Thread(target=other_thread)
    t.start()
    with swp._bypass_worker_config_snapshot():
        assert swp.worker_config_snapshot() is None
        gate.set()
        done.wait(5)
    t.join()
    assert seen['other'] is not None  # other threads keep the frozen snapshot
    assert swp.worker_config_snapshot() is not None  # restored after the block
