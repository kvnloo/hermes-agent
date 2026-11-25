"""A live process's provider-plugin frozen copy survives Hermes's own scratch prune.

Hermes points every process's TMPDIR at ``<home>/cache/scratch`` and prunes entries idle for 24 h there. A
gateway imports its provider plugins from a frozen copy and reads it for its whole life (a plugin's
``create_client`` may import part of its package lazily), so a prune that removes the copy breaks every later
``create_client`` with ``No module named '<module>'`` until a restart.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_OLD = 946684800

_CHILD = textwrap.dedent("""
    import json
    import sys

    sys.path.insert(0, sys.argv[1])
    from providers import get_provider_profile
    from providers import plugin_reload

    profile = get_provider_profile("prune-demo")
    print(json.dumps({"root": str(plugin_reload._snapshot_root)}), flush=True)
    sys.stdin.readline()  # the parent prunes scratch now
    try:
        result = {"value": profile.create_client(), "error": None}
    except ImportError as exc:
        result = {"value": None, "error": type(exc).__name__ + ": " + str(exc)}
    print(json.dumps(result), flush=True)
""")


def _write_plugin(plugin: Path) -> None:
    plugin.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text("name: prune-demo\nkind: model-provider\nversion: 1.0\n", encoding="utf-8")
    (plugin / "__init__.py").write_text(textwrap.dedent("""
        from providers import register_provider
        from providers.base import ProviderProfile

        class Profile(ProviderProfile):
            def create_client(self):
                from .lazy import value  # first use, long after discovery (like DirectSDK's create_client)
                return value

        register_provider(Profile(name="prune-demo", base_url="process://prune-demo",
                                  auth_type="external_process"))
    """), encoding="utf-8")
    (plugin / "lazy.py").write_text("value = 'v1'\n", encoding="utf-8")
    for path in plugin.iterdir():  # an install from long ago: copytree keeps these mtimes
        os.utime(path, (_OLD, _OLD))


def test_scratch_prune_keeps_live_process_provider_snapshot(tmp_path):
    from hermes_constants import prune_scratch_dir

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("plugins:\n  isolation: in-process\n", encoding="utf-8")
    _write_plugin(home / "plugins" / "prune-demo")
    scratch = home / "cache" / "scratch"
    scratch.mkdir(parents=True)
    env = {
        "PATH": os.environ.get("PATH", ""), "HOME": str(home), "HERMES_HOME": str(home),
        "HERMES_RUNTIME_DIR": str(home / "tools"),
        "TMPDIR": str(scratch), "TMP": str(scratch), "TEMP": str(scratch),
        "LANG": "C.UTF-8", "TZ": "UTC",
    }
    child = subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", _CHILD, str(_REPO)], cwd=_REPO, env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        ready = json.loads(child.stdout.readline() or "null")
        assert ready, child.stderr.read()
        # Everything in scratch not written since "now" is idle: the same verdict a 24 h-idle copy gets.
        removed = prune_scratch_dir(scratch, max_idle_hours=0)
        child.stdin.write("\n")
        child.stdin.flush()
        result = json.loads(child.stdout.readline() or "null")
        observation = {"ready": ready, "removed": removed, "result": result,
                       "snapshot_exists": Path(ready["root"]).is_dir()}
        assert result == {"value": "v1", "error": None}, observation
    finally:
        child.stdin.close()
        child.wait(timeout=30)
