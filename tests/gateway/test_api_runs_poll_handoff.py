"""Poll the final response and terminal flags of a turn that did not finish."""

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gateway.platforms import api_server_runs
from gateway.session_authority import admission_row
from gateway.session_persistence import authority_persistence
from gateway.session_results import finish_result


@pytest.mark.asyncio
@pytest.mark.parametrize('flags, status', [
    ({'turn_exit_reason': 'max_iterations_reached(8/8)'}, 'failed'),
    ({'interrupted': True, 'turn_exit_reason': 'interrupted_by_user'}, 'cancelled'),
    ({'failed': True, 'error': 'HTTP 401', 'turn_exit_reason': 'provider_error'}, 'failed'),
])
async def test_polling_reports_how_an_unfinished_turn_ended(api, owner, monkeypatch, flags, status):
    async def no_execution(*args, **kwargs):
        pass

    monkeypatch.setattr(api_server_runs, '_execute_run', no_execution)
    app = web.Application()
    app.router.add_post('/v1/runs', api._handle_runs)
    app.router.add_get('/v1/runs/{run_id}', api._handle_get_run)
    async with TestClient(TestServer(app)) as client:
        accepted = await client.post('/v1/runs', json={'input': 'Summarize the finished work'})
        assert accepted.status == 202, await accepted.text()
        run_id = (await accepted.json())['run_id']
        url = f'/v1/runs/{run_id}'
        queued = await (await client.get(url)).json()
        row = admission_row(owner.persistence.admissions.claim(epoch=owner.epoch, session_id=queued['session_id']))
        handoff = {
            'final_response': 'Completed the first part of the task.',
            'completed': False,
            'partial': False,
            'interrupted': False,
            **flags,
        }
        finish_result(authority_persistence(owner), epoch=owner.epoch, row=row, outcome='completed',
                      response=handoff['final_response'], result={'result': handoff, 'usage': {}})
        response = await client.get(url)
        assert response.status == 200, await response.text()
        polled = await response.json()

    assert polled['status'] == status
    assert polled['output'] == handoff['final_response']
    assert polled['completed'] is False
    assert polled['partial'] is False
    assert polled['interrupted'] is flags.get('interrupted', False)
    assert polled['turn_exit_reason'] == handoff['turn_exit_reason']
