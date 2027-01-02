"""Whether the disk has room, and the emergency reserve that keeps a full disk recoverable.

On a full disk Hermes cannot write a session row, a log line or a lock file, so it cannot start, say
why, or run the command that would free space. While there is room the gateway keeps one file of
real bytes in the Hermes root. Deleting a file still works on a full disk, so releasing the reserve
gives back enough room to start, record what happened and clean up.

Stdlib and ``hermes_constants`` only: every command runs ``release_reserve_if_full`` before anything else.
"""

from __future__ import annotations

import errno
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from hermes_constants import DISK_RESERVE_NAME, get_default_hermes_root, get_hermes_home, profile_cli_selector

logger = logging.getLogger(__name__)

NO_SPACE_ERRNOS = (errno.ENOSPC, errno.EDQUOT)  # a per-user quota is the same condition to the user
# Arm only while this many times the reserve is free: arming must never be what fills the disk, and a
# reserve released on a full disk stays released until space has really been freed.
_ARM_HEADROOM = 16
_BYTES_PER_MB = 1024 * 1024
DEFAULT_CRITICAL_FREE_MB = 256
DEFAULT_CRITICAL_USED_PERCENT = 95.0
DEFAULT_CRITICAL_HEADROOM_MB = 1024
_SAMPLE_TTL_SECONDS = 5.0
_UNSET = object()
_LEVEL_RANK = {"unknown": 0, "ok": 1, "critical": 2}
_sample_cache: dict[str, tuple[float, tuple[int, int, int] | None]] = {}
_config_cache: dict[str, tuple[tuple[int, int] | None, tuple[int | None, float | None]]] = {}
_announced_state: dict[str, str] = {}


class DiskCriticalError(OSError):
    """Pre-work admission refusal when a volume holding HERMES_HOME or temp space is critically low."""

    def __init__(self, detail: str, *, path: str | os.PathLike | None = None) -> None:
        self.detail = detail
        super().__init__(errno.ENOSPC, detail, str(path) if path is not None else None)


def no_space_at(directory: str | os.PathLike) -> bool:
    """True when *directory*'s filesystem refuses a new file for lack of space.

    Neither the free-space figure nor the error a caller holds can answer this: a full APFS volume
    reports megabytes free, a user over quota sees the whole disk's free space, and a SQLite open that
    cannot build its shared-memory file says ``disk I/O error`` or ``unable to open database file``,
    never ``disk full``. A missing or read-only directory answers False: a different failure with a
    different fix. No fsync: the block (and the quota) is reserved by the write, so that is what fails."""
    try:
        with tempfile.NamedTemporaryFile(prefix=".space-probe-", dir=directory, buffering=0) as probe:
            probe.write(b"\0" * 4096)  # ext4 hands out an empty inode on a full disk; a data block is the test
    except OSError as exc:
        return exc.errno in NO_SPACE_ERRNOS
    return False


def _reserve() -> Path:
    return get_default_hermes_root() / DISK_RESERVE_NAME  # one per root: its profiles share the filesystem


def release_reserve() -> bool:
    """Delete the reserve; True when there was one."""
    try:
        _reserve().unlink()
    except OSError:
        return False
    return True


def release_reserve_if_full() -> bool:
    """Release the reserve when the disk under it, or the user's quota on it, is full."""
    path = _reserve()
    return path.exists() and no_space_at(path.parent) and release_reserve()


def ensure_reserve(megabytes: int) -> None:
    """Bring the reserve to *megabytes* (0 removes it). The bytes are random so a compressing
    filesystem cannot shrink them to nothing."""
    path, size = _reserve(), megabytes << 20
    if (path.stat().st_size if path.exists() else 0) == size:
        return
    release_reserve()
    try:
        if not size or shutil.disk_usage(path.parent).free < size * _ARM_HEADROOM:
            return
        with open(path, "wb") as reserve:
            reserve.writelines(os.urandom(1 << 20) for _ in range(megabytes))
    except OSError:  # no root yet, or the disk filled while arming: leave no partial file holding space
        release_reserve()


