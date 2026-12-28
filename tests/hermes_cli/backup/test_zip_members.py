"""ZIP member writing in full backups: legacy mtimes and entries that vanish mid-walk.

``ZipFile.write`` refuses pre-1980 timestamps (a restored browser profile had 19 files dated
1979-12-31) and live files can disappear between the walk and the read (cron output rotation,
atomic replaces). Either used to mark the whole archive incomplete, so ``create_pre_update_backup``
reported "Backup skipped" and left an ``.incomplete.zip`` behind. The bytes are what the backup
exists for: clamp the date and archive the member; skip a vanished entry without failing.
"""

import os
import zipfile
from argparse import Namespace
from pathlib import Path

from hermes_cli.backup import _write_full_zip_backup


def test_pre1980_timestamp_clamped_and_archived(tmp_path, monkeypatch):
    """A pre-1980 mtime is clamped to the ZIP epoch, not skipped: the bytes still land."""
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    (hermes_home / "config.yaml").write_text("model: test\n")

    # Create a file with epoch timestamp (1970-01-01)
    old_file = hermes_home / "ancient.txt"
    old_file.write_text("old data")
    os.utime(old_file, (0, 0))

    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    out_zip = tmp_path / "out.zip"
    args = Namespace(output=str(out_zip))

    from hermes_cli.backup import run_backup
    assert run_backup(args) is True

    # Zip is complete: the legacy-timestamp file is present with a clamped date.
    with zipfile.ZipFile(out_zip, "r") as zf:
        names = zf.namelist()
        assert "config.yaml" in names
        assert "ancient.txt" in names
        info = zf.getinfo("ancient.txt")
        assert tuple(info.date_time[:3]) == (1980, 1, 1)
        assert zf.read("ancient.txt") == b"old data"


def test_automatic_backup_ignores_file_gone_between_walk_and_read(tmp_path, monkeypatch):
    """A file that vanishes after the scan (cron rotation, atomic replace) is not a failure."""
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    (hermes_home / "config.yaml").write_bytes(b"model: test\n")
    (hermes_home / "rotating.txt").write_bytes(b"gone soon\n")
    archive = tmp_path / "automatic.zip"

    real_write = zipfile.ZipFile.write

    def vanishing_write(self, filename, arcname=None, *a, **kw):
        if str(arcname) == "rotating.txt":
            raise FileNotFoundError(2, "No such file or directory", str(filename))
        return real_write(self, filename, arcname, *a, **kw)

    monkeypatch.setattr(zipfile.ZipFile, "write", vanishing_write)

    assert _write_full_zip_backup(archive, hermes_home) == archive
    assert not (tmp_path / "automatic.incomplete.zip").exists()
    with zipfile.ZipFile(archive) as zf:
        assert "rotating.txt" not in zf.namelist()
        assert zf.read("config.yaml") == b"model: test\n"


def test_post2107_timestamp_clamped_and_archived(tmp_path, monkeypatch):
    """A post-2107 mtime raises struct.error in ZipFile.write (not ValueError) and must clamp to 2107."""
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    (hermes_home / "config.yaml").write_text("model: test\n")

    future_file = hermes_home / "future.txt"
    future_file.write_text("future data")
    # 2128-06-11 UTC: overflows DOS 7-bit year field (1980..2107).
    os.utime(future_file, (5_000_000_000, 5_000_000_000))

    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    out_zip = tmp_path / "out.zip"
    from hermes_cli.backup import run_backup

    assert run_backup(Namespace(output=str(out_zip))) is True
    with zipfile.ZipFile(out_zip, "r") as zf:
        assert "future.txt" in zf.namelist()
        info = zf.getinfo("future.txt")
        assert tuple(info.date_time[:3]) == (2107, 12, 31)
        assert info.file_size == len(b"future data")
        assert zf.read("future.txt") == b"future data"

    auto_zip = tmp_path / "automatic.zip"
    assert _write_full_zip_backup(auto_zip, hermes_home) == auto_zip
    assert not (tmp_path / "automatic.incomplete.zip").exists()
    with zipfile.ZipFile(auto_zip, "r") as zf:
        assert tuple(zf.getinfo("future.txt").date_time[:3]) == (2107, 12, 31)
        assert zf.read("future.txt") == b"future data"


def test_unrelated_struct_error_on_normal_mtime_still_propagates(tmp_path, monkeypatch):
    """Only a post-2107 timestamp triggers the struct.error clamp fallback."""
    import struct
    from hermes_cli.backup_restore import _write_zip_member

    normal = tmp_path / "normal.txt"
    normal.write_bytes(b"ok")

    def boom(self, filename, arcname=None, *a, **kw):
        raise struct.error("unrelated pack failure")

    monkeypatch.setattr(zipfile.ZipFile, "write", boom)
    with zipfile.ZipFile(tmp_path / "out.zip", "w") as zf:
        import pytest
        with pytest.raises(struct.error, match="unrelated pack failure"):
            _write_zip_member(zf, normal, "normal.txt")
