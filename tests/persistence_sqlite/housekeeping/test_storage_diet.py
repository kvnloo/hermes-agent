"""Regression tests for the 4 Hermes state.db storage-diet fixes:

1. Per-source session retention (``sessions.retention_days_by_source``).
2. Idempotent ended-session compaction (lossless ``reasoning_details`` signature
   stripping, ``gateway.admission.result.v1.*`` compaction, orphaned/aged
   ``gateway.local_policy.v1:*`` pruning).
3. ``PRAGMA auto_vacuum = INCREMENTAL`` + non-blocking ``incremental_vacuum()``
   reclaiming pages even when full ``VACUUM`` is blocked by live holders.
4. Configurable ``sessions.trigram_fts`` (``"all"``, ``"cjk_only"``, ``"off"``).
"""

from __future__ import annotations

import json
import sqlite3
import time
from unittest.mock import MagicMock

import pytest

import session_retention
import sqlite_support
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.admin.store import SQLiteStoreAdmin
from persistence.sqlite.conversation._store.local import POLICY_PREFIX
from persistence.sqlite.conversation._store.messages import append_message
from persistence.sqlite.conversation._store.search import search_messages
from persistence.sqlite.conversation._store.sessions import create_session, end_session, get_session
from persistence.sqlite.conversation._store.terminal import RESULT_PREFIX, encode_result, load_result
from tests.contracts._scopes import MEDIA_ROOT

DAY = 86400.0
HOUR = 3600.0


def _age_session(db: StoreHolder, sid: str, *, started_ago_s: float, ended_ago_s: float | None = None) -> None:
    now = time.time()
    started = now - started_ago_s
    ended = None if ended_ago_s is None else now - ended_ago_s
    db._conn.execute(
        "UPDATE sessions SET started_at = ?, last_activity_at = ?, ended_at = ? WHERE id = ?",
        (started, started, ended, sid),
    )
    db._conn.execute("UPDATE messages SET timestamp = ? WHERE session_id = ?", (started, sid))
    db._conn.commit()


def _seed_ended(db: StoreHolder, sid: str, source: str, *, days_old: float, content: str = "hello") -> None:
    create_session(db, session_id=sid, source=source)
    append_message(db, session_id=sid, role="user", content=content)
    end_session(db, sid, end_reason="done")
    _age_session(db, sid, started_ago_s=days_old * DAY, ended_ago_s=days_old * DAY)


# ── 1. Per-source session retention ───────────────────────────────────────────


def test_per_source_retention_prunes_automation_while_keeping_interactive(backend, scope_a):
    store = backend.open(scope_a)
    db = store.holder()
    for sid, src, age in (
        ("gui-15d", "gui", 15),
        ("tui-15d", "tui", 15),
        ("cron-15d", "cron", 15),
        ("kanban-15d", "kanban", 15),
        ("subagent-15d", "subagent", 15),
        ("oneshot-15d", "oneshot", 15),
        ("cron-2d", "cron", 2),
        ("kanban-2d", "kanban", 2),
    ):
        _seed_ended(db, sid, src, days_old=age)

    result = session_retention.run_auto_prune_and_vacuum(
        store,
        None,
        store_home=scope_a.profile_dir,
        media_root=MEDIA_ROOT,
        retention_days=90,
        retention_days_by_source={"cron": 7, "kanban": 7, "subagent": 7, "oneshot": 7},
        min_interval_hours=0,
    )

    assert result["skipped"] is False
    assert result["pruned"] == 4
    for pruned_id in ("cron-15d", "kanban-15d", "subagent-15d", "oneshot-15d"):
        assert get_session(db, pruned_id) is None
    for kept_id in ("gui-15d", "tui-15d", "cron-2d", "kanban-2d"):
        assert get_session(db, kept_id) is not None


def test_per_source_retention_longer_override_protects_gui_when_default_is_shorter(backend, scope_a):
    store = backend.open(scope_a)
    db = store.holder()
    _seed_ended(db, "gui-15d", "gui", days_old=15)
    _seed_ended(db, "cron-15d", "cron", days_old=15)

    result = session_retention.run_auto_prune_and_vacuum(
        store,
        None,
        store_home=scope_a.profile_dir,
        media_root=MEDIA_ROOT,
        retention_days=7,
        retention_days_by_source={"gui": 90},
        min_interval_hours=0,
    )

    assert result["pruned"] == 1
    assert get_session(db, "cron-15d") is None
    assert get_session(db, "gui-15d") is not None


