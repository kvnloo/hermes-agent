"""Idle-exit storage contention must not kill the session drain or strand newly admitted input,
and ``history_mentions`` must scan in bounded slices releasing the read context between slices."""
from __future__ import annotations

import asyncio
import logging
import threading

import pytest

from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.core.errors import CorruptStoreError, StoreContention
from persistence_assembly import open_persistence, profile_scope
from tests.gateway.test_session_authority_cancel_settlement import _authority, _submit


@pytest.mark.asyncio
async def test_idle_exit_store_contention_drains_newly_admitted_input(tmp_path, monkeypatch, caplog):
    """Input admitted while idle-exit housekeeping hits ``StoreContention`` must be drained, not stranded."""
    from gateway import session_acp_lifecycle, session_finite
    db, authority = _authority(tmp_path, monkeypatch)
    monkeypatch.setattr(session_acp_lifecycle, "_IDLE_RETRY_MIN_S", 0.0, raising=False)
    executed = []
    entered_idle = asyncio.Event()
    fail_idle = asyncio.Event()
    idle_calls = 0
    real_end_idle = session_acp_lifecycle.end_idle_acp_session

    async def execute(authority, ref, row):
        executed.append(row["payload"]["text"])
        return "done"
    monkeypatch.setattr(session_finite, "execute_finite_admission", execute)

    loop = asyncio.get_running_loop()

    def contended_end_idle(auth, session_id):
        nonlocal idle_calls
        idle_calls += 1
        if idle_calls == 1:
            loop.call_soon_threadsafe(entered_idle.set)
            assert asyncio.run_coroutine_threadsafe(asyncio.wait_for(fail_idle.wait(), 5), loop).result(timeout=5)
            raise StoreContention("database is locked (writer mutex unavailable for a read of state.db after 5s)")
        return real_end_idle(auth, session_id)

    monkeypatch.setattr(session_acp_lifecycle, "end_idle_acp_session", contended_end_idle)

    with db, caplog.at_level(logging.ERROR):
        await _submit(authority, "first")
        await asyncio.wait_for(entered_idle.wait(), 5)
        # While the drain is blocked in idle-exit, a second turn arrives: _schedule only sets live.rescan.
        assert not authority.sessions["s"].task.done()
        await _submit(authority, "second")
        assert authority.sessions["s"].rescan is True
        fail_idle.set()
        await asyncio.wait_for(authority.sessions["s"].task, 5)

        assert executed == ["first", "second"]
        assert authority.sessions["s"].task.exception() is None
        assert "Session drain task died" not in caplog.text
        statuses = {
            r.request_id: (r.status, r.outcome)
            for r in authority.persistence.admissions.list(session_id="s", pending_only=False)
        }
        assert statuses == {"first": ("terminal", "completed"), "second": ("terminal", "completed")}


@pytest.mark.asyncio
async def test_idle_exit_persistent_contention_exits_cleanly_and_later_submit_runs(tmp_path, monkeypatch, caplog):
    """Persistent transient contention at an empty idle exit degrades cleanly instead of crashing the drain."""
    from gateway import session_acp_lifecycle, session_finite
    db, authority = _authority(tmp_path, monkeypatch)
    monkeypatch.setattr(session_acp_lifecycle, "_IDLE_RETRY_MIN_S", 0.0, raising=False)
    monkeypatch.setattr(session_acp_lifecycle, "_IDLE_MAX_RETRIES", 2)
    executed = []
    attempts = 0
    fail = True
    real_end_idle = session_acp_lifecycle.end_idle_acp_session

    async def execute(authority, ref, row):
        executed.append(row["payload"]["text"])
        return "done"
    monkeypatch.setattr(session_finite, "execute_finite_admission", execute)

    def maybe_contended(auth, session_id):
        nonlocal attempts
        attempts += 1
        if fail:
            raise StoreContention("database is locked")
        return real_end_idle(auth, session_id)

    monkeypatch.setattr(session_acp_lifecycle, "end_idle_acp_session", maybe_contended)

    with db, caplog.at_level(logging.ERROR):
        await _submit(authority, "first")
        await asyncio.wait_for(authority.sessions["s"].task, 5)
        assert executed == ["first"]
        assert attempts == 3  # 1 initial + 2 retries
        assert authority.sessions["s"].task.exception() is None
        assert "Session drain task died" not in caplog.text

        fail = False
        await _submit(authority, "later")
        await asyncio.wait_for(authority.sessions["s"].task, 5)
        assert executed == ["first", "later"]


@pytest.mark.asyncio
async def test_idle_exit_corrupt_store_still_propagates(tmp_path, monkeypatch):
    """Fatal store corruption is not swallowed by idle-exit contention handling."""
    from gateway import session_acp_lifecycle, session_finite
    db, authority = _authority(tmp_path, monkeypatch)

    async def execute(authority, ref, row):
        return "done"
    monkeypatch.setattr(session_finite, "execute_finite_admission", execute)

    def corrupt(auth, session_id):
        raise CorruptStoreError("database disk image is malformed")
    monkeypatch.setattr(session_acp_lifecycle, "end_idle_acp_session", corrupt)

    with db:
        await _submit(authority, "first")
        with pytest.raises(CorruptStoreError):
            await asyncio.wait_for(authority.sessions["s"].task, 5)


