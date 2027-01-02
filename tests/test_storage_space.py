"""The emergency disk reserve: real bytes held while there is room, given back when the disk fills."""

import shutil
import sqlite3
import zipfile
from argparse import Namespace
from collections import namedtuple
from pathlib import Path

import pytest

import storage_space
from storage_space import ensure_reserve, no_space_at, release_reserve, release_reserve_if_full

MB = 1 << 20
_Usage = namedtuple("_Usage", "total used free")


@pytest.fixture
def reserve(tmp_path, monkeypatch):
    root = tmp_path / "hermes-root"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    return root / ".disk_reserve"


def test_arming_writes_real_incompressible_bytes_and_release_gives_them_back(reserve):
    ensure_reserve(2)
    held = reserve.read_bytes()
    assert len(held) == 2 * MB
    assert len(set(held[:4096])) > 64  # not a sparse or zero-filled file a filesystem could shrink away
    assert release_reserve() and not reserve.exists() and not release_reserve()


def test_arming_never_takes_the_last_of_the_disk(reserve, monkeypatch):
    """A reserve released on a full disk must not come straight back and refill it."""
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: _Usage(100 * MB, 90 * MB, 10 * MB))
    ensure_reserve(2)
    assert list(reserve.parent.iterdir()) == []


def test_a_changed_size_replaces_the_reserve_and_zero_removes_it(reserve):
    ensure_reserve(1)
    ensure_reserve(2)
    assert reserve.stat().st_size == 2 * MB
    ensure_reserve(0)
    assert not reserve.exists()


def test_the_startup_check_goes_by_the_refused_write_not_by_the_free_space_reported(reserve, monkeypatch):
    """A user over quota is refused every write on a disk that reports gigabytes free."""
    ensure_reserve(1)
    assert not release_reserve_if_full() and reserve.exists()
    monkeypatch.setattr(storage_space, "no_space_at", lambda _root: True)
    assert release_reserve_if_full() and not reserve.exists()


def test_a_store_write_that_finds_the_disk_full_releases_the_reserve(reserve, caplog):
    """The first SQLITE_FULL in a running process frees the reserve so the writes after it have room."""
    from persistence import DiskFull
    from persistence.sqlite._backend import translated

    ensure_reserve(1)
    store = sqlite3.connect(reserve.parent / "full.db")
    store.execute("PRAGMA max_page_count = 2")
    with caplog.at_level("WARNING", logger="hermes_state"), pytest.raises(DiskFull), translated():
        store.execute("CREATE TABLE t (x)")
        store.execute("INSERT INTO t VALUES (zeroblob(1 << 20))")
    store.close()
    assert not reserve.exists()
    assert "emergency reserve" in caplog.text and "worktree prune --emergency" in caplog.text



