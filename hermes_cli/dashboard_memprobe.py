"""Opt-in memory probe for a long-lived dashboard (HERMES_DASHBOARD_MEMPROBE=1).

Every HERMES_DASHBOARD_MEMPROBE_S seconds (default 120) appends one block to
<HERMES_HOME>/logs/dashboard-memprobe.log: RSS, thread names, live tui_gateway
sessions (with message counts and transport state), replay-ring bytes, and the
top tracemalloc growth sites since the previous sample. Off by default; costs
nothing unless the env var is set.
"""
from __future__ import annotations

import os
import threading
import time


def _rss_mb() -> float:
    try:
        import resource
        import sys
        r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return r / (1024 * 1024) if sys.platform == "darwin" else r / 1024
    except Exception:
        return -1.0


def _session_lines() -> list[str]:
    out: list[str] = []
    try:
        from tui_gateway import server as srv
        sessions = dict(srv._sessions)
        out.append(f"sessions={len(sessions)}")
        for sid, s in list(sessions.items())[:40]:
            agent = s.get("agent")
            msgs = getattr(agent, "_session_messages", None) or getattr(agent, "messages", None) or s.get("history") or []
            try:
                n = len(msgs)
            except Exception:
                n = -1
            out.append(
                f"  {sid[:24]} msgs={n} running={bool(s.get('running'))} "
                f"transport={type(s.get('transport')).__name__} clients={len(s.get('clients') or ())} "
                f"idle_s={int(time.time() - float(s.get('last_active') or 0))}"
            )
    except Exception as exc:  # pragma: no cover - diagnostic only
        out.append(f"sessions=? ({exc!r})")
    try:
        from tui_gateway import event_replay as er
        out.append(f"replay_bytes={er._replay_total_bytes} rings={len(er._replay_buffers)} forgotten={len(er._replay_forgotten)}")
    except Exception as exc:
        out.append(f"replay=? ({exc!r})")
    return out


def _loop(path: str, every: float) -> None:
    import gc
    import tracemalloc

    if not tracemalloc.is_tracing():
        tracemalloc.start(int(os.environ.get("HERMES_DASHBOARD_MEMPROBE_FRAMES", "8")))
    prev = None
    while True:
        time.sleep(every)
        try:
            gc.collect()
            snap = tracemalloc.take_snapshot().filter_traces((
                tracemalloc.Filter(False, tracemalloc.__file__),
                tracemalloc.Filter(False, "<frozen importlib._bootstrap>"),
            ))
            cur, _peak = tracemalloc.get_traced_memory()
            lines = [
                f"=== {time.strftime('%H:%M:%S')} maxrss_mb={_rss_mb():.0f} traced_mb={cur / 1e6:.1f} "
                f"threads={threading.active_count()}",
            ]
            names: dict[str, int] = {}
            for t in threading.enumerate():
                key = t.name.rstrip("0123456789-_ ")
                names[key] = names.get(key, 0) + 1
            lines.append("threads: " + ", ".join(f"{k}x{v}" for k, v in sorted(names.items(), key=lambda kv: -kv[1])))
            lines += _session_lines()
            if prev is not None:
                for st in snap.compare_to(prev, "traceback")[:6]:
                    if st.size_diff <= 0:
                        continue
                    lines.append(f"+{st.size_diff // 1024}KB n+{st.count_diff} (total {st.size // 1024}KB)")
                    for fr in st.traceback.format()[-10:]:
                        lines.append("    " + fr.strip()[:180])
            prev = snap
            with open(path, "a", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
        except Exception as exc:  # pragma: no cover - diagnostic only
            try:
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(f"probe error {exc!r}\n")
            except OSError:
                pass


def maybe_start() -> bool:
    if os.environ.get("HERMES_DASHBOARD_MEMPROBE") != "1":
        return False
    from hermes_constants import get_hermes_home

    path = str(get_hermes_home() / "logs" / "dashboard-memprobe.log")
    every = float(os.environ.get("HERMES_DASHBOARD_MEMPROBE_S", "120"))
    threading.Thread(target=_loop, args=(path, every), name="dashboard-memprobe", daemon=True).start()
    return True