def test_per_source_retention_ignores_invalid_or_negative_overrides(backend, scope_a, caplog):
    store = backend.open(scope_a)
    db = store.holder()
    _seed_ended(db, "cron-15d", "cron", days_old=15)
    _seed_ended(db, "gui-15d", "gui", days_old=15)

    result = session_retention.run_auto_prune_and_vacuum(
        store,
        None,
        store_home=scope_a.profile_dir,
        media_root=MEDIA_ROOT,
        retention_days=90,
        retention_days_by_source={"cron": 7, "gui": -5, "tui": "invalid", "cli": True},
        min_interval_hours=0,
    )

    assert result["pruned"] == 1
    assert get_session(db, "cron-15d") is None
    assert get_session(db, "gui-15d") is not None
    assert any("ignoring out-of-range" in rec.getMessage() for rec in caplog.records)


def test_per_source_retention_governs_stale_open_orphan_sweep(backend, scope_a):
    store = backend.open(scope_a)
    db = store.holder()
    for sid, src in (("open-cron", "cron"), ("open-oneshot", "oneshot"), ("open-cli", "cli")):
        create_session(db, session_id=sid, source=src)
        append_message(db, session_id=sid, role="user", content="work in progress")
        _age_session(db, sid, started_ago_s=10 * DAY, ended_ago_s=None)

    result = session_retention.run_auto_prune_and_vacuum(
        store,
        None,
        store_home=scope_a.profile_dir,
        media_root=MEDIA_ROOT,
        retention_days=90,
        retention_days_by_source={"cron": 7, "oneshot": 7},
        min_interval_hours=0,
    )

    assert result["closed"] == 2
    assert get_session(db, "open-cron")["end_reason"] == "startup_orphan_reap"
    assert get_session(db, "open-oneshot")["end_reason"] == "startup_orphan_reap"
    assert get_session(db, "open-cli")["ended_at"] is None


def test_cli_and_gateway_maintenance_forward_retention_days_by_source(monkeypatch, tmp_path):
    from hermes_cli.cli_auto_maintenance import _run_state_db_auto_maintenance

    overrides = {"cron": 7, "kanban": 7, "subagent": 7, "oneshot": 7}
    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda: {"sessions": {"auto_prune": True, "retention_days": 90, "retention_days_by_source": overrides}},
    )
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)

    session_db = MagicMock()
    session_db.get_meta.return_value = "1"
    _run_state_db_auto_maintenance(session_db)

    session_db.maybe_auto_prune_and_vacuum.assert_called_once_with(
        retention_days=90,
        min_interval_hours=24,
        min_vacuum_interval_days=30,
        vacuum=True,
        sessions_dir=tmp_path / "sessions",
        retention_days_by_source=overrides,
    )


def test_gateway_housekeeping_forwards_retention_days_by_source(monkeypatch, tmp_path):
    from gateway.run import _housekeeping_state_db_maintenance

    overrides = {"cron": 7, "kanban": 7, "subagent": 7, "oneshot": 7}
    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda: {"sessions": {"auto_prune": True, "retention_days": 90, "retention_days_by_source": overrides}},
    )
    fake_scope = MagicMock(profile_dir=tmp_path)
    fake_store = MagicMock()
    monkeypatch.setattr("persistence_assembly.profile_scope", lambda: fake_scope)
    monkeypatch.setattr("persistence_assembly.open_persistence", lambda scope, eager=True: fake_store)
    monkeypatch.setattr("persistence_assembly.open_store_admin", lambda scope, read_only=False: None)
    monkeypatch.setattr("gateway.session_ingress_media.native_inputs_root", lambda: tmp_path / "media")
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)

    captured: dict = {}

    def _capture(*_args, **kwargs):
        captured.update(kwargs)
        return {"skipped": False}

    monkeypatch.setattr("session_retention.run_auto_prune_and_vacuum", _capture)
    _housekeeping_state_db_maintenance()

    assert captured["retention_days"] == 90
    assert captured["retention_days_by_source"] == overrides
    fake_store.close.assert_called_once()


# ── 2. Ended-session bloat compaction ─────────────────────────────────────────


