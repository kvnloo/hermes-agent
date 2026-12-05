"""A streamed turn keeps one fanout writer per viewer instead of one thread per token.

``FanoutTransport._drain`` used to exit as soon as a peer's mailbox was empty, so when the
writer kept up with a token stream every token started a new thread. An attached dashboard
viewer then spawned dozens of short-lived threads per second during a turn.
"""

import time

from tests.waiting import wait_until
from tui_gateway.transport import FanoutTransport


class _RecordingTransport:
    def __init__(self):
        self.frames = []

    def write(self, obj):
        self.frames.append(obj)
        return True

    def close(self):
        return None


def _count_writers(monkeypatch):
    started = []
    real_drain = FanoutTransport._drain

    def counted(self, peer):
        started.append(peer)
        return real_drain(self, peer)

    monkeypatch.setattr(FanoutTransport, "_drain", counted)
    return started


def _writers_idle(fanout):
    return not any(peer.writing for peer in fanout._peers)


def test_a_token_stream_to_a_viewer_reuses_one_writer(monkeypatch):
    started = _count_writers(monkeypatch)
    fanout = FanoutTransport()
    viewer = _RecordingTransport()
    fanout.attach(viewer)

    for i in range(40):
        fanout.write({"method": "event", "params": {"i": i}})
        wait_until(
            lambda n=i + 1: len(viewer.frames) == n,
            timeout=5,
            what=f"token {i} delivered",
        )
        time.sleep(0.005)  # health: allow HX013 -- token cadence is under test

    assert [f["params"]["i"] for f in viewer.frames] == list(range(40))
    assert len(started) <= 2, (
        f"{len(started)} writer threads started for one 40-token stream"
    )


def test_an_idle_writer_still_exits(monkeypatch):
    monkeypatch.setattr(FanoutTransport, "_DRAIN_LINGER_S", 0.05, raising=False)
    fanout = FanoutTransport()
    viewer = _RecordingTransport()
    fanout.attach(viewer)
    fanout.write({"method": "event", "params": {}})
    wait_until(lambda: _writers_idle(fanout), timeout=5, what="the idle writer exited")
    assert len(viewer.frames) == 1


def test_detaching_a_viewer_ends_its_writer_without_waiting_out_the_linger(monkeypatch):
    monkeypatch.setattr(FanoutTransport, "_DRAIN_LINGER_S", 60, raising=False)
    fanout = FanoutTransport()
    viewer = _RecordingTransport()
    fanout.attach(viewer)
    fanout.write({"method": "event", "params": {}})
    wait_until(lambda: len(viewer.frames) == 1, timeout=5, what="frame delivered")
    fanout.detach(viewer)
    wait_until(
        lambda: not fanout._peers, timeout=5, what="the detached viewer's writer exited"
    )