@pytest.mark.asyncio
async def test_idle_exit_viewer_close_contention_restores_pending_close_and_retries(tmp_path, monkeypatch):
    """A transient ``StoreContention`` inside ``settle_viewer_close`` preserves the pending close and succeeds on retry."""
    from gateway import session_acp_lifecycle, session_finite, session_viewer_close
    db, authority = _authority(tmp_path, monkeypatch)
    monkeypatch.setattr(session_acp_lifecycle, "_IDLE_RETRY_MIN_S", 0.0, raising=False)
    monkeypatch.setattr(session_acp_lifecycle, "_IDLE_MAX_RETRIES", 2)

    async def execute(authority, ref, row):
        return "done"
    monkeypatch.setattr(session_finite, "execute_finite_admission", execute)

    viewer_end_calls = 0

    def flaky_end_viewer(auth, session_id, reason):
        nonlocal viewer_end_calls
        viewer_end_calls += 1
        if viewer_end_calls == 1:
            raise StoreContention("database is locked")
        return True

    forgot = []
    monkeypatch.setattr(session_acp_lifecycle, "end_idle_viewer_session", flaky_end_viewer)
    monkeypatch.setattr(session_viewer_close, "forget_persisted_close", lambda auth, sid, rec: forgot.append((sid, rec)))

    async def fake_lifecycle(*args, **kwargs):
        return None
    monkeypatch.setattr(session_viewer_close, "_run_close_lifecycle", fake_lifecycle)

    close_obj = session_viewer_close._PendingClose(reason="cli_close", record="rec-1")

    with db:
        authority.pending_closes["s"] = close_obj
        await _submit(authority, "first")
        await asyncio.wait_for(authority.sessions["s"].task, 5)
        assert viewer_end_calls == 2
        assert forgot == [("s", "rec-1")]
        assert "s" not in authority.pending_closes


def test_history_mentions_scans_in_bounded_slices_releasing_delete_mode_lock(tmp_path, monkeypatch):
    """Under ``journal_mode=delete``, ``history_mentions`` releases the writer mutex between slices
    so concurrent writers/readers do not starve behind a full transcript scan."""
    from persistence.sqlite.authority import _admission_media

    monkeypatch.setattr(_admission_media, "_HISTORY_MENTIONS_SLICE", 3, raising=False)
    import sqlite_support
    monkeypatch.setattr(sqlite_support, "resolve_journal_mode", lambda: "delete")
    handle = open_persistence(profile_scope(home=tmp_path))
    try:
        store = handle
        store.sessions.create(NewSession(session_id="sess-slice", source="test"))
        digest_a = "a" * 64
        digest_b = "b" * 64
        digest_c = "c" * 64
        ref_a = {"path": f"/media/{digest_a}/first.png", "sha256": digest_a, "size": 1}
        ref_b = {"path": f"/media/{digest_b}/last.png", "sha256": digest_b, "size": 1}
        ref_c = {"path": f"/media/{digest_c}/absent.png", "sha256": digest_c, "size": 1}

        ids = []
        ids.append(int(store.messages.append("sess-slice", NewMessage(role="user", content=f"see {digest_a}/first.png"))))
        for i in range(8):
            ids.append(int(store.messages.append("sess-slice", NewMessage(role="assistant", content=f"filler-{i}"))))
        ids.append(int(store.messages.append("sess-slice", NewMessage(role="user", content=f"tail {digest_b}\\last.png"))))

        # Leave a sparse id gap and a NULL content row to exercise id-ordered slicing.
        holder = store.admissions._store._held
        assert holder._wal_active is False
        holder._execute_write(lambda conn: conn.execute("DELETE FROM messages WHERE id BETWEEN ? AND ?", (ids[2], ids[5])))
        holder._execute_write(lambda conn: conn.execute("UPDATE messages SET content = NULL WHERE id = ?", (ids[6],)))

        read_entries = 0
        writer_interleaved = threading.Event()
        real_read_ctx = holder._read_ctx

        class _CountingReadCtx:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                nonlocal read_entries
                read_entries += 1
                return self._inner.__enter__()

            def __exit__(self, exc_type, exc, tb):
                res = self._inner.__exit__(exc_type, exc, tb)
                if read_entries == 2:
                    # The writer mutex must be free right after a slice completes.
                    acquired = holder._lock.acquire(blocking=False)
                    assert acquired, "writer mutex was still held between history_mentions slices"
                    holder._lock.release()
                    # A concurrent append after the watermark must succeed immediately and stay outside the watermark.
                    store.messages.append("sess-slice", NewMessage(role="user", content=f"after {digest_c}/absent.png"))
                    writer_interleaved.set()
                return res

        monkeypatch.setattr(holder, "_read_ctx", lambda *a, **kw: _CountingReadCtx(real_read_ctx(*a, **kw)))

        watermark, mentioned = store.admissions.history_mentions([ref_a, ref_b, ref_c])
        assert writer_interleaved.is_set()
        assert read_entries >= 3  # watermark read + >=2 slices of 3 rows across 6 remaining rows
        assert watermark == ids[-1]
        assert mentioned == frozenset({ref_a["path"], ref_b["path"]})
        # The row inserted after watermark is picked up by unheld_media(after_id=watermark).
        unheld = store.admissions.unheld_media(
            [ref_a, ref_b, ref_c], after_id=watermark, retain_history=True, media_root="/media",
        )
        assert ref_c["path"] in unheld.held
    finally:
        handle.close()