def test_compact_ended_sessions_strips_signatures_losslessly_and_respects_grace(backend, scope_a):
    store = backend.open(scope_a)
    db = store.holder()

    flat_rd = [{"type": "thinking", "thinking": "Important step 1", "signature": "A" * 2000}]
    nested_rd = [
        {
            "format": "claude-subscription-directsdk-experiment",
            "messages": [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "Deep reasoning prose", "signature": "B" * 3000},
                        {"type": "text", "text": "Visible answer"},
                        {
                            "type": "tool_use",
                            "id": "tu_1",
                            "name": "verify_webhook",
                            "input": {"signature": "KEEP_TOOL_ARGUMENT_SIGNATURE"},
                        },
                    ],
                }
            ],
        }
    ]

    create_session(db, session_id="ended-old", source="gui")
    m1 = append_message(db, session_id="ended-old", role="assistant", content="one", reasoning_details=flat_rd)
    m2 = append_message(db, session_id="ended-old", role="assistant", content="two", reasoning_details=nested_rd)
    end_session(db, "ended-old", end_reason="done")
    _age_session(db, "ended-old", started_ago_s=48 * HOUR, ended_ago_s=48 * HOUR)

    create_session(db, session_id="ended-recent", source="gui")
    m_recent = append_message(db, session_id="ended-recent", role="assistant", content="recent", reasoning_details=flat_rd)
    end_session(db, "ended-recent", end_reason="done")
    _age_session(db, "ended-recent", started_ago_s=2 * HOUR, ended_ago_s=1 * HOUR)

    create_session(db, session_id="open-live", source="gui")
    m_open = append_message(db, session_id="open-live", role="assistant", content="open", reasoning_details=nested_rd)

    summary = store.maintenance.compact_ended_sessions(older_than_hours=24.0)
    assert summary.stripped_messages == 2
    assert summary.bytes_reclaimed >= 4900

    cleaned_1 = json.loads(db._conn.execute("SELECT reasoning_details FROM messages WHERE id = ?", (m1,)).fetchone()[0])
    assert cleaned_1 == [{"type": "thinking", "thinking": "Important step 1"}]

    cleaned_2 = json.loads(db._conn.execute("SELECT reasoning_details FROM messages WHERE id = ?", (m2,)).fetchone()[0])
    blocks = cleaned_2[0]["messages"][0]["content"]
    assert blocks[0] == {"type": "thinking", "thinking": "Deep reasoning prose"}
    assert blocks[1] == {"type": "text", "text": "Visible answer"}
    assert blocks[2]["input"]["signature"] == "KEEP_TOOL_ARGUMENT_SIGNATURE"

    # Grace-window and open sessions must stay untouched.
    recent_raw = db._conn.execute("SELECT reasoning_details FROM messages WHERE id = ?", (m_recent,)).fetchone()[0]
    open_raw = db._conn.execute("SELECT reasoning_details FROM messages WHERE id = ?", (m_open,)).fetchone()[0]
    assert "A" * 2000 in recent_raw
    assert "B" * 3000 in open_raw

    # Idempotent: second run touches nothing.
    again = store.maintenance.compact_ended_sessions(older_than_hours=24.0)
    assert again.stripped_messages == 0
    assert again.bytes_reclaimed == 0


