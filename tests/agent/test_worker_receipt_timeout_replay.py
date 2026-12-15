"""A late receipt from the owner must not kill a turn whose batch is already durable.

The worker's store fsyncs every entry into its private outbox BEFORE sending it, so a receipt
that never comes back means the owner's event loop stalled — not that the write was lost. The
in-turn flush therefore replays the durable journal once instead of failing the turn.
"""
from __future__ import annotations

import threading

import pytest

import agent.runtime_session_store as session_store
from agent.context_compressor import _DB_PERSISTED_MARKER
from agent.session_persistence import SessionPersistenceMixin


class _FakeStore:
    """A worker store whose append loses the receipt (the owner's loop stalled)."""

    def __init__(self, *, stall_forever: bool = False):
        self.stall_forever = stall_forever
        self.pending = [{"sequence": 1, "operation": "messages.append"}]
        self.failure = "worker_receipt_timeout"
        self.replays = 0

    def durable_pending(self, gate):
        """The store's close-gate predicate: a sticky failure with a durable journal copy."""
        return bool(self.pending)

    def retry_pending(self):
        self.replays += 1
        if self.stall_forever:
            raise TimeoutError("worker_receipt_timeout")
        self.pending = []
        self.failure = None
        return [{"annotations": [{}]}]

    def append_messages_batch(self, session_id, messages, compression_lock_holder=None, **kwargs):
        if self.failure == "worker_receipt_timeout":
            raise TimeoutError("worker_receipt_timeout")


class _Agent(SessionPersistenceMixin):
    """A minimal agent (object.__new__ shape) carrying only what the flush path reads."""

    def __init__(self, store):
        self._session_db = store
        self._session_db_created = True
        self.session_id = "s-receipt-timeout"
        self._flushed_db_message_ids = set()
        self._last_flushed_db_idx = 0
        self._session_persist_lock = threading.RLock()


def test_first_receipt_timeout_replays_the_journal_once_and_succeeds():
    store = _FakeStore()
    agent = _Agent(store)
    messages = [{"role": "user", "content": "the work is done, closing out"}]

    assert agent._flush_messages_to_session_db(messages, None) is True
    assert store.replays == 1
    assert messages[0].get(_DB_PERSISTED_MARKER) is True
    assert store.pending == []


def test_persistent_receipt_timeout_still_fails_closed():
    store = _FakeStore(stall_forever=True)
    agent = _Agent(store)
    messages = [{"role": "user", "content": "the receipt never comes back"}]

    assert agent._flush_messages_to_session_db(messages, None) is False
    # The durable batch stays on disk for the next worker to adopt and replay.
    assert len(store.pending) == 1
    assert messages[0].get(_DB_PERSISTED_MARKER) is not True


def test_receipt_timeout_classifies_as_its_own_cause():
    from storage_errors import classify_persistence_error

    assert classify_persistence_error(TimeoutError("worker_receipt_timeout")) == "owner_receipt_timeout"


def test_replaying_an_older_entry_does_not_mark_the_unsent_batch_durable(tmp_path, monkeypatch):
    """A refused older entry is re-probed before the batch is journaled; its timeout covers only that entry."""
    monkeypatch.setattr(session_store, "RECEIPT_RECOVERY_S", 0.0)
    outcomes = [session_store.WorkerRPCRefused("synchronous_rpc_on_event_loop"),
                session_store.WorkerReceiptTimeout("worker_receipt_timeout")]
    sent = []

    def rpc(method, **params):
        sent.append(params["operation"])
        if outcomes:
            raise outcomes.pop(0)
        return {"value": None}

    store = session_store.RuntimeSessionStore(rpc, {"session_id": "s-receipt-timeout"}, tmp_path / "outbox")
    try:
        with pytest.raises(session_store.WorkerRPCRefused):
            store.record_auxiliary_usage("s-receipt-timeout", "title")
        messages = [{"role": "user", "content": "never journaled"}]

        assert _Agent(store)._flush_messages_to_session_db(messages, None) is False
        assert "transcript.append" not in sent
        assert messages[0].get(_DB_PERSISTED_MARKER) is not True
    finally:
        store._outbox_owner.close()
