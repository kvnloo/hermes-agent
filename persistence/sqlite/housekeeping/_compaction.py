"""Idempotent ended-session storage compaction for SQLite ``state.db``.

Reclaims three classes of dead storage weight from ended sessions past a grace window
without deleting the session or losing any human-readable transcript content:

1. ``messages.reasoning_details``: strips expired cryptographic ``signature`` strings
   recursively (preserving thinking prose, summaries, text, and ``tool_use`` inputs).
2. ``state_meta`` ``gateway.admission.result.v1.*``: compacts terminal turn results using
   :func:`~persistence.sqlite.conversation._store.retirement.compact_result_payload`,
   keeping ``final_response`` and usage/accounting while dropping embedded message copies.
3. ``state_meta`` ``gateway.local_policy.v1:*``: removes orphaned creation receipts (no
   surviving session in ``sessions``) and aged ended receipts for automated sources
   (plus interactive ones past an explicit ``policy_older_than_days`` cutoff).
"""

from __future__ import annotations

import json
import time
from typing import Any, Optional

from persistence.housekeeping.maintenance import (
    ENDED_LOCAL_POLICY_PRUNE_SOURCES,
    CompactEndedResult,
    strip_reasoning_signatures,
)

from ..conversation._store.local import POLICY_PREFIX
from ..conversation._store.retirement import (
    VIEWER_CLOSE_PREFIX,
    _DERIVED_LOCAL_PREFIXES,
    _LIVE_LEDGER_SQL,
    compact_result_payload,
)
from ..conversation._store.terminal import RESULT_PREFIX
from ..conversation._store.write_guards import _guarded_ids

__all__ = ["compact_ended_sessions", "strip_reasoning_signatures"]

# Rows updated per write transaction so a large backlog never starves live gateway turns.
_SIGNATURE_BATCH_SIZE = 200
_RESULT_BATCH_SIZE = 200
_POLICY_BATCH_SIZE = 200


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8", "surrogatepass"))


def _strip_ended_signatures_batch(holder, cutoff: float, after_id: int) -> tuple[int, int, int, bool]:
    """Strip signatures from up to ``_SIGNATURE_BATCH_SIZE`` eligible messages past *after_id*.
    Returns ``(last_id, stripped_count, bytes_reclaimed, has_more)``."""
    def _do(conn):
        rows = conn.execute(
            """
            SELECT m.id, m.session_id, m.reasoning_details
            FROM messages m
            JOIN sessions s ON s.id = m.session_id
            WHERE m.id > ?
              AND s.ended_at IS NOT NULL
              AND s.ended_at < ?
              AND m.reasoning_details IS NOT NULL
              AND instr(m.reasoning_details, '"signature"') > 0
              AND NOT EXISTS (
                  SELECT 1 FROM session_admissions a
                  WHERE a.target_session_id = s.id AND a.status IN ('queued', 'started', 'unknown')
              )
              AND NOT EXISTS (
                  SELECT 1 FROM worker_executions w
                  WHERE w.session_id = s.id AND w.status IN ('registered', 'running', 'unknown')
              )
            ORDER BY m.id ASC
            LIMIT ?
            """,
            (after_id, cutoff, _SIGNATURE_BATCH_SIZE),
        ).fetchall()
        if not rows:
            return after_id, 0, 0, False
        guarded = _guarded_ids(holder, conn, {row["session_id"] for row in rows})
        updates: list[tuple[str, int]] = []
        reclaimed = 0
        for row in rows:
            if row["session_id"] in guarded:
                continue
            raw = row["reasoning_details"]
            try:
                parsed = json.loads(raw)
            except (TypeError, ValueError):
                continue
            cleaned, changed = strip_reasoning_signatures(parsed)
            if not changed:
                continue
            encoded = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
            delta = _utf8_len(raw) - _utf8_len(encoded)
            if delta <= 0:
                continue
            updates.append((encoded, row["id"]))
            reclaimed += delta
        if updates:
            conn.executemany("UPDATE messages SET reasoning_details = ? WHERE id = ?", updates)
        return int(rows[-1]["id"]), len(updates), reclaimed, len(rows) == _SIGNATURE_BATCH_SIZE

    return holder._execute_write(_do)


