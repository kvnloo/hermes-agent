"""The owner annotates every written row, so a transcript reply outgrows its request: a batch the
receipt byte limit accepts must still be acknowledged, or the journal entry replays forever."""
import json
import threading
from types import SimpleNamespace

from agent.runtime_session_store import RuntimeSessionStore, WorkerRPC
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_session


def test_a_long_batch_the_owner_commits_is_also_acknowledged(tmp_path, monkeypatch):
    from websockets.sync.server import serve
    from websockets.typing import Subprotocol
    from hermes_cli import gateway_client, gateway_runtime
    import hermes_cli.gateway_runtime_discovery as discovery

    with open_persistence(profile_scope(home=tmp_path)) as db:
        seed_session(db, 's', 'cli')
        scope = dict(epoch=db.runtime.begin_epoch(instance_id='owner'), execution_id='w',
                     session_id='s', generation=0)
        db.worker_executions.register(**scope, kind='compute', adoption_secret='secret')

        def handler(ws):
            for raw in ws:
                request = json.loads(raw)
                result = db.worker_executions.persist_operation(**request['params'])
                ws.send(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}))

        with serve(handler, '127.0.0.1', 0, subprotocols=[Subprotocol('hermes-gateway-v1')], max_size=None) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            endpoint = SimpleNamespace(api_origin=f'http://127.0.0.1:{server.socket.getsockname()[1]}',
                                       control_home=None)
            monkeypatch.setattr(gateway_runtime, 'discover_gateway_endpoint',
                                lambda home, timeout: SimpleNamespace(state='ready', endpoint=endpoint))
            monkeypatch.setattr(discovery, 'query_identify', lambda home, timeout: {'pid': -1})
            monkeypatch.setattr(gateway_client, '_session_ticket', lambda home, endpoint, purpose: 'ticket')
            rpc = WorkerRPC(tmp_path)
            store = RuntimeSessionStore(rpc, scope, tmp_path / 'private')
            # About 1.3 MiB of request and 9 MiB of reply.
            rows = [{'role': 'user', 'content': str(i)} for i in range(40_000)]
            try:
                assert store.append_messages_batch('s', rows) == len(rows)
                assert store.journal['pending'] == []
                assert all('_row_id' in row for row in rows)
            finally:
                store.close()
                rpc.close()
                server.shutdown()
