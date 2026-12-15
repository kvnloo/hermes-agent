"""Forced skills are checked in the worker's profile before a worker starts."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing
from hermes_cli.kanban_db_dispatch import dispatch_once


@pytest.fixture
def seat(tmp_path, monkeypatch):
    root = tmp_path / '.hermes'
    creator = root / 'profiles' / 'creator'
    worker = root / 'profiles' / 'worker'
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setenv('HERMES_HOME', str(creator))
    for home, name in [(creator, 'creator-only'), (worker, 'worker-skill')]:
        skill = home / 'skills' / 'devops' / name
        skill.mkdir(parents=True)
        (home / 'config.yaml').write_text('{}\n', encoding='utf-8')
        (skill / 'SKILL.md').write_text(
            f'---\nname: {name}\ndescription: Test skill\n---\nInstructions.\n',
            encoding='utf-8',
        )
    return worker


def test_cli_refuses_unavailable_skill(seat):
    result = subprocess.run(
        [sys.executable, '-m', 'hermes_cli.main', 'kanban', 'create', 'probe',
         '--assignee', 'worker', '--skill', 'creator-only'],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode != 0, result.stdout
    assert 'creator-only' in result.stderr and 'worker-skill' in result.stderr
    assert 'Traceback' not in result.stderr
    with connect_closing() as conn:
        assert not kb.list_tasks(conn)


def test_create_rejects_mixed_pins_atomically(seat):
    with connect_closing() as conn:
        with pytest.raises(ValueError) as exc:
            kb.create_task(conn, title='rejected', assignee='worker',
                           skills=['worker-skill', 'creator-only', 'typo'])
        assert not kb.list_tasks(conn)
        message = str(exc.value)
        for text in ('worker', 'creator-only', 'typo', 'Available', 'worker-skill'):
            assert text in message
        task_id = kb.create_task(conn, title='accepted', assignee='worker',
                                 skills=['worker-skill'])
        assert kb.get_task(conn, task_id).skills == ['worker-skill']


def test_queued_card_blocks_once_without_spawning(seat):
    with connect_closing() as conn:
        task_id = kb.create_task(conn, title='old card', assignee='worker')
        conn.execute('UPDATE tasks SET skills = ? WHERE id = ?',
                     (json.dumps(['creator-only']), task_id))
        conn.commit()
    spawned = []
    with connect_closing() as conn:
        for _ in range(3):
            dispatch_once(conn, spawn_fn=lambda task, workspace: spawned.append(task.id),
                          failure_limit=3)
    assert spawned == []
    with connect_closing() as conn:
        card = kb.get_task(conn, task_id)
        assert (card.status, card.block_kind) == ('blocked', 'needs_input')
        events = kb.list_events(conn, task_id)
        blocks = [event for event in events if event.kind == 'blocked']
        assert len(blocks) == 1
        assert 'creator-only' in blocks[0].payload['reason']
        assert 'worker-skill' in blocks[0].payload['reason']
        assert not {'spawn_failed', 'gave_up', 'spawned'} & {event.kind for event in events}
