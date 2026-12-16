import json
import os
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_pr_state as prs
from hermes_cli import profiles

PR = 'https://github.com/example/project/pull/160280'


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(kbd, '_profile_exists_fn', lambda: lambda name: name != 'foreign')
    monkeypatch.setattr(profiles, 'list_profiles', lambda **kw: [
        SimpleNamespace(name=n) for n in ('author', 'login', 'foreign', 'dev', 'reviewer')
    ])
    with kbc.connect() as conn:
        yield conn


def _card(conn, body, **kwargs):
    tid = kb.create_task(conn, title='work', assignee='dev', **kwargs)
    kb.add_comment(conn, tid, author='author', body=body)
    return tid


@pytest.mark.parametrize('state', ['MERGED', 'CLOSED'])
def test_terminal_pr_in_quoted_fixture_does_not_block(board, monkeypatch, state):
    monkeypatch.setattr(kbd, 'resolve_pr', lambda url: (state, None))
    tid = _card(board, '```jsonl\n' + json.dumps({'fixture': {'url': PR}}) + '\n```')
    assert kbd.check_respawn_guard(board, tid) is None
    assert tid in [t for t, *_ in kbd.dispatch_once(board, dry_run=True).spawned]


def test_promoted_after_dependency_finishes_uses_current_pr_state(board, monkeypatch):
    monkeypatch.setattr(kbd, 'resolve_pr', lambda url: ('MERGED', None))
    parent = kb.create_task(board, title='parent', assignee='dev')
    tid = _card(board, PR, parents=[parent])
    task = kb.get_task(board, tid)
    assert task and task.status == 'todo'
    assert kb.complete_task(board, parent, result='dependency finished', force=True)
    assert tid in [t for t, *_ in kbd.dispatch_once(board, dry_run=True).spawned]


def test_open_routes_to_non_author_even_with_terminal_or_unknown_urls(board, monkeypatch):
    values = {PR: ('OPEN', 'login'), PR + '1': ('MERGED', None), PR + '2': (None, None)}
    monkeypatch.setattr(kbd, 'resolve_pr', values.__getitem__)
    tid = _card(board, f'{PR} {PR}1 {PR}2')
    assert kbd.check_respawn_guard(board, tid) == 'pr_review'
    kbd.dispatch_once(board, dry_run=True)
    task = kb.get_task(board, tid)
    assert task and task.status == 'ready'
    result = kbd.dispatch_once(board, spawn_fn=lambda *_: pytest.fail('must not spawn implementer'))
    assert tid not in dict(result.respawn_guarded)
    task = kb.get_task(board, tid)
    assert task and (task.status, task.assignee) == ('review', 'reviewer')
    row = board.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='review_requested'", (tid,)).fetchone()
    assert row is not None
    assert json.loads(row[0])['reviewer'] == 'reviewer'
    assert json.loads(row[0])['implementer'] == 'dev'


def test_lookup_failure_still_guards(board, monkeypatch):
    monkeypatch.setattr(kbd, 'resolve_pr', lambda url: (None, None))
    tid = _card(board, PR)
    assert dict(kbd.dispatch_once(board, dry_run=True).respawn_guarded)[tid] == 'active_pr'


def test_lookup_failure_reused_then_state_refreshed(monkeypatch):
    monkeypatch.setattr(prs, '_cache', {})
    stamp = [1.0]
    calls = []
    monkeypatch.setattr(prs.time, 'monotonic', lambda: stamp[0])
    monkeypatch.setattr(prs, '_resolve_gh', lambda: '/test/bin/gh')

    def run(args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise prs.subprocess.TimeoutExpired(args, kwargs['timeout'])
        return SimpleNamespace(returncode=0, stdout='{"state":"MERGED"}')

    monkeypatch.setattr(prs.subprocess, 'run', run)
    assert prs.resolve_pr(PR) == (None, None)
    stamp[0] += 299
    assert prs.resolve_pr(PR) == (None, None)
    stamp[0] += 1
    assert prs.resolve_pr(PR) == ('MERGED', None)
    assert calls == [['/test/bin/gh', 'pr', 'view', PR, '--json', 'state,author']] * 2


@pytest.mark.platforms('posix')
def test_lookup_uses_system_fallback_when_gateway_path_omits_gh(tmp_path, monkeypatch):
    from tools.environments import local

    homebrew = tmp_path / 'homebrew'
    homebrew.mkdir()
    gh = homebrew / 'gh'
    gh.write_text('#!/bin/sh\nprintf \'%s\\n\' \'{"state":"MERGED"}\'\n')
    gh.chmod(0o755)
    gateway_path = str(tmp_path / 'gateway-bin')
    monkeypatch.setenv('PATH', gateway_path)
    monkeypatch.setattr(local, '_SANE_PATH', str(homebrew))
    monkeypatch.setattr(prs, '_cache', {})
    assert prs.resolve_pr(PR) == ('MERGED', None)
    assert os.environ['PATH'] == gateway_path


@pytest.mark.parametrize('state', ['OPEN', None])
def test_timeout_after_partial_pr_gets_independent_scope_review(board, monkeypatch, state):
    monkeypatch.setattr(kbd, 'resolve_pr', lambda url: (state, 'login'))
    tid = _card(board, f'First deliverable: {PR}. Second is waiting for capacity.')
    with kb.write_txn(board):
        kb._synthesize_ended_run(board, tid, outcome='timed_out', error='Iteration budget exhausted (150/150)')
    kbd.dispatch_once(board, dry_run=True)
    assert kb.get_task(board, tid).status == 'ready'
    kbd.dispatch_once(board, spawn_fn=lambda *_: pytest.fail('duplicate implementation'))
    task = kb.get_task(board, tid)
    assert (task.status, task.assignee) == ('review', 'reviewer')
    row = board.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='review_requested'", (tid,)).fetchone()
    summary = json.loads(row[0])['summary']
    assert 'timed out' in summary and 'deliverables' in summary and PR in summary


def test_no_reviewer_parks_partial_work_and_repeated_unknown_has_one_event(board, monkeypatch):
    monkeypatch.setattr(kbd, 'resolve_pr', lambda url: (None, None))
    monkeypatch.setattr(profiles, 'list_profiles', lambda **kw: [SimpleNamespace(name='dev')])
    tid = _card(board, PR)
    with kb.write_txn(board):
        kb._synthesize_ended_run(board, tid, outcome='timed_out')
    other = _card(board, PR)
    for _ in range(3):
        result = kbd.dispatch_once(board, spawn_fn=lambda *_: pytest.fail('duplicate implementation'))
        assert dict(result.respawn_guarded)[other] == 'active_pr'
    task = kb.get_task(board, tid)
    assert (task.status, task.block_kind) == ('blocked', 'needs_input')
    assert board.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='respawn_guarded'",
                         (other,)).fetchone()[0] == 1