@pytest.mark.parametrize("reader", ["schema_version_of", "table_names_of"])
def test_inspecting_another_file_keeps_the_current_roots_reserve(reserve, tmp_path, monkeypatch, reader):
    from persistence import DiskFull
    from persistence_assembly import open_store_admin

    def full(*args, **kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    ensure_reserve(1)
    path = tmp_path / "state.db"
    admin = open_store_admin(path, provider="sqlite")
    monkeypatch.setattr(sqlite3, "connect", full)
    with pytest.raises(DiskFull):
        getattr(admin, reader)(path, timeout_s=1)
    assert reserve.exists()

def test_gateway_housekeeping_arms_the_reserve_at_the_root_profiles_configured_size(reserve):
    from gateway.run_housekeeping_disk import tend_reserve
    from hermes_cli.resource_limits import configured_disk_reserve_mb

    assert configured_disk_reserve_mb() == 16  # the documented default
    (reserve.parent / "config.yaml").write_text("runtime:\n  disk_reserve_mb: 1\n", encoding="utf-8")
    tend_reserve()
    assert reserve.stat().st_size == MB
    (reserve.parent / "config.yaml").write_text("runtime:\n  disk_reserve_mb: 0\n", encoding="utf-8")
    tend_reserve()
    assert not reserve.exists()


def test_gateway_housekeeping_outlives_an_unavailable_config_backend(reserve, monkeypatch):
    """``ConfigBackendUnavailable`` is a ``SystemExit``: the chore runner's ``except Exception`` lets it through."""
    from gateway.run_housekeeping_disk import tend_reserve
    from hermes_cli import resource_limits
    from hermes_cli.config_backend import ConfigBackendUnavailable

    def unavailable():
        raise ConfigBackendUnavailable("backend down")

    ensure_reserve(1)
    monkeypatch.setattr(resource_limits, "configured_disk_reserve_mb", unavailable)
    tend_reserve()
    assert reserve.exists()


def test_the_space_probe_says_no_for_a_writable_directory_and_for_a_missing_one(tmp_path):
    roomy = tmp_path / "roomy"
    roomy.mkdir()
    assert not no_space_at(roomy) and list(roomy.iterdir()) == []
    assert not no_space_at(tmp_path / "missing")


def test_the_reserve_stays_with_its_root_out_of_backups_and_clones(tmp_path, monkeypatch):
    """It is 16 MB of random bytes only the root's own release path manages: a backup would carry
    it on every run, and a --clone-all copy would hold it in a profile where nothing releases it."""
    from hermes_cli.backup import run_backup
    from hermes_cli.profiles import create_profile

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    root = tmp_path / ".hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    (root / "config.yaml").write_text("model: test\n", encoding="utf-8")
    ensure_reserve(1)
    assert (root / ".disk_reserve").exists()

    run_backup(Namespace(output=str(tmp_path / "backup.zip")))
    with zipfile.ZipFile(tmp_path / "backup.zip") as archive:
        assert "config.yaml" in archive.namelist()
        assert not [name for name in archive.namelist() if name.endswith(".disk_reserve")]
    clone = create_profile("coder", clone_all=True, no_alias=True)
    assert (clone / "config.yaml").exists() and not (clone / ".disk_reserve").exists()


@pytest.mark.real_disk_guard
class TestDiskAdmissionGate:
    """Shared pre-work disk-critical admission gate (#158790, #176805, #161296)."""

    @pytest.fixture(autouse=True)
    def _reset_gate(self):
        storage_space.reset_admission_cache()
        yield
        storage_space.reset_admission_cache()

    @staticmethod
    def _fake_volumes(monkeypatch, table):
        calls = []

        def sample(path):
            calls.append(str(path))
            return table[str(path)]

        monkeypatch.setattr(storage_space, "_volume_sample", sample)
        return calls

    def test_default_critical_tiers_and_large_volume_headroom(self, reserve, monkeypatch):
        gb = 1024
        # 425 MiB free on 460 GiB (>= 95% used AND < 1024 MiB headroom) -> critical.
        self._fake_volumes(monkeypatch, {"/vol/hermes": (1, 425, 460 * gb)})
        verdict = storage_space.storage_pressure(["/vol/hermes"], now=0.0)
        assert verdict["pressure"] == "critical"
        refusal = storage_space.disk_admission_refusal(["/vol/hermes"], now=0.0)
        assert refusal is not None and "425 MB free" in refusal and "worktree prune --emergency" in refusal

        # 20 GiB free on 460 GiB (95.7% used, ample headroom) -> ok under safe default.
        storage_space.reset_admission_cache()
        self._fake_volumes(monkeypatch, {"/vol/hermes": (1, 20 * gb, 460 * gb)})
        assert storage_space.storage_pressure(["/vol/hermes"], now=0.0)["pressure"] == "ok"
        assert storage_space.disk_admission_refusal(["/vol/hermes"], now=0.0) is None

    def test_configurable_mb_and_percent_floors_and_disable(self, reserve, monkeypatch):
        gb = 1024
        home = reserve.parent
        self._fake_volumes(monkeypatch, {str(home): (1, 1500, 100 * gb)})

        # Default (256 MB floor) admits 1500 MB free.
        assert storage_space.disk_admission_refusal([home], home=home, now=0.0) is None

        # Raising MB floor to 2048 fails closed immediately (mtime-invalidated config cache).
        (home / "config.yaml").write_text("runtime:\n  disk_critical_free_mb: 2048\n", encoding="utf-8")
        refusal = storage_space.disk_admission_refusal([home], home=home, now=1.0)
        assert refusal is not None and "below 2048 MB floor" in refusal

        # Explicit percent limit (90%) triggers at 98.5% used even when MB floor is disabled.
        (home / "config.yaml").write_text(
            "runtime:\n  disk_critical_free_mb: 0\n  disk_critical_used_percent: 90\n",
            encoding="utf-8",
        )
        refusal = storage_space.disk_admission_refusal([home], home=home, now=2.0)
        assert refusal is not None and "90% limit" in refusal

        # Disabling both thresholds admits cleanly.
        (home / "config.yaml").write_text(
            "runtime:\n  disk_critical_free_mb: false\n  disk_critical_used_percent: null\n",
            encoding="utf-8",
        )
        assert storage_space.disk_admission_refusal([home], home=home, now=3.0) is None

    def test_worst_volume_wins_dedups_by_device_and_fails_open_when_unreadable(self, reserve, monkeypatch):
        gb = 1024
        self._fake_volumes(
            monkeypatch,
            {
                "/vol/home": (1, 50 * gb, 460 * gb),
                "/vol/home2": (1, 50 * gb, 460 * gb),
                "/vol/scratch": (2, 100, 20 * gb),
            },
        )
        verdict = storage_space.storage_pressure(["/vol/home", "/vol/home2", "/vol/scratch"], now=0.0)
        assert verdict["pressure"] == "critical" and verdict["path"] == "/vol/scratch"

        storage_space.reset_admission_cache()
        self._fake_volumes(monkeypatch, {"/vol/broken": None})
        assert storage_space.storage_pressure(["/vol/broken"], now=0.0)["pressure"] == "unknown"
        assert storage_space.disk_admission_refusal(["/vol/broken"], now=0.0) is None

    def test_sample_cache_and_single_transition_logs(self, reserve, monkeypatch, caplog):
        gb = 1024
        table = {"/vol/home": (1, 100, 460 * gb)}
        calls = self._fake_volumes(monkeypatch, table)
        caplog.set_level("INFO", logger="storage_space")

        storage_space.storage_pressure(["/vol/home"], now=100.0)
        storage_space.storage_pressure(["/vol/home"], now=102.0)
        assert len(calls) == 1

        for tick in range(1, 4):
            storage_space.storage_pressure(["/vol/home"], now=100.0 + tick * 10.0)
        table["/vol/home"] = (1, 30 * gb, 460 * gb)
        storage_space.storage_pressure(["/vol/home"], now=200.0)

        messages = [r.getMessage() for r in caplog.records if r.name == "storage_space"]
        assert sum("deferred" in m for m in messages) == 1, messages
        assert sum("recovered" in m for m in messages) == 1, messages

    def test_critical_gate_does_not_disturb_disk_reserve(self, reserve):
        from storage_errors import is_disk_full_error

        ensure_reserve(1)
        assert reserve.exists() and reserve.stat().st_size == MB
        unreachable_mb = (shutil.disk_usage(reserve.parent).free // MB) + 1024
        (reserve.parent / "config.yaml").write_text(
            f"runtime:\n  disk_critical_free_mb: {unreachable_mb}\n", encoding="utf-8"
        )
        with pytest.raises(storage_space.DiskCriticalError) as exc_info:
            storage_space.require_disk_headroom(home=reserve.parent)
        assert is_disk_full_error(exc_info.value)
        assert reserve.exists() and reserve.stat().st_size == MB
        assert release_reserve() and not reserve.exists()
