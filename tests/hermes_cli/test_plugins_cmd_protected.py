"""A plugin whose manifest says ``protected:`` cannot be disabled by accident.

A scripted cleanup ran ``hermes -p <profile> plugins disable leave-no-trace`` across 16
profiles; the safety guard stayed off for 10 hours and nothing failed loudly. Disabling a
protected plugin now exits 1 and leaves config untouched unless ``--force`` is passed.
"""
import pytest
import hermes_yaml as yaml

from tests.hermes_cli.plugin_worker_support import (
    plugin_world as plugin_world,  # noqa: PLC0414 -- the self-alias is load-bearing: it suppresses F811 for the pytest fixture parameter shadowing this import
    isolated_python as isolated_python,  # noqa: PLC0414 -- the self-alias is load-bearing: it suppresses F811 for the pytest fixture parameter shadowing this import
)


def _install(world, name, manifest_extra=""):
    directory = world.home / "plugins" / name
    directory.mkdir(parents=True)
    (directory / "plugin.yaml").write_text(f"name: {name}\nversion: 0.1.0\n{manifest_extra}", encoding="utf-8")
    (directory / "__init__.py").write_text("def register(ctx):\n    pass\n", encoding="utf-8")
    (world.home / "config.yaml").write_text(
        yaml.safe_dump({"plugins": {"enabled": [name], "disabled": []}}), encoding="utf-8")


def test_disable_refuses_protected_plugin(plugin_world, capsys):
    _install(plugin_world, "guard-fixture", 'protected: "refuses cache-busting sleeps"\n')
    before = (plugin_world.home / "config.yaml").read_bytes()
    with pytest.raises(SystemExit) as exc:
        plugin_world.command("disable", name="guard-fixture")
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "protected" in out and "refuses cache-busting sleeps" in out and "--force" in out
    assert (plugin_world.home / "config.yaml").read_bytes() == before


def test_force_disables_protected_plugin(plugin_world):
    _install(plugin_world, "guard-fixture", "protected: true\n")
    plugin_world.command("disable", name="guard-fixture", force=True)
    assert plugin_world.enabled() == []


def test_unprotected_plugin_disables_without_force(plugin_world):
    _install(plugin_world, "plain-fixture")
    plugin_world.command("disable", name="plain-fixture")
    assert plugin_world.enabled() == []
