"""``history_mentions`` must scan in bounded slices releasing the writer mutex under
degraded ``journal_mode=delete``, while keeping a single read snapshot in WAL mode."""

from __future__ import annotations

import threading

from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.sqlite.authority import _admission_media
from persistence_assembly import open_persistence, profile_scope


def test_history_mentions_scans_in_bounded_slices_releasing_delete_mode_lock(tmp_path, monkeypatch):
    """Under ``journal_mode=delete``, ``history_mentions`` releases the writer mutex between slices
    so concurrent writers and readers do not starve behind a full transcript scan."""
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
                    # A concurrent append after the watermark succeeds immediately and stays outside the watermark.
                    store.messages.append("sess-slice", NewMessage(role="user", content=f"after {digest_c}/absent.png"))
                    writer_interleaved.set()
                return res

        monkeypatch.setattr(holder, "_read_ctx", lambda *a, **kw: _CountingReadCtx(real_read_ctx(*a, **kw)))

        watermark, mentioned = store.admissions.history_mentions([ref_a, ref_b, ref_c])
        assert writer_interleaved.is_set()
        assert read_entries >= 3  # watermark read + >=2 slices of 3 rows across remaining rows
        assert watermark == ids[-1]
        assert mentioned == frozenset({ref_a["path"], ref_b["path"]})
        # The row inserted after watermark is picked up by unheld_media(after_id=watermark).
        unheld = store.admissions.unheld_media(
            [ref_a, ref_b, ref_c], after_id=watermark, retain_history=True, media_root="/media",
        )
        assert ref_c["path"] in unheld.held
    finally:
        handle.close()


def test_history_mentions_wal_mode_stays_single_read_snapshot(tmp_path, monkeypatch):
    """Under normal WAL mode, ``history_mentions`` stays a single read context even past slice size."""
    monkeypatch.setattr(_admission_media, "_HISTORY_MENTIONS_SLICE", 2, raising=False)
    handle = open_persistence(profile_scope(home=tmp_path))
    try:
        store = handle
        store.sessions.create(NewSession(session_id="sess-wal", source="test"))
        digest_a = "a" * 64
        ref_a = {"path": f"/media/{digest_a}/wal.png", "sha256": digest_a, "size": 1}
        for i in range(5):
            store.messages.append("sess-wal", NewMessage(role="assistant", content=f"filler-{i}"))
        last_id = int(store.messages.append("sess-wal", NewMessage(role="user", content=f"see {digest_a}/wal.png")))

        holder = store.admissions._store._held
        assert holder._wal_active is True
        read_entries = 0
        real_read_ctx = holder._read_ctx

        class _CountingReadCtx:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                nonlocal read_entries
                read_entries += 1
                return self._inner.__enter__()

            def __exit__(self, exc_type, exc, tb):
                return self._inner.__exit__(exc_type, exc, tb)

        monkeypatch.setattr(holder, "_read_ctx", lambda *a, **kw: _CountingReadCtx(real_read_ctx(*a, **kw)))

        watermark, mentioned = store.admissions.history_mentions([ref_a])
        assert read_entries == 1
        assert watermark == last_id
        assert mentioned == frozenset({ref_a["path"]})
    finally:
        handle.close()