def test_compact_ended_sessions_compacts_admission_results_and_prunes_local_policies(backend, scope_a):
    store = backend.open(scope_a)
    db = store.holder()
    now = time.time()

    _seed_ended(db, "cron-old", "cron", days_old=3)
    _seed_ended(db, "gui-old", "gui", days_old=3)
    _seed_ended(db, "bot-old", "cron", days_old=3)
    create_session(db, session_id="cron-open", source="cron")

    def _insert_admission_result(aid: str, sid: str, *, status: str = "terminal", final_text: str = "ok") -> str:
        epoch = 1 if status == "started" else None
        db._conn.execute(
            "INSERT INTO session_admissions(admission_id, request_id, principal_id, target_session_id, "
            "lineage_json, payload_json, payload_digest, intent, status, owner_epoch, generation) "
            "VALUES (?, ?, 'p1', ?, '[]', '{}', 'd', 'queue', ?, ?, ?)",
            (aid, f"req-{aid}", sid, status, epoch, epoch),
        )
        envelope = {
            "status": "ok",
            "result": {
                "final_response": final_text,
                "usage": {"input_tokens": 123, "output_tokens": 45},
                "messages": [{"role": "user", "content": "X" * 40000}],
                "last_reasoning": "Y" * 10000,
                "_turn_user_row": {"id": 9, "content": "Z" * 5000},
            },
        }
        raw = json.dumps(encode_result(envelope))
        db._conn.execute("INSERT INTO state_meta(key, value) VALUES (?, ?)", (RESULT_PREFIX + aid, raw))
        return raw

    def _insert_policy(sid: str, route: str, *, request_id: str = "req-policy") -> None:
        receipt = {
            "session_id": sid,
            "route": route,
            "request_id": request_id,
            "lineage": [sid],
            "entry": {"session_id": sid},
            "policy": {"source": "cron", "kanban_json": "K" * 50000},
        }
        db._conn.execute("INSERT INTO state_meta(key, value) VALUES (?, ?)", (POLICY_PREFIX + sid, json.dumps(receipt)))
        db._conn.execute(
            "INSERT INTO gateway_routing(scope, session_key, entry_json, updated_at) VALUES ('', ?, ?, ?)",
            (route, json.dumps({"session_id": sid}), now - 3 * DAY),
        )
        db._conn.execute(
            "INSERT INTO gateway_routing(scope, session_key, entry_json, updated_at) VALUES ('/sessions', ?, ?, ?)",
            (route, json.dumps({"session_id": sid}), now - 3 * DAY),
        )

    raw_cron_res = _insert_admission_result("aid-cron", "cron-old", final_text="Cron finished")
    _insert_admission_result("aid-gui", "gui-old", final_text="GUI finished")
    _insert_admission_result("aid-open", "cron-open", status="started", final_text="In flight")
    _insert_policy("cron-old", "route:cron:old")
    _insert_policy("gui-old", "route:gui:old")
    _insert_policy("bot-old", "route:bot:old", request_id="bot-chat:main")
    _insert_policy("cron-open", "route:cron:open")
    _insert_policy("ghost-deleted", "route:ghost:deleted")
    db._conn.commit()

    summary = store.maintenance.compact_ended_sessions(older_than_hours=24.0)
    assert summary.compacted_results == 2
    assert summary.pruned_policies == 2  # cron-old + orphaned ghost-deleted
    assert summary.bytes_reclaimed > 150_000

    # Admission result compacted while preserving final_response & usage.
    compacted_raw = db._conn.execute("SELECT value FROM state_meta WHERE key = ?", (RESULT_PREFIX + "aid-cron",)).fetchone()[0]
    assert len(compacted_raw) < len(raw_cron_res) // 10
    decoded = load_result(compacted_raw)
    assert decoded["result"]["final_response"] == "Cron finished"
    assert decoded["result"]["usage"] == {"input_tokens": 123, "output_tokens": 45}
    assert decoded["result"]["messages"] == []
    assert "last_reasoning" not in decoded["result"]
    assert "_turn_user_row" not in decoded["result"]

    # Active admission untouched.
    open_res = load_result(db._conn.execute("SELECT value FROM state_meta WHERE key = ?", (RESULT_PREFIX + "aid-open",)).fetchone()[0])
    assert len(open_res["result"]["messages"]) == 1

    # Automated & orphaned policies and their routes are pruned; interactive, open & derived survive.
    assert db._conn.execute("SELECT 1 FROM state_meta WHERE key = ?", (POLICY_PREFIX + "cron-old",)).fetchone() is None
    assert db._conn.execute("SELECT 1 FROM gateway_routing WHERE scope = '' AND session_key = 'route:cron:old'").fetchone() is None
    assert db._conn.execute("SELECT 1 FROM gateway_routing WHERE scope = '/sessions' AND session_key = 'route:cron:old'").fetchone() is None
    assert db._conn.execute("SELECT 1 FROM state_meta WHERE key = ?", (POLICY_PREFIX + "ghost-deleted",)).fetchone() is None
    assert db._conn.execute("SELECT 1 FROM state_meta WHERE key = ?", (POLICY_PREFIX + "gui-old",)).fetchone() is not None
    assert db._conn.execute("SELECT 1 FROM state_meta WHERE key = ?", (POLICY_PREFIX + "bot-old",)).fetchone() is not None
    assert db._conn.execute("SELECT 1 FROM state_meta WHERE key = ?", (POLICY_PREFIX + "cron-open",)).fetchone() is not None

    # Idempotent repeat run.
    repeat = store.maintenance.compact_ended_sessions(older_than_hours=24.0)
    assert (repeat.compacted_results, repeat.pruned_policies, repeat.bytes_reclaimed) == (0, 0, 0)

    # Explicit interactive policy cutoff prunes gui-old while still keeping bot-chat and open cron.
    with_policy_age = store.maintenance.compact_ended_sessions(older_than_hours=24.0, policy_older_than_days=1.0)
    assert with_policy_age.pruned_policies == 1
    assert db._conn.execute("SELECT 1 FROM state_meta WHERE key = ?", (POLICY_PREFIX + "gui-old",)).fetchone() is None
    assert db._conn.execute("SELECT 1 FROM state_meta WHERE key = ?", (POLICY_PREFIX + "bot-old",)).fetchone() is not None
    assert db._conn.execute("SELECT 1 FROM state_meta WHERE key = ?", (POLICY_PREFIX + "cron-open",)).fetchone() is not None


