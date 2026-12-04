import signal

from hermes_cli import dashboard_memory_guard as g


def _run(monkeypatch, footprints, running):
    kills, sleeps = [], iter(range(len(footprints)))
    monkeypatch.setattr(g, "_libc", lambda: object())
    fp = iter(footprints)
    monkeypatch.setattr(g, "relieve", lambda libc: (0, next(fp)))
    monkeypatch.setattr(g, "_turn_running", lambda: running)
    monkeypatch.setattr(g.os, "kill", lambda pid, sig: kills.append(sig))

    def fake_sleep(_):
        try:
            next(sleeps)
        except StopIteration:
            raise KeyboardInterrupt

    monkeypatch.setattr(g.time, "sleep", fake_sleep)
    try:
        g._loop(1, 100)
    except KeyboardInterrupt:
        pass
    return kills


def test_recycles_when_over_limit_and_idle(monkeypatch):
    assert _run(monkeypatch, [50, 80, 150], running=False) == [signal.SIGTERM]


def test_waits_for_running_turn(monkeypatch):
    assert _run(monkeypatch, [150, 150, 150], running=True) == []


def test_under_limit_never_recycles(monkeypatch):
    assert _run(monkeypatch, [10, 99, 100], running=False) == []


def test_footprint_reads_real_value():
    import sys
    if sys.platform == "darwin":
        assert g.phys_footprint_bytes() > 1 << 20
