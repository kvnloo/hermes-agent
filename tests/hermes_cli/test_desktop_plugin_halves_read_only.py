"""A package installed from a read-only tree (a Nix store path) still publishes its desktop half."""

import os

import pytest

from hermes_cli.desktop_plugin_halves import reconcile_desktop_halves

pytestmark = pytest.mark.platforms("posix")


@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root writes into read-only directories")
def test_a_read_only_package_publishes_its_desktop_half_and_leaves_no_staging(tmp_path):
    root, app_root = tmp_path / "hermes", tmp_path / "hermes" / "desktop-plugins"
    package = tmp_path / "store" / "media"
    (package / "desktop").mkdir(parents=True)
    (package / "plugin.yaml").write_text("name: media\n", encoding="utf-8")
    (package / "desktop" / "plugin.js").write_text("export default {}", encoding="utf-8")
    (root / "plugins").mkdir(parents=True)
    (root / "plugins" / "media").symlink_to(package, target_is_directory=True)
    read_only = [package / "desktop", package]
    for directory in read_only:
        directory.chmod(0o555)
    try:
        assert reconcile_desktop_halves(root, app_root) == [str(app_root / "media")]
        assert [entry.name for entry in app_root.iterdir()] == ["media"]
        assert (app_root / "media" / "plugin.js").is_file()
    finally:
        for directory in read_only:
            directory.chmod(0o755)