def _nearest_existing(path: Path) -> Path:
    current = path
    while not current.exists() and current.parent != current:
        current = current.parent
    return current


def _volume_sample(path: Path) -> tuple[int, int, int] | None:
    """``(st_dev, free_mb, total_mb)`` for *path*'s filesystem, or ``None`` when unreadable."""
    try:
        probe = _nearest_existing(path)
        dev = os.stat(probe).st_dev
        usage = shutil.disk_usage(probe)
    except OSError:
        return None
    if usage.total <= 0:
        return None
    return dev, usage.free // _BYTES_PER_MB, usage.total // _BYTES_PER_MB


def _cached_volume_sample(path: Path, clock: float) -> tuple[int, int, int] | None:
    key = str(path)
    cached = _sample_cache.get(key)
    if cached is not None and clock - cached[0] < _SAMPLE_TTL_SECONDS:
        return cached[1]
    sample = _volume_sample(path)
    _sample_cache[key] = (clock, sample)
    return sample


def _admission_paths(home: Path | None = None) -> list[Path]:
    """Volumes a turn writes to: HERMES_HOME (state.db, cron, logs) and the temp root."""
    paths: list[Path] = []
    try:
        paths.append(Path(home) if home is not None else get_hermes_home())
    except OSError:
        logger.debug("Disk admission gate: could not resolve HERMES_HOME", exc_info=True)
    try:
        paths.append(Path(tempfile.gettempdir()))
    except OSError:
        logger.debug("Disk admission gate: could not resolve temp directory", exc_info=True)
    return paths


def _admission_thresholds(home: Path | None = None) -> tuple[int | None, float | None]:
    """Configured ``(free_mb_floor, max_used_percent)`` for *home*, mtime-cached per config file."""
    target_home = Path(home) if home is not None else get_hermes_home()
    config_path = target_home / "config.yaml"
    key = str(config_path)
    try:
        st = os.stat(config_path)
        sig: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    cached = _config_cache.get(key)
    if cached is not None and cached[0] == sig:
        return cached[1]
    try:
        from hermes_cli.config_backend import ConfigBackendUnavailable
        from hermes_cli.resource_limits import configured_disk_admission_thresholds

        thresholds = configured_disk_admission_thresholds(home=target_home)
    except (ImportError, OSError):
        thresholds = (DEFAULT_CRITICAL_FREE_MB, None)
    except ConfigBackendUnavailable:
        thresholds = (DEFAULT_CRITICAL_FREE_MB, None)
    _config_cache[key] = (sig, thresholds)
    return thresholds


def _evaluate_volume(
    free_mb: int, total_mb: int, free_floor_mb: int | None, max_used_percent: float | None,
) -> tuple[str, float, str | None]:
    used_percent = round((1.0 - free_mb / total_mb) * 100.0, 1)
    if free_floor_mb is None and max_used_percent is None:
        return "ok", used_percent, None
    if free_floor_mb is not None and free_mb < free_floor_mb:
        return "critical", used_percent, f"{free_mb} MB free ({used_percent}% used), below {free_floor_mb} MB floor"
    if max_used_percent is not None and used_percent >= max_used_percent:
        return (
            "critical",
            used_percent,
            f"{used_percent}% used ({free_mb} MB free), at/above {max_used_percent:g}% limit",
        )
    if max_used_percent is None and free_floor_mb is not None:
        headroom = min(DEFAULT_CRITICAL_HEADROOM_MB, free_floor_mb * 4)
        if used_percent >= DEFAULT_CRITICAL_USED_PERCENT and free_mb < headroom:
            return (
                "critical",
                used_percent,
                f"{free_mb} MB free ({used_percent}% used), below {headroom} MB headroom",
            )
    return "ok", used_percent, None