# ── 3. auto_vacuum=INCREMENTAL + non-blocking incremental_vacuum ──────────────


def test_fresh_store_uses_incremental_auto_vacuum_and_reclaims_under_holders(backend, scope_a, monkeypatch):
    store = backend.open(scope_a)
    db = store.holder()
    admin = backend.open_store_admin(scope_a, read_only=False)

    assert db._conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2  # INCREMENTAL

    create_session(db, session_id="keep", source="gui")
    append_message(db, session_id="keep", role="user", content="stay")
    for i in range(5):
        sid = f"bulk-{i}"
        create_session(db, session_id=sid, source="cron")
        for _ in range(15):
            append_message(db, session_id=sid, role="assistant", content="q" * 4000)
        end_session(db, sid, end_reason="done")
        _age_session(db, sid, started_ago_s=100 * DAY, ended_ago_s=100 * DAY)

    size_before = admin.logical_size_bytes()
    assert size_before is not None and size_before > 0

    # Simulate a live foreign holder blocking full VACUUM (the steady-state gateway scenario).
    monkeypatch.setattr(admin, "vacuum_blockers", lambda: ((42424, str(db.db_path)),))
    result = session_retention.run_auto_prune_and_vacuum(
        store,
        admin,
        store_home=scope_a.profile_dir,
        media_root=MEDIA_ROOT,
        retention_days=7,
        min_interval_hours=0,
        min_vacuum_interval_days=0,
        min_vacuum_freelist_ratio=0.0,
    )

    assert result["pruned"] == 5
    assert result["vacuumed"] is False
    assert result["vacuum_skipped_holders"] == 1
    assert result.get("incremental_vacuum_pages", 0) > 0
    size_after = admin.logical_size_bytes()
    assert size_after is not None and size_after < size_before


def test_full_vacuum_upgrades_legacy_auto_vacuum_none_to_incremental(tmp_path):
    db_path = tmp_path / "legacy.db"
    raw = sqlite3.connect(str(db_path))
    raw.execute("PRAGMA auto_vacuum=NONE")
    raw.execute("CREATE TABLE legacy_marker(x INTEGER)")
    raw.commit()
    assert raw.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
    raw.close()

    holder = StoreHolder(db_path=db_path)
    try:
        assert holder._conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
    finally:
        holder.close()

    admin = SQLiteStoreAdmin(db_path, read_only=False)
    assert admin.incremental_vacuum() == 0  # safe no-op while auto_vacuum=NONE
    admin.vacuum()
    check = sqlite3.connect(str(db_path))
    try:
        assert check.execute("PRAGMA auto_vacuum").fetchone()[0] == 2  # upgraded to INCREMENTAL
    finally:
        check.close()


# ── 4. sessions.trigram_fts modes ("all", "cjk_only", "off") ──────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "all"),
        (True, "all"),
        ("all", "all"),
        ("cjk_only", "cjk_only"),
        ("CJK", "cjk_only"),
        (False, "off"),
        ("off", "off"),
        ("false", "off"),
        ("disabled", "off"),
        ("unknown-value", "all"),
    ],
)
def test_resolve_trigram_fts_mode_normalizes_config_values(monkeypatch, raw, expected):
    cfg = {} if raw is None else {"sessions": {"trigram_fts": raw}}
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: cfg)
    assert sqlite_support.resolve_trigram_fts_mode() == expected


