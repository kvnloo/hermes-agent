"""A compaction turn cancelled mid-build (/stop, /new, shutdown) still closes the agent the worker finishes."""
import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from tests.waiting import async_wait_until


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['hygiene', 'manual'])
async def test_cancelled_compaction_build_closes_the_agent(kind):
    from gateway.run import GatewayRunner

    started, release, built, closed = threading.Event(), threading.Event(), [], []

    class Agent:
        def __init__(self, **kwargs):
            started.set()
            release.wait(5.0)
            built.append(self)

        def close(self):
            closed.append(self)

    runner = object.__new__(GatewayRunner)
    runner._session_db = SimpleNamespace(get_session=AsyncMock(return_value=None))
    with patch('run_agent.AIAgent', Agent):
        if kind == 'hygiene':
            build = runner._hmwa_hygiene_build_agent('fixture-model', {}, SimpleNamespace(session_id='hygiene'))
        else:
            build = runner._build_manual_compression_agent('manual', 'fixture-model', {})
        task = asyncio.create_task(build)
        try:
            await async_wait_until(started.is_set, timeout=10.0, what='the build started')
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
        await async_wait_until(lambda: closed, timeout=10.0, what='the abandoned agent was closed')
    assert closed == built