def _note_transition(state_key: str, verdict: dict[str, Any]) -> None:
    """Emit one WARNING on entry to ``critical`` and one INFO on recovery."""
    level = str(verdict.get("pressure") or "unknown")
    if level == "unknown":
        return
    previous = _announced_state.get(state_key)
    _announced_state[state_key] = level
    if level == "critical" and previous != "critical":
        logger.warning(
            "Disk admission gate: %s (%s); new turns, cron runs and kanban workers are deferred until space is freed",
            verdict.get("path"),
            verdict.get("reason"),
        )
    elif previous == "critical" and level != "critical":
        logger.info(
            "Disk admission gate: %s recovered (%s MB free); new work resumes",
            verdict.get("path"),
            verdict.get("free_mb"),
        )


def storage_pressure(
    paths: list[str | os.PathLike] | None = None,
    *,
    home: str | os.PathLike | None = None,
    free_mb_floor: Any = _UNSET,
    max_used_percent: Any = _UNSET,
    now: float | None = None,
) -> dict[str, Any]:
    """Worst disk-admission verdict across *paths* (default: HERMES_HOME and temp root).

    Deduplicates volumes by ``st_dev``, caches raw volume samples briefly, and fails open to
    ``"unknown"`` when a volume cannot be read so a broken probe never bricks the host.
    """
    verdict: dict[str, Any] = {
        "pressure": "unknown", "free_mb": None, "total_mb": None,
        "used_percent": None, "path": None, "reason": None,
    }
    resolved_home = Path(home) if home is not None else None
    cfg_free, cfg_pct = _admission_thresholds(resolved_home)
    eff_free = cfg_free if free_mb_floor is _UNSET else free_mb_floor
    eff_pct = cfg_pct if max_used_percent is _UNSET else max_used_percent
    if eff_free is None and eff_pct is None:
        verdict["pressure"] = "ok"
        return verdict
    targets = _admission_paths(resolved_home) if paths is None else [Path(p) for p in paths]
    clock = time.monotonic() if now is None else now
    seen_devs: set[int] = set()
    for target in targets:
        sample = _cached_volume_sample(target, clock)
        if sample is None:
            continue
        dev, free_mb, total_mb = sample
        if dev in seen_devs:
            continue
        seen_devs.add(dev)
        level, used_pct, reason = _evaluate_volume(free_mb, total_mb, eff_free, eff_pct)
        if _LEVEL_RANK.get(level, 0) > _LEVEL_RANK.get(verdict["pressure"], 0):
            verdict = {
                "pressure": level, "free_mb": free_mb, "total_mb": total_mb,
                "used_percent": used_pct, "path": str(target), "reason": reason,
            }
    state_key = str(resolved_home) if resolved_home is not None else (str(targets[0]) if targets else "")
    _note_transition(state_key, verdict)
    return verdict


def disk_admission_refusal(
    paths: list[str | os.PathLike] | None = None,
    *,
    home: str | os.PathLike | None = None,
    now: float | None = None,
) -> str | None:
    """``None`` when new work may start, else a clear actionable refusal message."""
    verdict = storage_pressure(paths, home=home, now=now)
    if verdict["pressure"] != "critical":
        return None
    return (
        f"disk critical on {verdict['path']}: {verdict['reason']}. "
        f"Free disk space or run `hermes {profile_cli_selector()}worktree prune --emergency`."
    )


def require_disk_headroom(
    *,
    home: str | os.PathLike | None = None,
    paths: list[str | os.PathLike] | None = None,
    now: float | None = None,
) -> None:
    """Raise :class:`DiskCriticalError` when free space is below the critical admission floor."""
    refusal = disk_admission_refusal(paths, home=home, now=now)
    if refusal is not None:
        raise DiskCriticalError(refusal, path=home or get_hermes_home())


def reset_admission_cache() -> None:
    """Test seam: clear cached volume samples, config thresholds and logged transition state."""
    _sample_cache.clear()
    _config_cache.clear()
    _announced_state.clear()
