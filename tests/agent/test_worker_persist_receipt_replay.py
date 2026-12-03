"""A worker whose save loses its receipt to a stalled owner replays it once on a fresh connection.

Host memory pressure on 2026-12-01 02:00-02:07 stalled the owners' event loops for 5-80 s at a
time; every ``worker.persist`` that waited past the 20 s receipt budget raised
``worker_receipt_timeout``, the turn ended ``session_persistence_failed`` and the kanban run
crashed. The journal entry keeps its sequence, and the owner answers an exact
(execution, sequence, digest) replay with the stored receipt, so one replay is safe.
"""
import json
import threading
import time
from types import SimpleNamespace

import pytest

from tests.agent.test_worker_rpc_connection_reuse import _Relay


@pytest.fixture
def owner(monkeypatch):
    """A loopback owner that applies each (execution, sequence) once and answers a replay with the
    stored receipt, like ``apply_worker_receipt``. ``relay.stall(seconds)`` holds every owner->worker
    byte, as an owner whose event loop is stalled would; ``silent`` applies but never answers."""
    from websockets.sync.server import serve
    from hermes_cli import gateway_client, gateway_runtime
    import hermes_cli.gateway_runtime_discovery as discovery

    state = SimpleNamespace(connections=0, applied=[], receipts={}, requests=[], relay=None, silent=False)

    def handler(ws):
        state.connections += 1
        for raw in ws:
            request = json.loads(raw)
            params = request['params']
            key = (params['execution_id'], params['sequence'])
            state.requests.append(key)
            if key not in state.receipts:
                state.applied.append(key)
                state.receipts[key] = {'value': len(state.applied), 'operation': params['operation']}
            if state.silent:  # applied, but the receipt never leaves (a lost ACK)
                continue
            ws.send(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': state.receipts[key]}))

    with serve(handler, '127.0.0.1', 0, subprotocols=['hermes-gateway-v1']) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        state.relay = _Relay(server.socket.getsockname()[1])
        endpoint = SimpleNamespace(api_origin=f'http://127.0.0.1:{state.relay.port}', control_home=None)
        monkeypatch.setattr(gateway_runtime, 'discover_gateway_endpoint',
                            lambda home, timeout: SimpleNamespace(state='ready', endpoint=endpoint))
        monkeypatch.setattr(discovery, 'query_identify', lambda home, timeout: {'pid': -1})
        monkeypatch.setattr(gateway_client, '_session_ticket', lambda home, endpoint, purpose: 'ticket')
        try:
            yield state
        finally:
            state.relay.flowing.set()
            state.relay.listener.close()
            server.shutdown()


def _store(tmp_path):
    from agent.runtime_session_store import RuntimeSessionStore, WorkerRPC
    scope = {'epoch': 1, 'execution_id': 'exec-1', 'generation': 1, 'session_id': 'local-s'}
    return RuntimeSessionStore(WorkerRPC(tmp_path / 'home'), scope, tmp_path / 'outbox')


def test_a_save_whose_receipt_outlives_the_budget_replays_once_and_the_turn_keeps_going(
        owner, tmp_path, monkeypatch):
    from agent import runtime_session_store as rss
    monkeypatch.setattr(rss, 'RECEIPT_TIMEOUT_S', 0.5)
    monkeypatch.setattr(rss, 'REPLAY_RECEIPT_TIMEOUT_S', 3.0)
    store = _store(tmp_path)
    store.queue_token_counts('local-s', input_tokens=1)
    owner.relay.stall(1.5)  # longer than the first budget, shorter than first + replay
    started = time.monotonic()
    store.queue_token_counts('local-s', input_tokens=2)
    assert time.monotonic() - started >= 1.4
    # The replay reached a fresh connection and resolved the original receipt: applied once.
    assert owner.applied == [('exec-1', 1), ('exec-1', 2)]
    assert owner.requests == [('exec-1', 1), ('exec-1', 2), ('exec-1', 2)]
    assert owner.connections == 2
    assert store.failure is None and store.journal['pending'] == []
    assert store.flush_token_counts() is True
    store.queue_token_counts('local-s', input_tokens=3)
    assert owner.applied[-1] == ('exec-1', 3)


def test_a_replay_that_also_times_out_fails_the_save_and_keeps_the_entry_pending(
        owner, tmp_path, monkeypatch):
    from agent import runtime_session_store as rss
    monkeypatch.setattr(rss, 'RECEIPT_TIMEOUT_S', 0.3)
    monkeypatch.setattr(rss, 'REPLAY_RECEIPT_TIMEOUT_S', 0.3)
    store = _store(tmp_path)
    store.queue_token_counts('local-s', input_tokens=1)
    owner.silent = True
    with pytest.raises(TimeoutError, match='worker_receipt_timeout'):
        store.queue_token_counts('local-s', input_tokens=2)
    # Once, then exactly one replay on a fresh connection; no third attempt inside the call.
    assert owner.requests == [('exec-1', 1), ('exec-1', 2), ('exec-1', 2)]
    assert owner.connections == 2
    assert store.failure == 'worker_receipt_timeout'
    assert [entry['sequence'] for entry in store.journal['pending']] == [2]
    owner.silent = False
    assert store.retry_pending()[0]['operation'] == 'usage.main'
    assert owner.applied == [('exec-1', 1), ('exec-1', 2)]


def test_an_owner_error_reply_is_not_replayed(tmp_path):
    """Only a lost receipt is replayed; an answer the owner gave (here a fence) stands."""
    from agent.runtime_session_store import RuntimeSessionStore, WorkerPersistenceError
    calls = []

    def rpc(method, **params):
        calls.append(params['sequence'])
        raise WorkerPersistenceError('stale_generation')
    scope = {'epoch': 1, 'execution_id': 'exec-1', 'generation': 1, 'session_id': 'local-s'}
    store = RuntimeSessionStore(rpc, scope, tmp_path / 'outbox')
    with pytest.raises(WorkerPersistenceError, match='stale_generation'):
        store.queue_token_counts('local-s', input_tokens=1)
    assert calls == [1]
