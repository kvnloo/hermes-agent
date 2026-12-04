"""Bound a long-lived dashboard's memory footprint.

Measured 12-03 (dashboard-memprobe.log): the traced Python heap stayed ~130-150 MB while the
process footprint climbed from 193 MB to 1 GB+ during a phone session (8 chat resumes of
120-600 message transcripts in one burst), and it did not fall when those sessions were torn
down (8 -> 2). The growth is freed-but-retained heap (libmalloc "Malloc Small" 28% fragmented
plus untagged arenas), not live Python objects, so it never comes back on its own. Over
2 days the previous process reached 12 GB, most of it swapped, which pushed system swap
past the dispatcher's 85% gate and stalled every kanban spawn (20:13-20:39).

Every ``HERMES_DASHBOARD_MEMGUARD_S`` seconds (default 60) this guard:
  1. runs gc and asks libmalloc to return free pages to the OS (malloc_zone_pressure_relief);
  2. if the physical footprint is still above ``HERMES_DASHBOARD_MAX_FOOTPRINT_MB``
     (default 2048) and no chat turn is running, sends itself SIGTERM. The exit-flush handler
     saves dirty sessions; launchd (KeepAlive) starts a fresh process, and clients resume
     through the WS replay path.
Set ``HERMES_DASHBOARD_MEMGUARD=0`` to disable. Darwin only (no-op elsewhere).
"""
from __future__ import annotations

import ctypes
import logging
import os
import signal
import sys
import threading
import time

logger = logging.getLogger(__name__)

_RUSAGE_INFO_V2 = 2
_PHYS_FOOTPRINT_OFFSET = 72  # rusage_info_v2: uuid[16] + 7 x uint64, then ri_phys_footprint


def _libc():
    return ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)


def phys_footprint_bytes(libc=None) -> int:
    libc = libc or _libc()
    buf = ctypes.create_string_buffer(512)
    if libc.proc_pid_rusage(os.getpid(), _RUSAGE_INFO_V2, buf) != 0:
        return -1
    return int.from_bytes(buf.raw[_PHYS_FOOTPRINT_OFFSET:_PHYS_FOOTPRINT_OFFSET + 8], "little")


def _turn_running() -> bool:
    try:
        from tui_gateway import server as srv
        return any(isinstance(s, dict) and s.get("running") for s in list(srv._sessions.values()))
    except Exception:
        return True  # unknown: never recycle blind


def relieve(libc) -> tuple[int, int]:
    import gc

    before = phys_footprint_bytes(libc)
    gc.collect()
    try:
        libc.malloc_zone_pressure_relief.restype = ctypes.c_size_t
        libc.malloc_zone_pressure_relief.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        libc.malloc_zone_pressure_relief(None, 0)
    except Exception:
        pass
    return before, phys_footprint_bytes(libc)


def _loop(every: float, limit: int) -> None:
    libc = _libc()
    over_since = None
    while True:
        time.sleep(every)
        try:
            before, after = relieve(libc)
            if before - after > 32 * 1024 * 1024:
                logger.info("dashboard memguard: pressure relief %d MB -> %d MB", before >> 20, after >> 20)
            if after <= limit:
                over_since = None
                continue
            over_since = over_since or time.monotonic()
            if _turn_running() and time.monotonic() - over_since < 30 * 60:
                continue  # let an in-flight turn finish (bounded wait)
            logger.warning(
                "dashboard memguard: footprint %d MB > limit %d MB after relief; recycling (launchd restarts)",
                after >> 20, limit >> 20)
            os.kill(os.getpid(), signal.SIGTERM)
            return
        except Exception:
            logger.debug("dashboard memguard tick failed", exc_info=True)


def maybe_start() -> bool:
    if sys.platform != "darwin" or os.environ.get("HERMES_DASHBOARD_MEMGUARD", "1") == "0":
        return False
    every = float(os.environ.get("HERMES_DASHBOARD_MEMGUARD_S", "60"))
    limit = int(float(os.environ.get("HERMES_DASHBOARD_MAX_FOOTPRINT_MB", "2048")) * 1024 * 1024)
    threading.Thread(target=_loop, args=(every, limit), name="dashboard-memguard", daemon=True).start()
    return True
