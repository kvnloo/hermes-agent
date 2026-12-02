"""Lap timer for the turn stages agent.log does not otherwise time.

Model calls, tool calls and compaction each log their own duration. The time between them
(turn setup, request prep after a tool round) did not, so a log reader could not say where a
short turn's wall time went. A :class:`StageClock` books every second since its last restart
under a named lap, and :meth:`StageClock.flush` renders them as one log suffix whose
``total_ms`` ends at the log line's own timestamp.
"""

from __future__ import annotations

import time
from typing import Callable


class StageClock:
    """Monotonic lap timer. ``lap(name)`` books the time since the previous lap (or restart)
    under ``name``; repeated names accumulate. Laps always sum to ``total_ms``."""

    __slots__ = ("_now", "_mark", "_start", "_laps")

    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        self._now = now
        self._laps: dict[str, float] = {}
        self._start = self._mark = now()

    def restart(self) -> None:
        """Drop the laps booked so far; the next lap starts now."""
        self._laps.clear()
        self._start = self._mark = self._now()

    def lap(self, stage: str) -> None:
        now = self._now()
        self._laps[stage] = self._laps.get(stage, 0.0) + (now - self._mark)
        self._mark = now

    def flush(self, stage: str) -> str:
        """Book the time since the last lap under ``stage``, render every lap as
        ``<stage>_ms=<n>`` plus ``total_ms``, then restart."""
        self.lap(stage)
        total = self._mark - self._start
        text = " ".join([*(f"{name}_ms={secs * 1000:.0f}" for name, secs in self._laps.items()),
                         f"total_ms={total * 1000:.0f}"])
        self._laps = {}
        self._start = self._mark  # no clock read: the next flush starts where this one ended
        return text


def lap(agent, stage: str) -> None:
    """Book a lap on the agent's turn clock; a no-op before the turn started one."""
    clock = getattr(agent, "_stage_clock", None)
    if isinstance(clock, StageClock):
        clock.lap(stage)