def _compact_ended_admission_results(holder, cutoff: float) -> tuple[int, int]:
    """Compact ``state_meta`` ``gateway.admission.result.v1.*`` rows belonging to ended idle
    sessions older than *cutoff* (or retired admissions whose ``session_admissions`` row is gone).
    Returns ``(compacted_count, bytes_reclaimed)``."""
    prefix_start = len(RESULT_PREFIX) + 1
    compacted_total = 0
    reclaimed_total = 0
    after_key = ""

    while True:
        def _do(conn):
            rows = conn.execute(
                """
                SELECT m.key, m.value, a.target_session_id
                FROM state_meta m
                LEFT JOIN session_admissions a ON a.admission_id = substr(m.key, ?)
                LEFT JOIN sessions s ON s.id = a.target_session_id
                WHERE m.key GLOB ?
                  AND m.key > ?
                  AND (
                      a.admission_id IS NULL
                      OR (
                          a.status = 'terminal'
                          AND s.ended_at IS NOT NULL
                          AND s.ended_at < ?
                          AND NOT EXISTS (
                              SELECT 1 FROM session_admissions a2
                              WHERE a2.target_session_id = s.id AND a2.status IN ('queued', 'started', 'unknown')
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM worker_executions w
                              WHERE w.session_id = s.id AND w.status IN ('registered', 'running', 'unknown')
                          )
                      )
                  )
                ORDER BY m.key ASC
                LIMIT ?
                """,
                (prefix_start, RESULT_PREFIX + "*", after_key, cutoff, _RESULT_BATCH_SIZE),
            ).fetchall()
            if not rows:
                return after_key, 0, 0, False
            sids = {row["target_session_id"] for row in rows if row["target_session_id"]}
            guarded = _guarded_ids(holder, conn, sids) if sids else set()
            updates: list[tuple[str, str]] = []
            reclaimed = 0
            for row in rows:
                sid = row["target_session_id"]
                if sid and sid in guarded:
                    continue
                raw = row["value"]
                if not isinstance(raw, str):
                    continue
                compacted = compact_result_payload(raw)
                if compacted is None:
                    continue
                updates.append((compacted, row["key"]))
                reclaimed += _utf8_len(raw) - _utf8_len(compacted)
            if updates:
                conn.executemany("UPDATE state_meta SET value = ? WHERE key = ?", updates)
            return str(rows[-1]["key"]), len(updates), reclaimed, len(rows) == _RESULT_BATCH_SIZE

        after_key, count, reclaimed, has_more = holder._execute_write(_do)
        compacted_total += count
        reclaimed_total += reclaimed
        if not has_more:
            break
    return compacted_total, reclaimed_total


def _policy_lineage_ids(key: str, receipt: dict[str, Any]) -> tuple[str, ...]:
    owner = key[len(POLICY_PREFIX):]
    entry = receipt.get("entry")
    lineage = receipt.get("lineage")
    candidates = [
        owner,
        receipt.get("session_id"),
        *(lineage if isinstance(lineage, list) else ()),
        entry.get("session_id") if isinstance(entry, dict) else None,
    ]
    return tuple(dict.fromkeys(x for x in candidates if isinstance(x, str) and x))


def _policy_prunable(
    conn,
    ids: tuple[str, ...],
    receipt: dict[str, Any],
    *,
    guarded: set[str],
    grace_cutoff: float,
    policy_cutoff: Optional[float],
    auto_sources: frozenset[str],
) -> bool:
    if any(sid in guarded for sid in ids):
        return False
    if any(conn.execute(_LIVE_LEDGER_SQL, (sid, sid)).fetchone() for sid in ids):
        return False
    if any(conn.execute("SELECT 1 FROM state_meta WHERE key = ?", (VIEWER_CLOSE_PREFIX + sid,)).fetchone() for sid in ids):
        return False
    marks = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT id, source, ended_at, pinned FROM sessions WHERE id IN ({marks})", ids,
    ).fetchall()
    if not rows:
        return True  # Orphaned policy: no surviving session row references it.
    lineage = receipt.get("lineage")
    if isinstance(lineage, list) and len(lineage) > 1:
        return False  # Multi-segment reset lineage: listing still uses the receipt to collapse segments.
    if str(receipt.get("request_id") or "").startswith(_DERIVED_LOCAL_PREFIXES):
        return False
    if any(row["ended_at"] is None for row in rows):
        return False
    if any(int(row["pinned"] or 0) != 0 for row in rows):
        return False
    latest_ended = max(float(row["ended_at"]) for row in rows)
    sources = {str(row["source"] or "") for row in rows}
    if sources.issubset(auto_sources):
        return latest_ended < grace_cutoff
    return policy_cutoff is not None and latest_ended < policy_cutoff


