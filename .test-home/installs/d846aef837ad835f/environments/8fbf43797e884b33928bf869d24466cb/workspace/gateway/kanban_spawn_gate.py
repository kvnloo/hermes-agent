"""Synchronizes kanban claims with the restart-when-idle transition (t_730c3f59).

The hold #867 added was snapshotted once per tick on the event loop and then used by a dispatch
running in a thread across every board. A restart requested while that thread ran could still be
followed by claims and spawns, and the idle check could pass in the gap between a spawn and the
worker's owner admission. The gateway then drained and exited under a worker that had just been
claimed.

The gate closes the race with one lock, a temporary hold and a final close:

* A board dispatch claims only inside ``gate.board()``. Entering takes the lock: if the gate is
  closed the board runs with ``max_spawn=0`` (reclaim and promotion only), otherwise ``inflight`` is
  incremented. On exit, ``inflight`` is decremented and the cards the dispatch spawned are recorded
  as *awaiting admission*, under the same lock.
* A restart request holds new claims for a bounded window. If the gateway is still busy when
  it expires, claims resume without cancelling the request. At idle, ``close_if_idle()`` checks
  for in-flight claims and closes under the same lock, before the gateway begins shutdown.

So either a board entered before ``close()`` and is counted until its spawns are recorded, or it
entered after and cannot claim. A recorded card keeps the gateway busy until it is admitted as a
managed worker of this gateway (from then on ordinary active-work accounting holds the restart),
or for ``admission_grace_s`` at most. The grace covers an owner on another gateway; that worker
never needs this one to stay up.
"""
from __future__ import annotations

import contextlib
import threading
import time
from typing import Callable, Iterable, Iterator

DEFAULT_ADMISSION_GRACE_S = 120.0


class _BoardTick:
    __slots__ = ("allowed", "spawned")

    def __init__(self, allowed: bool):
        self.allowed = allowed
        self.spawned: list[str] = []


class KanbanSpawnGate:
    def __init__(self, *, admission_grace_s: float = DEFAULT_ADMISSION_GRACE_S,
                 clock: Callable[[], float] = time.monotonic):
        self._lock = threading.Lock()
        self._closed = False
        self._hold_until = float("-inf")
        self._inflight = 0
        self._awaiting: dict[str, float] = {}
        self._grace = admission_grace_s
        self._clock = clock

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed or self._clock() < self._hold_until

    def hold_for(self, seconds: float) -> None:
        """Pause new claims without changing tracking or reopening a final close."""
        with self._lock:
            self._hold_until = self._clock() + seconds

    def close(self) -> None:
        """No board that enters after this returns can claim. Idempotent; never reopens."""
        with self._lock:
            self._closed = True

    def close_if_idle(self, admitted: Callable[[str], bool]) -> bool:
        """Commit the handoff only if a board didn't enter since the gateway checked idle."""
        with self._lock:
            if self._inflight or self._prune(admitted):
                return False
            self._closed = True
            return True

    @contextlib.contextmanager
    def board(self, *, held: Callable[[], bool] = lambda: False) -> Iterator[_BoardTick]:
        """One board's dispatch. ``tick.allowed`` False means: run it with ``max_spawn=0``. Record the
        ids it spawned in ``tick.spawned`` before leaving."""
        with self._lock:
            allowed = not self._closed and self._clock() >= self._hold_until and not held()
            if allowed:
                self._inflight += 1
        tick = _BoardTick(allowed)
        try:
            yield tick
        finally:
            if allowed:
                with self._lock:
                    deadline = self._clock() + self._grace
                    for task_id in tick.spawned:
                        self._awaiting[task_id] = deadline
                    self._inflight -= 1

    def busy(self, admitted: Callable[[str], bool] = lambda _t: False) -> bool:
        """True while a claiming dispatch is in flight or a card it spawned awaits admission. One lock
        acquisition: a board leaving between two reads could otherwise hide its fresh spawns."""
        with self._lock:
            return self._inflight > 0 or bool(self._prune(admitted))

    def pending(self, admitted: Callable[[str], bool] = lambda _t: False) -> list[str]:
        with self._lock:
            return self._prune(admitted)

    def snapshot(self, admitted: Callable[[str], bool] = lambda _t: False) -> tuple[int, list[str]]:
        """``(boards claiming now, cards awaiting admission)``, read atomically."""
        with self._lock:
            return self._inflight, self._prune(admitted)

    def _prune(self, admitted: Callable[[str], bool]) -> list[str]:
        now = self._clock()
        for task_id in [t for t, deadline in self._awaiting.items() if now >= deadline or admitted(t)]:
            del self._awaiting[task_id]
        return sorted(self._awaiting)


def admitted_here(runner, task_id: str) -> bool:
    """A live managed worker of this gateway runs ``task_id``: active-work accounting holds it now."""
    from gateway.session_authorities import all_authorities
    try:
        authorities = list(all_authorities(runner))
    except Exception:
        return False  # unreadable: keep waiting out the grace, never assume admitted
    for authority in authorities:
        for worker in list(getattr(authority, "_managed_workers", {}).values()):
            card = getattr(worker, "kanban_card", None)
            if isinstance(card, dict) and card.get("task_id") == task_id and not worker.closed.is_set():
                return True
    return False


def spawned_task_ids(result) -> Iterable[str]:
    return [entry[0] for entry in (getattr(result, "spawned", None) or []) if entry]
