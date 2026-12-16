"""kanban.sqlite_sync: the configured PRAGMA synchronous level for kanban.db."""

import sqlite3

import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_constants import get_hermes_home


def _set_config(monkeypatch, value):
    """Point the config reader at a fixed kanban block."""
    monkeypatch.setattr(
        "hermes_cli.config.load_config_readonly",
        lambda: {"kanban": {"sqlite_sync": value}},
    )


@pytest.mark.parametrize(
    "configured,expected",
    [
        ("full", "FULL"),
        ("normal", "NORMAL"),
        ("off", "OFF"),
        ("extra", "EXTRA"),
        ("NORMAL", "NORMAL"),  # case-insensitive
        ("  normal  ", "NORMAL"),  # trimmed
        ("bogus", "FULL"),  # unknown falls back to the previous behaviour
        ("", "FULL"),
        (None, "FULL"),
    ],
)
def test_mode_mapping(monkeypatch, configured, expected):
    _set_config(monkeypatch, configured)
    assert kbc._sqlite_sync_mode() == expected


def test_default_when_key_absent(monkeypatch):
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: {"kanban": {}})
    assert kbc._sqlite_sync_mode() == "FULL"


def test_default_when_config_unreadable(monkeypatch):
    def boom():
        raise RuntimeError("config unreadable")

    monkeypatch.setattr("hermes_cli.config.load_config_readonly", boom)
    assert kbc._sqlite_sync_mode() == "FULL"


@pytest.mark.platforms("not macos")  # macOS floors at FULL
def test_connection_applies_configured_level(monkeypatch, tmp_path):
    """The value reaches a real connection, and the default stays FULL."""
    _set_config(monkeypatch, "normal")
    conn = kbc.connect(tmp_path / "kanban.db")
    try:
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
    finally:
        conn.close()

    _set_config(monkeypatch, "full")
    conn = kbc.connect(tmp_path / "kanban.db")
    try:
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
    finally:
        conn.close()


def _connected_level(tmp_path):
    conn = kbc.connect(tmp_path / "kanban.db")
    try:
        return conn.execute("PRAGMA synchronous").fetchone()[0]
    finally:
        conn.close()


@pytest.mark.platforms("not macos")
def test_unquoted_yaml_off_reaches_the_connection(tmp_path):
    """YAML loads a bare ``off`` as False; it must still mean OFF."""
    (get_hermes_home() / "config.yaml").write_text("kanban:\n  sqlite_sync: off\n", encoding="utf-8")
    assert _connected_level(tmp_path) == 0


@pytest.mark.platforms("macos")
def test_macos_refuses_to_go_below_full(monkeypatch, tmp_path):
    _set_config(monkeypatch, "normal")
    assert _connected_level(tmp_path) == 2
