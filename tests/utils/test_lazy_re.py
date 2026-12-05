"""lazy_compile defers re.compile to first use and then behaves like the compiled pattern."""
import re

from utils import lazy_re
from utils.lazy_re import LazyPattern, lazy_compile, real_pattern


def test_nothing_compiles_until_first_use(monkeypatch):
    calls = []
    real = re.compile
    monkeypatch.setattr(lazy_re.re, "compile", lambda *a: calls.append(a) or real(*a))
    rx = lazy_compile(r"lazy-(\d+)-probe", re.IGNORECASE)
    assert calls == []
    m = rx.search("x LAZY-42-probe")
    assert m is not None and m.group(1) == "42"
    assert rx.sub("n", "lazy-1-probe lazy-2-probe") == "n n"
    assert len(calls) == 1  # compiled once, then every attribute is served from the instance


def test_attributes_match_the_compiled_pattern():
    rx = lazy_compile(r"a(b)", re.IGNORECASE)
    compiled = re.compile(r"a(b)", re.IGNORECASE)
    assert (rx.pattern, rx.flags, rx.groups) == (compiled.pattern, compiled.flags, compiled.groups)
    assert [m.span() for m in rx.finditer("ab AB")] == [(0, 2), (3, 5)]


def test_real_pattern_gives_the_object_matches_point_at():
    rx = lazy_compile(r"q")
    m = rx.search("xq")
    assert isinstance(rx, LazyPattern)
    assert m is not None and m.re is real_pattern(rx)
    eager = re.compile(r"z")
    assert real_pattern(eager) is eager
