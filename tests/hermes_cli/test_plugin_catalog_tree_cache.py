"""The in-tree catalog's parsed entries persist across processes: a fresh process whose catalog files are
unchanged parses none of them, an edited or new file is parsed again, and racy-fresh files never persist."""

from __future__ import annotations

import os

import pytest

import hermes_cli.plugin_catalog as catalog


def _entry(name: str, description: str = "one") -> str:
    return f"name: {name}\nrepo: https://example.invalid/{name}\nsha: {'a' * 40}\ndescription: {description}\n"


def _settle(path, ns=1_600_000_000 * 10**9):
    """Give the file its own mtime (its ctime still moves with every write)."""
    os.utime(path, ns=(ns, ns))


@pytest.fixture(autouse=True)
def settled(monkeypatch):
    """Files here are seconds old; outside the racy window their signatures carry no content digest."""
    import utils.files

    monkeypatch.setattr(utils.files, "mtime_is_racy", lambda _ns: False)


def _fresh_process(monkeypatch):
    """What a new process starts with: an empty parse cache, nothing seeded yet."""
    monkeypatch.setattr(catalog, "_YAML_CACHE", {})
    monkeypatch.setattr(catalog, "_TREE_SEEDED", set())


@pytest.fixture
def parsed(monkeypatch):
    seen: list[str] = []
    real = catalog.yaml.safe_load
    monkeypatch.setattr(catalog.yaml, "safe_load", lambda text: seen.append(text) or real(text))
    return seen


def test_a_new_process_reuses_parsed_entries_and_reparses_only_the_edit(tmp_path, monkeypatch, parsed):
    root = tmp_path / "catalog"
    root.mkdir()
    for name in ("alpha", "beta", "gamma"):
        (root / f"{name}.yaml").write_text(_entry(name), encoding="utf-8")
        _settle(root / f"{name}.yaml")

    _fresh_process(monkeypatch)
    first = catalog.load_catalog(root)
    assert len(parsed) == 3

    _fresh_process(monkeypatch)
    parsed.clear()
    second = catalog.load_catalog(root)
    assert parsed == [] and second == first

    (root / "beta.yaml").write_text(_entry("beta", "two, edited"), encoding="utf-8")
    _settle(root / "beta.yaml", ns=1_600_000_100 * 10**9)
    (root / "delta.yaml").write_text(_entry("delta"), encoding="utf-8")
    _settle(root / "delta.yaml")
    _fresh_process(monkeypatch)
    parsed.clear()
    third = catalog.load_catalog(root)
    assert len(parsed) == 2
    assert {e.name: e.description for e in third} == {
        "alpha": "one", "beta": "two, edited", "delta": "one", "gamma": "one"}


def test_racy_fresh_files_are_never_persisted(tmp_path, monkeypatch, parsed):
    import utils.files

    monkeypatch.setattr(utils.files, "mtime_is_racy", lambda _ns: True)
    root = tmp_path / "catalog"
    root.mkdir()
    (root / "alpha.yaml").write_text(_entry("alpha"), encoding="utf-8")

    _fresh_process(monkeypatch)
    catalog.load_catalog(root)
    _fresh_process(monkeypatch)
    parsed.clear()
    catalog.load_catalog(root)
    assert len(parsed) == 1


def test_a_corrupt_tree_cache_falls_back_to_parsing(tmp_path, monkeypatch, parsed):
    root = tmp_path / "catalog"
    root.mkdir()
    (root / "alpha.yaml").write_text(_entry("alpha"), encoding="utf-8")
    _settle(root / "alpha.yaml")
    cache = catalog._tree_cache_path(root)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text("{not json", encoding="utf-8")

    _fresh_process(monkeypatch)
    assert [e.name for e in catalog.load_catalog(root)] == ["alpha"]
    assert len(parsed) == 1
    _fresh_process(monkeypatch)
    parsed.clear()
    assert [e.name for e in catalog.load_catalog(root)] == ["alpha"]
    assert parsed == []


def test_callers_get_their_own_copy_of_a_seeded_entry(tmp_path, monkeypatch, parsed):
    root = tmp_path / "catalog"
    root.mkdir()
    (root / "alpha.yaml").write_text(_entry("alpha"), encoding="utf-8")
    _settle(root / "alpha.yaml")
    _fresh_process(monkeypatch)
    catalog.load_catalog(root)
    _fresh_process(monkeypatch)
    first = catalog.load_catalog(root)
    first[0].description = "mutated by a caller"
    assert catalog.load_catalog(root)[0].description == "one"
