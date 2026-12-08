"""Running-process checkpoint persistence and PID-safe recovery."""

import json
import logging
import os
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from agent.redact import redact_sensitive_text
from gateway.systemd_scope import _stop_systemd_unit
from hermes_constants import get_hermes_home
from terminal_backends.process_registry_output_log import adoptable_log

logger = logging.getLogger("terminal_backends.process_registry")


class ProcessCheckpointMixin:
    if TYPE_CHECKING:
        _lock: Any
        _running: dict[str, Any]
        _finished: dict[str, Any]
        _jobs_outlive_host: bool
        pending_watchers: list[dict[str, Any]]
        _track_started: Any
        _log_reader_loop: Any
        def kill_process(
            self, session_id: str, *, source: str = "process.kill", consume_output: bool = True,
        ) -> dict[str, Any]: ...
        def _safe_host_start_time(self, pid: int) -> Optional[int]: ...

    def _detached_host_fate(self, pid: Optional[int], expected_start: Optional[int]) -> str:
        """Subclass supplies the live PID decision. See ProcessRegistry."""
        raise NotImplementedError

    # ----- Checkpoint (crash recovery) -----

    def _write_checkpoint(self, extra_entries: Optional[list[dict[str, Any]]] = None):
        """Write running process metadata to the checkpoint file atomically."""
        from terminal_backends.process_registry import _checkpoint_path, _CHECKPOINT_FIELDS
        from terminal_backends.hosted_scope import hosted_scope

        # A hosted caller only changes its own agent's records, which are never persisted here, so
        # it has no host change to write: it neither takes the lock nor rewrites this host's file.
        if hosted_scope() is not None:
            return
        from agent.runtime_session_store import is_worker_process
        # Every interpreter on the home writes this file; ``hermes update --force`` sweeps only what
        # the gateway it killed owns (update_cmd_force_stop): a managed worker's jobs are its owner's.
        owner_pid = os.getppid() if is_worker_process() else os.getpid()  # windows-footgun: ok — getppid exists on Windows
        try:
            with self._lock:
                entries = []
                for s in self._running.values():
                    # A hosted agent's process is not this host's to persist: its record (command,
                    # cwd, owner) stays in memory, whoever triggers the write (scoped or not).
                    if s.exited or s.sandbox_key:
                        continue
                    # Backfill the start time so recovery can detect PID recycling
                    # even for sessions spawned before this field existed.
                    if s.host_start_time is None and s.pid_scope == "host" and s.pid:
                        s.host_start_time = self._safe_host_start_time(s.pid)
                    entry = {"session_id": s.id, **{f: getattr(s, f) for f in _CHECKPOINT_FIELDS}}
                    # Redact inline credentials before persisting (~/.hermes/processes.json).
                    # Recovery uses command only for display (adoption re-validates the
                    # PID, never re-runs it), so masking is lossless.
                    # See #77484.
                    entry["command"] = redact_sensitive_text(s.command, code_file=True)
                    entry["owner_task_id"] = s.owner_task_id or s.task_id
                    entry["owner_pid"] = owner_pid
                    entries.append(entry)
                if extra_entries:
                    tracked_ids = {item.get("session_id") for item in entries}
                    entries.extend(item for item in extra_entries if item.get("session_id") not in tracked_ids)
                known = {
                    *self._running,
                    *self._finished,
                    *(item.get("session_id") for item in entries if item.get("session_id")),
                }
            from hermes_cli.active_sessions import _FileLock
            from utils import atomic_json_write
            path = _checkpoint_path()
            # Every interpreter of the profile (owner, each managed worker) rewrites this file from
            # its own table; a worker's output-log handoff is its only path to the next one, so a
            # writer keeps the handoffs it does not track (read-merge-write under one file lock).
            with _FileLock(path.with_name(path.name + ".lock")):
                entries.extend(self._foreign_handoffs(path, known))
                atomic_json_write(path, entries)
        except Exception as e:
            logger.debug("Failed to write checkpoint file: %s", e, exc_info=True)

    def _foreign_handoffs(self, path, known) -> list[dict[str, Any]]:
        """On-disk worker handoffs this registry never tracked whose log still decides an outcome:
        the process is alive (same start time) or its recorded exit is waiting to be read."""
        from pathlib import Path
        from terminal_backends.process_registry_output_log import _exit_path, adoptable_log
        try:
            on_disk = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return []
        return [entry for entry in on_disk if isinstance(entry, dict) and entry.get("session_id") not in known
                and (log := adoptable_log(entry.get("output_log"))) and Path(log).exists()
                and (_exit_path(log).exists() or self._detached_host_fate(
                    entry.get("pid"), entry.get("host_start_time")) == "running")]

    def recover_from_checkpoint(self) -> int:
        """On gateway startup, probe PIDs from the checkpoint file; returns how many
        were recovered as detached sessions. A job whose owning session has ended is
        killed instead (``reap_ended_session_jobs``), never adopted."""
        # This host adopts what a crashed predecessor left running, so the jobs it starts must
        # survive its own crash for the next one: they stay out of the owner-death supervisor.
        self._jobs_outlive_host = True
        adopted = self._adopt_checkpoint()
        return len(adopted) - self._kill_ended_session_jobs(adopted)

    def reap_ended_session_jobs(self) -> int:
        """Kill every running job whose owning session has ended, unless it was started with
        ``persist_on_release`` (#41225); returns how many were killed.

        ``AIAgent.close`` kills the jobs of the turns its own agent ran. Managed-worker turns
        keep their jobs between turns (``retire_agent``) and hand them on only through the
        checkpoint, so the owner's close never matches them. The owner calls this once the
        session's row has ended; it adopts only the ended sessions' entries from the checkpoint
        so the kill is recorded (``agent_close``) like any other while leaving other checkpoint
        entries untouched. A session with no state row here (another profile's, or none) is
        never reaped."""
        from terminal_backends.process_registry import _checkpoint_path  # health: allow PLC0415 -- process_registry subclasses ProcessCheckpointMixin

        try:
            entries = json.loads(_checkpoint_path().read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            entries = []
        candidates = {
            str(e.get("parent_session_id") or "")
            for e in entries
            if isinstance(e, dict) and not e.get("persist_on_release")
        } - {""}
        ended = _ended_sessions(candidates)
        preserved = [
            e
            for e in entries
            if isinstance(e, dict)
            and not (e.get("parent_session_id") in ended and not e.get("persist_on_release"))
        ]
        if ended:
            self._adopt_checkpoint(
                lambda entry: entry.get("parent_session_id") in ended
                and not entry.get("persist_on_release")
            )
        killed = self._kill_ended_session_jobs()
        if killed and preserved:
            live_preserved = [
                e
                for e in preserved
                if e.get("pid_scope", "host") != "host"
                or self._detached_host_fate(e.get("pid"), e.get("host_start_time")) == "running"
            ]
            if live_preserved:
                self._write_checkpoint(extra_entries=live_preserved)
        return killed

    def _kill_ended_session_jobs(self, only: Optional[list[str]] = None) -> int:
        with self._lock:
            jobs = [
                s
                for s in self._running.values()
                if not s.exited
                and not s.persist_on_release
                and not s.sandbox_key
                and s.parent_session_id
                and (only is None or s.id in only)
            ]
        ended = _ended_sessions({s.parent_session_id for s in jobs})
        killed = 0
        for job in jobs:
            if job.parent_session_id not in ended:
                continue
            logger.info(
                "Killing %s (pid=%s): its session %s has ended and it was not persisted",
                job.id, job.pid, job.parent_session_id,
            )
            result = self.kill_process(job.id, source="agent_close", consume_output=True)
            killed += result.get("status") == "killed"
        return killed

    def _adopt_checkpoint(
        self, wanted: Optional[Callable[[dict[str, Any]], bool]] = None
    ) -> list[str]:
        """Adopt the checkpoint's live entries (those ``wanted`` accepts) as detached sessions;
        returns the adopted ids while preserving unadopted entries on disk."""
        from terminal_backends.process_registry import (  # health: allow PLC0415 -- process_registry subclasses ProcessCheckpointMixin
            ProcessSession, _CHECKPOINT_FIELDS, _checkpoint_path,
            _CHECKPOINT_DEFAULTS, _WATCHER_ROUTE_KEYS,
        )

        checkpoint_path = _checkpoint_path()
        if not checkpoint_path.exists():
            return []
        try:
            entries = json.loads(checkpoint_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return []
        adopted: list[str] = []
        unresolved_scope_entries: list[dict[str, Any]] = []
        for entry in entries:
            if wanted is not None and not wanted(entry):
                unresolved_scope_entries.append(entry)
                continue
            pid, pid_scope = entry.get("pid"), entry.get("pid_scope", "host")
            if not pid:
                continue
            # The registry is process-global, so every profile's checkpoint carries every live
            # process; a multiplexer recovering several homes must adopt each session once.
            with self._lock:
                already_tracked = entry.get("session_id") in self._running
            if already_tracked:
                continue
            if pid_scope != "host":  # in-sandbox PIDs mean nothing once the env handle is gone
                logger.info(
                    "Skipping recovery for non-host process: %s (pid=%s, scope=%s)",
                    entry.get("command", "unknown")[:60], pid, pid_scope)
                continue
            # Alive and still ours: re-attach. A start-time probe that cannot
            # be read is not proof the PID was reused — dropping it would leave
            # a live child unsupervised, and marking it exited would invent a
            # completion. A positive mismatch means the number was recycled:
            # do not adopt it and do not signal it.
            fate = self._detached_host_fate(pid, entry.get("host_start_time"))
            # A worker spawn's output log and recorded exit outlive both the spawner and the PID,
            # so its reader decides the outcome (a recycled PID is never signalled: fate != running).
            log = adoptable_log(entry.get("output_log"))
            if log:
                fate = "running"
            if fate == "reused":
                logger.info(
                    "Not recovering session %s: pid %d is alive but its "
                    "start time no longer matches — PID was recycled onto "
                    "an unrelated process; refusing to adopt or signal it.",
                    entry.get("session_id", "?"), pid)
                continue
            if fate != "running":
                systemd_unit = entry.get("systemd_unit", "")
                if systemd_unit and not _stop_systemd_unit(systemd_unit):
                    logger.warning(
                        "Could not reap persisted scope %s for dead wrapper pid %s; "
                        "retaining checkpoint entry for the next startup",
                        systemd_unit, pid)
                    unresolved_scope_entries.append(entry)
                continue
            fields = {f: entry.get(f, _CHECKPOINT_DEFAULTS[f]) for f in _CHECKPOINT_FIELDS}
            fields.update(
                command=entry.get("command", "unknown"),
                owner_task_id=entry.get("owner_task_id", "") or entry.get("task_id", ""),
                started_at=entry.get("started_at", time.time()), sandbox_key=entry.get("sandbox_key", ""))
            # detached: no Popen handle, but can report status + kill; a worker spawn's output log
            # (and recorded exit) outlives its spawner, so tail it from the start.
            fields["output_log"] = log
            session = ProcessSession(id=entry["session_id"], detached=True, **fields)
            if session.output_log:
                self._track_started(session, self._log_reader_loop, f"proc-log-reader-{session.id}")
            else:
                with self._lock:
                    self._running[session.id] = session
            adopted.append(session.id)
            logger.info("Recovered detached process: %s (pid=%d)", session.command[:60], pid)
            # Re-enqueue watcher so gateway can resume notifications
            if session.watcher_interval > 0:
                self.pending_watchers.append({
                    "session_id": session.id,
                    "check_interval": session.watcher_interval,
                    "session_key": session.session_key,
                    **{key: getattr(session, f"watcher_{key}") for key in _WATCHER_ROUTE_KEYS},
                    "notify_on_complete": session.notify_on_complete,
                    "parent_session_id": session.parent_session_id,
                })
        self._write_checkpoint(extra_entries=unresolved_scope_entries)
        return adopted


def _ended_sessions(session_ids: set[str]) -> set[str]:
    """The ids among ``session_ids`` whose state row (this profile's state.db) has ended. A
    session ended by compression is live while its continuation is; an unknown id or an
    unreadable store is never ended (nothing proves the owner is gone)."""
    clean_ids = {sid for sid in session_ids if sid}
    if not clean_ids:
        return set()
    try:
        if not (get_hermes_home() / "state.db").exists():
            return set()
        from persistence_assembly import open_persistence_reader  # health: allow PLC0415 -- lazy persistence import avoids loading sqlite store at module import

        with open_persistence_reader(get_hermes_home()) as store:
            return {sid for sid in clean_ids if _session_ended(store, sid)}
    except Exception:
        logger.debug("Could not read session state for job reaping", exc_info=True)
        return set()


def _session_ended(store: Any, session_id: str) -> bool:
    for _ in range(32):
        row = store.sessions.get(session_id)
        if row is None or row.ended_at is None:
            return False
        if row.end_reason != "compression":
            return True
        tip = store.lineage.resolve_resume_target(session_id)
        if not tip or tip == session_id:
            return False
        session_id = tip
    return False