def _prune_stale_local_policies(
    holder,
    *,
    grace_cutoff: float,
    policy_cutoff: Optional[float],
    auto_sources: frozenset[str],
) -> tuple[int, int]:
    """Delete orphaned ``gateway.local_policy.v1:*`` rows and ended ones past their cutoff,
    along with their matching ``gateway_routing`` entry, in bounded key-cursor batches.
    Returns ``(pruned_count, bytes_reclaimed)``."""
    pruned_total = 0
    reclaimed_total = 0
    after_key = ""

    while True:
        def _do(conn):
            rows = conn.execute(
                "SELECT key, value FROM state_meta WHERE key GLOB ? AND key > ? ORDER BY key ASC LIMIT ?",
                (POLICY_PREFIX + "*", after_key, _POLICY_BATCH_SIZE),
            ).fetchall()
            if not rows:
                return after_key, 0, 0, False
            parsed_rows: list[tuple[str, str, dict[str, Any], tuple[str, ...]]] = []
            all_ids: set[str] = set()
            for row in rows:
                raw = row["value"]
                if not isinstance(raw, str):
                    continue
                try:
                    receipt = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(receipt, dict):
                    continue
                ids = _policy_lineage_ids(row["key"], receipt)
                if not ids:
                    continue
                parsed_rows.append((row["key"], raw, receipt, ids))
                all_ids.update(ids)
            last_key = str(rows[-1]["key"])
            has_more = len(rows) == _POLICY_BATCH_SIZE
            if not parsed_rows:
                return last_key, 0, 0, has_more
            guarded = _guarded_ids(holder, conn, all_ids)
            keys_to_delete: list[tuple[str]] = []
            routes_to_delete: list[tuple[str]] = []
            reclaimed = 0
            for key, raw, receipt, ids in parsed_rows:
                if not _policy_prunable(
                    conn,
                    ids,
                    receipt,
                    guarded=guarded,
                    grace_cutoff=grace_cutoff,
                    policy_cutoff=policy_cutoff,
                    auto_sources=auto_sources,
                ):
                    continue
                keys_to_delete.append((key,))
                reclaimed += _utf8_len(raw)
                route = receipt.get("route")
                if isinstance(route, str) and route:
                    routes_to_delete.append((route,))
            if keys_to_delete:
                conn.executemany("DELETE FROM state_meta WHERE key = ?", keys_to_delete)
            if routes_to_delete:
                conn.executemany("DELETE FROM gateway_routing WHERE scope = '' AND session_key = ?", routes_to_delete)
            return last_key, len(keys_to_delete), reclaimed, has_more

        after_key, count, reclaimed, has_more = holder._execute_write(_do)
        pruned_total += count
        reclaimed_total += reclaimed
        if not has_more:
            break
    return pruned_total, reclaimed_total


def compact_ended_sessions(
    holder,
    *,
    older_than_hours: float = 24.0,
    policy_older_than_days: Optional[float] = None,
    policy_sources: Optional[tuple[str, ...]] = None,
) -> CompactEndedResult:
    """Run all three idempotent ended-session compaction passes on *holder*."""
    if older_than_hours < 0:
        raise ValueError(f"older_than_hours must be >= 0, got {older_than_hours!r}")
    if policy_older_than_days is not None and policy_older_than_days < 0:
        raise ValueError(f"policy_older_than_days must be >= 0, got {policy_older_than_days!r}")
    now = time.time()
    grace_cutoff = now - float(older_than_hours) * 3600.0
    policy_cutoff = None if policy_older_than_days is None else now - float(policy_older_than_days) * 86400.0
    auto_sources = frozenset(ENDED_LOCAL_POLICY_PRUNE_SOURCES if policy_sources is None else policy_sources)

    stripped_messages = 0
    bytes_reclaimed = 0
    after_id = 0
    while True:
        after_id, count, reclaimed, has_more = _strip_ended_signatures_batch(holder, grace_cutoff, after_id)
        stripped_messages += count
        bytes_reclaimed += reclaimed
        if not has_more:
            break

    compacted_results, result_bytes = _compact_ended_admission_results(holder, grace_cutoff)
    bytes_reclaimed += result_bytes

    pruned_policies, policy_bytes = _prune_stale_local_policies(
        holder, grace_cutoff=grace_cutoff, policy_cutoff=policy_cutoff, auto_sources=auto_sources,
    )
    bytes_reclaimed += policy_bytes

    return CompactEndedResult(
        stripped_messages=stripped_messages,
        compacted_results=compacted_results,
        pruned_policies=pruned_policies,
        bytes_reclaimed=bytes_reclaimed,
    )
