"""utils.cached_safe_load_text: plugin-manifest YAML parsed once per distinct text across processes."""
import datetime
import json

import pytest

import utils.files as files
from utils import cached_safe_load_text


@pytest.fixture
def fresh(monkeypatch, tmp_path):
    """A clean in-process memo pointed at a cache file under tmp_path; counts real parses."""
    cache = tmp_path / "cache" / "parses.json"
    monkeypatch.setattr(files, "_TEXT_PARSES", {})
    monkeypatch.setattr(files, "_TEXT_PARSE_STATE", {"loaded": False, "dirty": 0, "path": None, "atexit": True})
    monkeypatch.setattr(files, "_text_parse_cache_path", lambda: cache)
    calls = []
    real = files.fast_safe_load

    def counting(text):
        calls.append(text)
        return real(text)

    monkeypatch.setattr(files, "fast_safe_load", counting)

    def new_process():
        monkeypatch.setattr(files, "_TEXT_PARSES", {})
        monkeypatch.setattr(files, "_TEXT_PARSE_STATE", {"loaded": False, "dirty": 0, "path": None, "atexit": True})

    return cache, calls, new_process


DOC = "name: demo\nkind: platform\nrequires_env:\n  - FOO_TOKEN\nenabled: yes\n"


def test_same_text_parses_once_and_matches_plain_load(fresh):
    _, calls, _ = fresh
    first = cached_safe_load_text(DOC)
    second = cached_safe_load_text(DOC)
    assert first == second == files.yaml.safe_load(DOC)
    assert first["enabled"] is True  # YAML 1.1 policy preserved
    assert len(calls) == 1


def test_every_call_returns_an_independent_copy(fresh):
    a = cached_safe_load_text(DOC)
    a["requires_env"].append("MUTATED")
    a["name"] = "x"
    b = cached_safe_load_text(DOC)
    assert b["requires_env"] == ["FOO_TOKEN"] and b["name"] == "demo"


def test_edited_text_is_a_miss(fresh):
    _, calls, _ = fresh
    cached_safe_load_text(DOC)
    edited = DOC.replace("FOO_TOKEN", "BAR_TOKEN")
    assert cached_safe_load_text(edited)["requires_env"] == ["BAR_TOKEN"]
    assert len(calls) == 2


def test_persists_across_processes(fresh):
    cache, calls, new_process = fresh
    cached_safe_load_text(DOC)
    files.flush_text_parse_cache()
    assert cache.is_file()
    new_process()
    assert cached_safe_load_text(DOC)["name"] == "demo"
    assert len(calls) == 1


def test_flush_merges_with_other_processes(fresh):
    cache, calls, new_process = fresh
    cached_safe_load_text(DOC)
    files.flush_text_parse_cache()
    new_process()
    other = "name: other\n"
    cached_safe_load_text(other)
    files.flush_text_parse_cache()
    assert len(json.loads(cache.read_text())) == 2


def test_non_json_exact_results_are_not_stored(fresh):
    _, calls, _ = fresh
    doc = "when: 2026-12-04\n1: one\n"
    out = cached_safe_load_text(doc)
    assert out["when"] == datetime.date(2026, 12, 4) and out[1] == "one"
    cached_safe_load_text(doc)
    assert len(calls) == 2
    assert files._TEXT_PARSES == {}


def test_parse_errors_are_not_cached(fresh):
    _, calls, _ = fresh
    bad = "a: [unclosed\n"
    for _ in range(2):
        with pytest.raises(files.yaml.YAMLError):
            cached_safe_load_text(bad)
    assert len(calls) == 2


def test_corrupt_cache_file_falls_back_to_parsing(fresh):
    cache, calls, _ = fresh
    cache.parent.mkdir(parents=True)
    cache.write_text("{not json")
    assert cached_safe_load_text(DOC)["name"] == "demo"
    assert len(calls) == 1


def test_large_documents_bypass_the_memo(fresh, monkeypatch):
    _, calls, _ = fresh
    monkeypatch.setattr(files, "_TEXT_PARSE_MAX_DOC", 10)
    cached_safe_load_text(DOC)
    cached_safe_load_text(DOC)
    assert len(calls) == 2 and files._TEXT_PARSES == {}
