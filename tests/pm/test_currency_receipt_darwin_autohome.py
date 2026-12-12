"""macOS ``auto_home`` (``/home``) and ``-hosts`` (``/net``) must never be stat'ed by the currency receipt."""
import json
import os

import pytest

from pm import currency_receipt as cr

FOREIGN = ["/home/user/.local/bin/git", "/home/kvn/.kimi-code/bin/git", "/net/host/x", "/home", "//home/u/git"]


@pytest.fixture
def probes(monkeypatch):
    calls = []
    for name in ("_stat", "_lstat", "_readlink"):
        monkeypatch.setattr(cr, name, lambda p, *a, _n=name, **k: calls.append((_n, p)) or (_ for _ in ()).throw(OSError(2, "x")))
    monkeypatch.setitem(cr._OBSERVE, "f", cr._content)
    monkeypatch.setitem(cr._OBSERVE, "d", cr._listing)
    monkeypatch.setitem(cr._OBSERVE, "s", lambda p: cr._kind(p, follow=True))
    monkeypatch.setitem(cr._OBSERVE, "l", lambda p: cr._kind(p, follow=False))
    monkeypatch.setitem(cr._OBSERVE, "r", cr._link)
    return calls


@pytest.mark.parametrize("path", FOREIGN)
def test_automounted_on_darwin(monkeypatch, path):
    monkeypatch.setattr(cr.sys, "platform", "darwin")
    assert cr.automounted(path)


@pytest.mark.parametrize("path", ["/homebrew/x", "/Users/kvn/home/x", "/opt/net/x", "/usr/local/bin/git"])
def test_ordinary_paths_not_automounted(monkeypatch, path):
    monkeypatch.setattr(cr.sys, "platform", "darwin")
    assert not cr.automounted(path)


def test_linux_never_automounted(monkeypatch):
    monkeypatch.setattr(cr.sys, "platform", "linux")
    assert not cr.automounted("/home/user/.local/bin/git")


def _receipt(tmp_path, monkeypatch, platform, inputs):
    monkeypatch.setattr(cr, "receipt_path", lambda root: tmp_path / "receipt.json")
    monkeypatch.setattr(cr, "_identity", lambda root: {"format": 1, "platform": platform})
    (tmp_path / "receipt.json").write_text(json.dumps({"identity": {"format": 1, "platform": platform}, "inputs": inputs}))


@pytest.mark.parametrize("kind", ["f", "d", "s", "l", "r"])
def test_holds_false_without_touching_filesystem(tmp_path, monkeypatch, probes, kind):
    monkeypatch.setattr(cr.sys, "platform", "darwin")
    _receipt(tmp_path, monkeypatch, "darwin", [["s", str(tmp_path), None], [kind, "/home/user/.local/bin/git", "missing"]])
    assert cr.holds(tmp_path) is False
    assert probes == []


def test_holds_rejects_other_platform_before_any_stat(tmp_path, monkeypatch, probes):
    monkeypatch.setattr(cr.sys, "platform", "darwin")
    _receipt(tmp_path, monkeypatch, "linux", [["s", str(tmp_path), None]])
    assert cr.holds(tmp_path) is False
    assert probes == []


def test_recording_never_records_or_stats_automount_paths(monkeypatch, probes):
    monkeypatch.setattr(cr.sys, "platform", "darwin")
    recorded = cr.Recording()
    for path in FOREIGN:
        for kind in "fdslr":
            recorded.add(kind, path)
    assert recorded.inputs == {}
    assert probes == []


def test_write_refuses_automount_input(tmp_path, monkeypatch):
    monkeypatch.setattr(cr.sys, "platform", "darwin")
    recorded = cr.Recording()
    recorded.inputs[("s", "/home/user/.local/bin/git")] = "missing"
    monkeypatch.setattr(cr, "receipt_path", lambda root: tmp_path / "r.json")
    assert cr.write(tmp_path, recorded) is False
    assert not (tmp_path / "r.json").exists()


def test_linux_still_records_home(monkeypatch, probes):
    monkeypatch.setattr(cr.sys, "platform", "linux")
    recorded = cr.Recording()
    recorded.add("s", "/home/user/.local/bin/git")
    assert ("s", "/home/user/.local/bin/git") in recorded.inputs
