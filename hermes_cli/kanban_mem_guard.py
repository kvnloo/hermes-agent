"""macOS memory-pressure admission guard for the kanban dispatcher.

Replaces the late "swap > 85%" cliff with a dynamic admission controller:

* **Green**  - admit up to the configured ceiling (``kanban.max_in_progress``).
* **Yellow** - pause *heavy* spawns only (light/io cards keep flowing) and
  multiplicatively decrease the concurrency limit (AIMD).
* **Red**    - hold every new spawn and reap orphaned browser daemons.
  Running work is never killed.

Recovery is hysteretic: the limit only grows (additively) after
``GREEN_STREAK_TO_RECOVER`` consecutive green samples, and red only clears
after ``RED_CLEAR_STREAK`` consecutive non-red samples, so the controller does
not flap around a threshold.

Signals (all best-effort, fail open -> ``unknown`` -> no restriction):

* ``vm_stat``                       free + purgeable pages (reclaimable RAM)
* ``sysctl vm.swapusage``           swap used / total
* ``sysctl hw.memsize``             physical RAM
* ``memory_pressure``               kernel "free percentage" (+ the
  ``kern.memorystatus_vm_pressure_level`` sysctl when present)

Non-macOS hosts: every entry point is a no-op.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional, Sequence

_log = logging.getLogger(__name__)

GREEN, YELLOW, RED, UNKNOWN = "green", "yellow", "red", "unknown"

# --- thresholds (percent of physical RAM / swap) ---------------------------
RED_AVAIL_PCT = 8.0        # reclaimable RAM below this -> red
YELLOW_AVAIL_PCT = 18.0    # reclaimable RAM below this -> yellow
RED_SWAP_PCT = 92.0        # swap this full AND low RAM -> red
YELLOW_SWAP_PCT = 70.0     # swap this full -> yellow
SWAP_RED_AVAIL_PCT = 20.0  # swap-red only when RAM is also this tight
# kern.memorystatus_vm_pressure_level: 1 normal, 2 warn, 4 critical
KERNEL_WARN, KERNEL_CRITICAL = 2, 4

# --- AIMD / hysteresis ------------------------------------------------------
DEFAULT_CEILING = 64
MIN_LIMIT = 2
DECREASE_FACTOR = 0.5
INCREASE_STEP = 2
GREEN_STREAK_TO_RECOVER = 3
RED_CLEAR_STREAK = 2
MIN_EVAL_INTERVAL_S = 5.0   # several boards tick per sweep: sample once
REAP_INTERVAL_S = 300.0
PROBE_TIMEOUT_S = 3.0

HEAVY_TAGS = frozenset({"heavy", "local"})
LIGHT_TAGS = frozenset({"light", "io"})
_WORDS = "heavy|local|light|io"
# Explicit markers only: [heavy], #heavy, or a "tags: a, heavy" line. Bare
# prose ("the local branch") must not classify a card.
_BRACKET_RE = re.compile(rf"(?:\[|(?<![\w&])#)({_WORDS})(?![\w-])", re.I)
_TAGLINE_RE = re.compile(r"^\s*tags?\s*:\s*(.+)$", re.I | re.M)


# ---------------------------------------------------------------------------
# Probes (pure parsers + thin subprocess shell)
# ---------------------------------------------------------------------------

def parse_vm_stat(text: str) -> Optional[dict]:
    """Parse ``vm_stat`` -> ``{page_size, free, purgeable}`` (pages), or None."""
    m = re.search(r"page size of (\d+) bytes", text)
    if not m:
        return None
    out = {"page_size": int(m.group(1))}
    for key, label in (("free", "Pages free"), ("purgeable", "Pages purgeable")):
        mm = re.search(rf"^{label}:\s+(\d+)\.?", text, re.M)
        out[key] = int(mm.group(1)) if mm else 0
    return out


def parse_swapusage(text: str) -> Optional[dict]:
    """Parse ``sysctl vm.swapusage`` -> ``{total_mb, used_mb}`` or None."""
    t = re.search(r"total = ([\d.]+)([MG])", text)
    u = re.search(r"used = ([\d.]+)([MG])", text)
    if not t or not u:
        return None

    def mb(v: str, unit: str) -> float:
        return float(v) * (1024.0 if unit == "G" else 1.0)

    return {"total_mb": mb(*t.groups()), "used_mb": mb(*u.groups())}


def parse_memory_pressure(text: str) -> Optional[float]:
    """Parse ``memory_pressure`` -> system-wide free percentage, or None."""
    m = re.search(r"free percentage:\s*([\d.]+)%", text)
    return float(m.group(1)) if m else None


def _run(argv: Sequence[str]) -> Optional[str]:
    try:
        cp = subprocess.run(
            list(argv), capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=PROBE_TIMEOUT_S, check=False,
        )
    except Exception:
        return None
    return cp.stdout if cp.returncode == 0 else None


@dataclass(frozen=True)
class Sample:
    avail_pct: Optional[float]      # (free + purgeable) / physical RAM
    swap_pct: Optional[float]       # swap used / swap total (None if no swap)
    free_pct: Optional[float]       # memory_pressure's own number
    kernel_level: Optional[int]     # 1 / 2 / 4


def probe_macos(run: Callable[[Sequence[str]], Optional[str]] = _run) -> Optional[Sample]:
    """Collect one sample. ``run`` is injectable so tests fake probe output."""
    vm = parse_vm_stat(run(["vm_stat"]) or "")
    memsize_txt = (run(["sysctl", "-n", "hw.memsize"]) or "").strip()
    swap = parse_swapusage(run(["sysctl", "vm.swapusage"]) or "")
    free_pct = parse_memory_pressure(run(["memory_pressure"]) or "")
    lvl_txt = (run(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"]) or "").strip()

    avail_pct = None
    if vm and memsize_txt.isdigit() and int(memsize_txt) > 0:
        reclaim = (vm["free"] + vm["purgeable"]) * vm["page_size"]
        avail_pct = 100.0 * reclaim / int(memsize_txt)
    swap_pct = None
    if swap and swap["total_mb"] > 0:
        swap_pct = 100.0 * swap["used_mb"] / swap["total_mb"]
    kernel_level = int(lvl_txt) if lvl_txt.isdigit() else None
    if avail_pct is None and free_pct is None and kernel_level is None:
        return None
    return Sample(avail_pct, swap_pct, free_pct, kernel_level)


def classify(s: Optional[Sample]) -> str:
    """Raw (pre-hysteresis) level for one sample."""
    if s is None:
        return UNKNOWN
    # Best available "how much RAM is reclaimable" number: the tighter of the two.
    cands = [v for v in (s.avail_pct, s.free_pct) if v is not None]
    avail = min(cands) if cands else None
    swap = s.swap_pct
    if s.kernel_level is not None and s.kernel_level >= KERNEL_CRITICAL:
        return RED
    if avail is not None and avail < RED_AVAIL_PCT:
        return RED
    if (swap is not None and swap >= RED_SWAP_PCT
            and (avail is None or avail < SWAP_RED_AVAIL_PCT)):
        return RED
    if s.kernel_level is not None and s.kernel_level >= KERNEL_WARN:
        return YELLOW
    if avail is not None and avail < YELLOW_AVAIL_PCT:
        return YELLOW
    if swap is not None and swap >= YELLOW_SWAP_PCT:
        return YELLOW
    if avail is None and swap is None and s.kernel_level is None:
        return UNKNOWN
    return GREEN


# ---------------------------------------------------------------------------
# Heavy / light classification
# ---------------------------------------------------------------------------

def is_heavy_task(title: str = "", body: str = "", skills: Sequence[str] = ()) -> bool:
    """True when a card is tagged heavy/local. Light/io wins on conflict;
    untagged cards are light (they were never the memory hogs)."""
    tags: set[str] = {str(x).strip().lower() for x in (skills or ())}
    for text in (title or "", (body or "")[:4000]):
        tags.update(mm.group(1).lower() for mm in _BRACKET_RE.finditer(text))
        for line in _TAGLINE_RE.findall(text):
            tags.update(w.strip().lower() for w in re.split(r"[,\s]+", line))
    if tags & LIGHT_TAGS:
        return False
    return bool(tags & HEAVY_TAGS)


# ---------------------------------------------------------------------------
# Controller
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Admission:
    level: str            # green / yellow / red
    limit: int            # host-wide concurrency limit right now
    allow_heavy: bool
    allow_any: bool       # False in red: hold every new spawn


class MemAdmissionGuard:
    def __init__(
        self,
        *,
        probe: Callable[[], Optional[Sample]] = probe_macos,
        clock: Callable[[], float] = time.monotonic,
        reaper: Optional[Callable[[], object]] = None,
        platform: Optional[str] = None,
    ) -> None:
        self._probe = probe
        self._clock = clock
        self._reaper = reaper
        self._platform = platform if platform is not None else sys.platform
        self._lock = threading.Lock()
        self._limit: float = DEFAULT_CEILING
        self._level = GREEN
        self._green_streak = 0
        self._nonred_streak = 0
        self._last_eval: Optional[float] = None
        self._last_admission: Optional[Admission] = None
        self._last_reap: Optional[float] = None

    @property
    def enabled(self) -> bool:
        return self._platform == "darwin"

    def evaluate(self, running_total: int, ceiling: Optional[int]) -> Optional[Admission]:
        """Advance the controller (at most once per MIN_EVAL_INTERVAL_S) and
        return the admission decision, or None when the guard is a no-op."""
        if not self.enabled:
            return None
        ceil = int(ceiling) if ceiling and ceiling > 0 else DEFAULT_CEILING
        with self._lock:
            now = self._clock()
            if (self._last_eval is not None and self._last_admission is not None
                    and now - self._last_eval < MIN_EVAL_INTERVAL_S):
                return self._clamp(self._last_admission, ceil)
            try:
                raw = classify(self._probe())
            except Exception:
                _log.debug("mem guard probe failed", exc_info=True)
                raw = UNKNOWN
            self._last_eval = now
            if raw == UNKNOWN:           # fail open, leave state untouched
                self._last_admission = None
                return None
            self._step(raw, running_total, ceil)
            if self._level == RED:
                self._maybe_reap(now)
            lim = max(MIN_LIMIT, int(self._limit))
            self._last_admission = Admission(
                self._level, lim,
                allow_heavy=self._level == GREEN,
                allow_any=self._level != RED,
            )
            return self._clamp(self._last_admission, ceil)

    @staticmethod
    def _clamp(a: Admission, ceil: int) -> Admission:
        return Admission(a.level, min(a.limit, ceil), a.allow_heavy, a.allow_any)

    def _step(self, raw: str, running_total: int, ceil: int) -> None:
        self._limit = min(self._limit, ceil)
        if raw == RED:
            self._level = RED
            self._green_streak = 0
            self._nonred_streak = 0
            self._limit = MIN_LIMIT
            return
        self._nonred_streak += 1
        if self._level == RED:
            if self._nonred_streak < RED_CLEAR_STREAK:
                return                    # hysteresis: stay red
            self._level = YELLOW          # step down through yellow
        if raw == YELLOW:
            # Multiplicative decrease, anchored on what is actually live so a
            # high idle limit does not make the first cut a no-op.
            base = min(self._limit, max(running_total, MIN_LIMIT))
            self._limit = max(MIN_LIMIT, base * DECREASE_FACTOR)
            self._level = YELLOW
            self._green_streak = 0
            return
        # raw == GREEN
        self._green_streak += 1
        if self._green_streak >= GREEN_STREAK_TO_RECOVER:
            self._level = GREEN
            self._limit = min(ceil, self._limit + INCREASE_STEP)

    def _maybe_reap(self, now: float) -> None:
        if self._last_reap is not None and now - self._last_reap < REAP_INTERVAL_S:
            return
        self._last_reap = now
        try:
            reaper = self._reaper
            if reaper is None:
                from tools.browser_tool import _reap_orphaned_browser_sessions as reaper
            reaper()
        except Exception:
            _log.debug("mem guard orphan-browser reap failed", exc_info=True)


_GUARD = MemAdmissionGuard()


def admission(running_total: int, ceiling: Optional[int]) -> Optional[Admission]:
    """Process-wide entry point used by the dispatcher.

    ``HERMES_KANBAN_MEM_GUARD=off`` is an operator kill switch (and what the
    test suite sets so the host's real memory never leaks into results).
    """
    if os.environ.get("HERMES_KANBAN_MEM_GUARD", "").strip().lower() in (
            "0", "off", "false", "no"):
        return None
    return _GUARD.evaluate(running_total, ceiling)