def test_trigram_fts_cjk_only_skips_ascii_indexes_cjk_and_migrates_cleanly(tmp_path, monkeypatch):
    db_path = tmp_path / "cjk_only.db"
    monkeypatch.setattr("persistence.sqlite._schema.resolve_trigram_fts_mode", lambda: "cjk_only")

    db = StoreHolder(db_path=db_path)
    try:
        assert db._trigram_available is True
        create_session(db, session_id="s1", source="gui")
        m_ascii = append_message(db, session_id="s1", role="user", content="concatenate alpha bravo charlie")
        m_cjk = append_message(db, session_id="s1", role="user", content="机器学习模型训练完成")
        append_message(db, session_id="s1", role="user", content="修改youer服务端配置")

        # Pure-ASCII row is skipped; CJK and mixed CJK+Latin rows are indexed.
        indexed_ids = {r[0] for r in db._conn.execute("SELECT id FROM messages_fts_trigram_docsize").fetchall()}
        assert m_ascii not in indexed_ids
        assert len(indexed_ids) == 2
        db._conn.execute("INSERT INTO messages_fts_trigram(messages_fts_trigram) VALUES('integrity-check')")

        # Base FTS serves ASCII; trigram serves CJK and mixed CJK+Latin.
        assert len(search_messages(db, "concatenate")) == 1
        assert len(search_messages(db, "机器学习")) == 1
        assert len(search_messages(db, "youer")) == 1

        # Update transitions (ASCII -> CJK and CJK -> ASCII) keep trigram integrity intact.
        db._conn.execute("UPDATE messages SET content = '新增中文内容测试' WHERE id = ?", (m_ascii,))
        db._conn.execute("UPDATE messages SET content = 'plain ascii now' WHERE id = ?", (m_cjk,))
        db._conn.commit()
        updated_ids = {r[0] for r in db._conn.execute("SELECT id FROM messages_fts_trigram_docsize").fetchall()}
        assert m_ascii in updated_ids
        assert m_cjk not in updated_ids
        db._conn.execute("INSERT INTO messages_fts_trigram(messages_fts_trigram) VALUES('integrity-check')")
    finally:
        db.close()

    # Migration check: DB built in "all" mode shrinks to CJK rows when reopened in "cjk_only".
    mig_path = tmp_path / "migrate_all_to_cjk.db"
    monkeypatch.setattr("persistence.sqlite._schema.resolve_trigram_fts_mode", lambda: "all")
    db_all = StoreHolder(db_path=mig_path)
    try:
        create_session(db_all, session_id="s1", source="gui")
        for i in range(8):
            append_message(db_all, session_id="s1", role="user", content=f"english technical note {i}")
        append_message(db_all, session_id="s1", role="user", content="中文记录保留在索引中")
        assert db_all._conn.execute("SELECT COUNT(*) FROM messages_fts_trigram_docsize").fetchone()[0] == 9
    finally:
        db_all.close()

    monkeypatch.setattr("persistence.sqlite._schema.resolve_trigram_fts_mode", lambda: "cjk_only")
    db_cjk = StoreHolder(db_path=mig_path)
    try:
        assert db_cjk._conn.execute("SELECT COUNT(*) FROM messages_fts_trigram_docsize").fetchone()[0] == 1
        db_cjk._conn.execute("INSERT INTO messages_fts_trigram(messages_fts_trigram) VALUES('integrity-check')")
        assert len(search_messages(db_cjk, "中文记录")) == 1
        assert len(search_messages(db_cjk, "technical")) == 8
    finally:
        db_cjk.close()


def test_trigram_fts_off_drops_trigram_index_and_keeps_search_working(tmp_path, monkeypatch):
    db_path = tmp_path / "trigram_off.db"
    monkeypatch.setattr("persistence.sqlite._schema.resolve_trigram_fts_mode", lambda: "all")
    db = StoreHolder(db_path=db_path)
    try:
        create_session(db, session_id="s1", source="gui")
        append_message(db, session_id="s1", role="user", content="standard english sentence")
        append_message(db, session_id="s1", role="user", content="深度学习检索回退测试")
        assert db._trigram_available is True
    finally:
        db.close()

    monkeypatch.setattr("persistence.sqlite._schema.resolve_trigram_fts_mode", lambda: "off")
    db_off = StoreHolder(db_path=db_path)
    try:
        assert db_off._trigram_available is False
        assert db_off._conn.execute(
            "SELECT name FROM sqlite_master WHERE name IN ('messages_fts_trigram', 'messages_fts_trigram_src')"
        ).fetchall() == []
        # Base FTS works for ASCII and LIKE fallback works for CJK.
        assert len(search_messages(db_off, "english")) == 1
        assert len(search_messages(db_off, "深度学习")) == 1
        admin = SQLiteStoreAdmin(db_path, read_only=True)
        assert admin.fts_layout_drift() == []
    finally:
        db_off.close()

    # Reopening in "off" mode is a clean idempotent no-op.
    db_off2 = StoreHolder(db_path=db_path)
    try:
        assert db_off2._trigram_available is False
    finally:
        db_off2.close()
