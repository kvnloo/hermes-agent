"""Regression tests for prepared-compaction teardown ordering in cron sessions.

``run_job`` shares its opened storage handle with ``AIAgent`` and closes that handle inside
``_finalize_cron_session`` BEFORE ``_teardown_cron_agent`` runs ``agent.close()``. Releasing
prepared compaction before ``store.close()`` persists completed summaries, cancels running
background passes, and prevents ``persistence handle used after close`` errors on teardown.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import Future
from unittest.mock import patch

import pytest

from agent.compaction.context_compressor import COMPRESSED_SUMMARY_METADATA_KEY
from agent.compaction.modes import prepared as pc
from cron.scheduler import _finalize_cron_session, _teardown_cron_agent
from cron.scheduler_detached_worker import defer_teardown_to_running_worker
from cron.scheduler_session_cleanup import finish_cron_run
from tests.agent.test_prepared_compaction import _grow, _messages
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


def _cron_agent(tmp_path, monkeypatch, db, session_id: str):
    from run_agent import AIAgent

    hermes_home = tmp_path / "hermes-home"
    hermes_home.mkdir(parents=True, exist_ok=True)
    (hermes_home / "config.yaml").write_text("compression:\n  prepare_ahead: true\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    with patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
        agent = AIAgent(
            api_key="test-key",
            base_url="https://openrouter.ai/api/v1",
            model="test/model",
            platform="cron",
            quiet_mode=True,
            session_db=db,
            persistence=db,
            session_id=session_id,
            skip_context_files=True,
            skip_memory=True,
        )
    agent._compression_feasibility_checked = True
    cc = agent.context_compressor
    cc.context_length, cc.threshold_tokens, cc.tail_token_budget = 40960, 20000, 2500
    cc.protect_first_n, cc.protect_last_n = 3, 5
    cc.last_prompt_tokens = 19500
    return agent


def _stub_summaries(agent, calls: list) -> None:
    cc = agent.context_compressor

    def summarise(turns, focus_topic=None, **_):
        worker = threading.current_thread().name == "compaction-prepare"
        calls.append(worker)
        prefix = "PREPARED" if worker else "INLINE"
        return cc._with_summary_prefix(f"{prefix} summary of {len(turns)} turns.")

    cc._generate_summary = summarise


class _DummyScope:
    workdir = None

    def exit(self) -> None:
        return None


def _closed_handle_logs(caplog) -> list[str]:
    return [
        rec.getMessage()
        for rec in caplog.records
        if "persistence handle used after close" in rec.getMessage()
        or "prepared summary persist failed" in rec.getMessage()
    ]


@pytest.mark.parametrize("defer_teardown", [False, True])
def test_finish_cron_run_saves_prepared_summary_before_closing_store(
    tmp_path, monkeypatch, caplog, defer_teardown
):
    sid = f"cron-prep-save-{int(defer_teardown)}"
    db = storage_handle(tmp_path)
    resumed = None
    try:
        seed_session(db, sid, "cron")
        msgs = _messages(30)[1:]
        agent = _cron_agent(tmp_path, monkeypatch, db, sid)
        calls = []
        _stub_summaries(agent, calls)
        worker = pc.maybe_prepare(agent, msgs, origin="tool-batch")
        assert worker is not None
        worker.join(5.0)
        assert calls == [True]

        deferred = [] if defer_teardown else None
        job = {"id": f"job-{int(defer_teardown)}", "name": "Prepared Summary Job"}
        with caplog.at_level(logging.INFO):
            finish_cron_run(job, job["name"], sid, None, _DummyScope(), db, agent, None, deferred)
            if defer_teardown:
                assert deferred == [agent]
                _teardown_cron_agent(agent, job["id"])

        assert _closed_handle_logs(caplog) == []

        fresh_db = storage_handle(tmp_path)
        saved = fresh_db.sessions.get_model_config_value(sid, pc.SAVED_SUMMARY_KEY)
        assert isinstance(saved, dict) and "PREPARED summary" in saved.get("summary", "")

        resumed = _cron_agent(tmp_path, monkeypatch, fresh_db, sid)
        resumed_calls = []
        _stub_summaries(resumed, resumed_calls)
        compressed, _ = resumed._compress_context(_grow(msgs, 6), "sys", approx_tokens=21_000, task_id=sid)
        summaries = [m["content"] for m in compressed if m.get(COMPRESSED_SUMMARY_METADATA_KEY)]
        assert len(summaries) == 1 and "PREPARED summary" in summaries[0]
        assert resumed_calls == []
        assert resumed.context_compressor._last_compression_telemetry.get("prepared_summary") is True
    finally:
        if resumed is not None:
            resumed.close()


def test_finish_cron_run_cancels_running_prepared_pass_before_deferred_teardown(tmp_path, monkeypatch, caplog):
    sid = "cron-prep-running"
    db = storage_handle(tmp_path)
    started = threading.Event()
    release = threading.Event()
    worker = None
    try:
        seed_session(db, sid, "cron")
        msgs = _messages(30)[1:]
        agent = _cron_agent(tmp_path, monkeypatch, db, sid)
        cc = agent.context_compressor

        def slow_summary(turns, focus_topic=None, **_):
            started.set()
            release.wait(5.0)
            return cc._with_summary_prefix(f"PREPARED summary of {len(turns)} turns.")

        cc._generate_summary = slow_summary
        worker = pc.maybe_prepare(agent, msgs, origin="tool-batch")
        assert worker is not None and started.wait(5.0)
        assert cc.prepared_compaction.has_running_pass() is True

        deferred = []
        job = {"id": "job-running-pass", "name": "Running Pass Job"}
        with caplog.at_level(logging.INFO):
            finish_cron_run(job, job["name"], sid, None, _DummyScope(), db, agent, None, deferred)
            # Cancelled during _finalize_cron_session, before post-delivery _teardown_cron_agent runs.
            assert cc.prepared_compaction.has_running_pass() is False
            assert deferred == [agent]
            _teardown_cron_agent(agent, job["id"])

        assert _closed_handle_logs(caplog) == []
    finally:
        release.set()
        if worker is not None:
            worker.join(5.0)


def test_deferred_finalization_timeout_disarms_prepared_summary_write(tmp_path, monkeypatch, caplog):
    sid = "cron-prep-timeout"
    db = storage_handle(tmp_path)
    title_entered = threading.Event()
    release_title = threading.Event()
    settled = threading.Event()
    patch_calls_while_hung = []

    class _TitleHangingSessions:
        def __init__(self, real_sessions):
            self._real = real_sessions

        def set_title(self, session_id, title):
            title_entered.set()
            release_title.wait(5.0)
            return self._real.set_title(session_id, title)

        def patch_model_config(self, session_id, patch_data):
            if not release_title.is_set():
                patch_calls_while_hung.append((session_id, patch_data))
            return self._real.patch_model_config(session_id, patch_data)

        def __getattr__(self, name):
            return getattr(self._real, name)

    class _TitleHangingHandle:
        def __init__(self, real_db):
            self._real = real_db
            self.sessions = _TitleHangingSessions(real_db.sessions)
            self.lineage = real_db.lineage

        def close(self):
            try:
                return self._real.close()
            finally:
                settled.set()

        def __getattr__(self, name):
            return getattr(self._real, name)

    hanging_db = _TitleHangingHandle(db)
    try:
        seed_session(db, sid, "cron")
        msgs = _messages(30)[1:]
        agent = _cron_agent(tmp_path, monkeypatch, hanging_db, sid)
        calls = []
        _stub_summaries(agent, calls)
        worker = pc.maybe_prepare(agent, msgs, origin="tool-batch")
        assert worker is not None
        worker.join(5.0)
        assert calls == [True]

        with caplog.at_level(logging.INFO), \
             patch("cron.scheduler._cron_cleanup_timeout_seconds", return_value=0.02):
            _finalize_cron_session(hanging_db, agent, "job-timeout", "Timeout Job", sid)
            assert title_entered.wait(2.0)
            assert agent._end_session_on_close is False
            _teardown_cron_agent(agent, "job-timeout")
            # Agent close must NOT touch the store while the timed-out title write still holds it.
            assert patch_calls_while_hung == []
        release_title.set()
        assert settled.wait(5.0)
        assert _closed_handle_logs(caplog) == []
    finally:
        release_title.set()


def test_detached_worker_teardown_saves_prepared_summary(tmp_path, monkeypatch, caplog):
    sid = "cron-prep-detached"
    db = storage_handle(tmp_path)
    seed_session(db, sid, "cron")
    msgs = _messages(30)[1:]
    agent = _cron_agent(tmp_path, monkeypatch, db, sid)
    calls = []
    _stub_summaries(agent, calls)
    worker = pc.maybe_prepare(agent, msgs, origin="tool-batch")
    assert worker is not None
    worker.join(5.0)
    assert calls == [True]

    fut: Future = Future()
    with caplog.at_level(logging.INFO):
        assert defer_teardown_to_running_worker(fut, db, agent, "job-detached", "Detached Job", sid) is True
        fut.set_result(None)

    assert _closed_handle_logs(caplog) == []
    fresh_db = storage_handle(tmp_path)
    saved = fresh_db.sessions.get_model_config_value(sid, pc.SAVED_SUMMARY_KEY)
    assert isinstance(saved, dict) and "PREPARED summary" in saved.get("summary", "")


def test_deferred_finalization_disarms_before_registering_already_settled_callback(tmp_path, monkeypatch, caplog):
    """HA1: if a prior timed-out write already settled before defer_until_settled runs,
    the deferred finish must still see the agent disarmed and never run unbounded
    patch_model_config on the timed-out store."""
    sid = "cron-prep-ha1"
    db = storage_handle(tmp_path)
    title_entered = threading.Event()
    release_title = threading.Event()
    settled = threading.Event()
    patch_calls = []

    class _FastSettlingSessions:
        def __init__(self, real_sessions):
            self._real = real_sessions

        def set_title(self, session_id, title):
            title_entered.set()
            release_title.wait(5.0)
            return self._real.set_title(session_id, title)

        def patch_model_config(self, session_id, patch_data):
            patch_calls.append((threading.current_thread().name, session_id, patch_data))
            return self._real.patch_model_config(session_id, patch_data)

        def __getattr__(self, name):
            return getattr(self._real, name)

    class _FastSettlingHandle:
        def __init__(self, real_db):
            self._real = real_db
            self.sessions = _FastSettlingSessions(real_db.sessions)
            self.lineage = real_db.lineage

        def close(self):
            try:
                return self._real.close()
            finally:
                settled.set()

        def __getattr__(self, name):
            return getattr(self._real, name)

    wrapped = _FastSettlingHandle(db)
    from cron.scheduler_bookkeeping import _BoundedCronSessionDB

    orig_defer = _BoundedCronSessionDB.defer_until_settled

    def _settle_then_defer(self, callback):
        # Release the hung op and wait for it to finish so in_flight == 0 when defer_until_settled runs.
        release_title.set()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with self._latch.lock:
                if self._latch.in_flight == 0:
                    break
            time.sleep(0.005)
        ok = orig_defer(self, callback)
        # Wait for the synchronous/spawned deferred finalize thread to run while disarm has not yet run on buggy code.
        settled.wait(2.0)
        return ok

    try:
        seed_session(db, sid, "cron")
        msgs = _messages(30)[1:]
        agent = _cron_agent(tmp_path, monkeypatch, wrapped, sid)
        calls = []
        _stub_summaries(agent, calls)
        worker = pc.maybe_prepare(agent, msgs, origin="tool-batch")
        assert worker is not None
        worker.join(5.0)
        assert calls == [True]

        with caplog.at_level(logging.INFO), \
             patch("cron.scheduler._cron_cleanup_timeout_seconds", return_value=0.02), \
             patch.object(_BoundedCronSessionDB, "defer_until_settled", _settle_then_defer):
            _finalize_cron_session(wrapped, agent, "job-ha1", "HA1 Job", sid)
            assert title_entered.is_set()
            assert settled.wait(5.0)
            assert agent._end_session_on_close is False
            _teardown_cron_agent(agent, "job-ha1")

        assert patch_calls == []
        assert _closed_handle_logs(caplog) == []
    finally:
        release_title.set()


def test_finish_timeout_during_prepared_summary_persist_still_closes_store(tmp_path, monkeypatch, caplog):
    """HA2: if patch_model_config inside _finish times out, _finalize_cron_session must
    defer cleanup after _finish so the SQLite store handle is closed once the op unblocks."""
    sid = "cron-prep-ha2"
    db = storage_handle(tmp_path)
    patch_entered = threading.Event()
    release_patch = threading.Event()
    closed = threading.Event()
    close_count = 0

    class _PatchHangingSessions:
        def __init__(self, real_sessions):
            self._real = real_sessions

        def patch_model_config(self, session_id, patch_data):
            patch_entered.set()
            release_patch.wait(5.0)
            return self._real.patch_model_config(session_id, patch_data)

        def __getattr__(self, name):
            return getattr(self._real, name)

    class _PatchHangingHandle:
        def __init__(self, real_db):
            self._real = real_db
            self.sessions = _PatchHangingSessions(real_db.sessions)
            self.lineage = real_db.lineage

        def close(self):
            nonlocal close_count
            close_count += 1
            try:
                return self._real.close()
            finally:
                closed.set()

        def __getattr__(self, name):
            return getattr(self._real, name)

    wrapped = _PatchHangingHandle(db)
    try:
        seed_session(db, sid, "cron")
        msgs = _messages(30)[1:]
        agent = _cron_agent(tmp_path, monkeypatch, wrapped, sid)
        calls = []
        _stub_summaries(agent, calls)
        worker = pc.maybe_prepare(agent, msgs, origin="tool-batch")
        assert worker is not None
        worker.join(5.0)
        assert calls == [True]

        with caplog.at_level(logging.INFO), \
             patch("cron.scheduler._cron_cleanup_timeout_seconds", return_value=0.25):
            _finalize_cron_session(wrapped, agent, "job-ha2", "HA2 Job", sid)
            assert patch_entered.wait(2.0)
            assert agent._end_session_on_close is False
            _teardown_cron_agent(agent, "job-ha2")

        release_patch.set()
        assert closed.wait(5.0), "SQLite store handle leaked after _finish timeout"
        assert close_count == 1
        assert _closed_handle_logs(caplog) == []
    finally:
        release_patch.set()
