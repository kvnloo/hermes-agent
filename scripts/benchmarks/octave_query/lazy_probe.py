"""Diagnostic only: a single live ABBA block, not the candidate from the Octave run."""

import json
import os
import sys
import tempfile
from pathlib import Path

import bench
from trials import exercise


def probe(src):
    original = bench.HERMES
    with tempfile.TemporaryDirectory(prefix="octlazy-", dir=bench.TMP) as wd:
        launcher = Path(wd) / "hermes"
        proof = Path(wd) / "origin"
        for lazy in [False, True, True, False]:
            mod = (
                src if lazy else Path(os.environ["OCTAVE_HERMES_REPO"]).resolve()
            ) / "tools"
            prelude = f"""import tools, atexit
tools.__path__.insert(0, {json.dumps(str(mod))})
def check_env_import():
    module = sys.modules.get("tools.code_execution_env")
    with open({json.dumps(str(proof))}, "a") as f:
        print(module.__file__ if module else "none", file=f)
        print(int("tools.terminal_tool" in sys.modules),file=f)
        print(len(sys.modules),file=f)
atexit.register(check_env_import)
"""
            script = original.read_text()
            token = "from hermes_cli.main import main"
            assert script.count(token) == 1
            launcher.write_text(script.replace(token, prelude + token))
            launcher.chmod(0o700)
            proof.write_text("")
            try:
                bench.HERMES = launcher
                r = exercise("transport", "read", -224411)
                path, terminal, n = proof.read_text().splitlines()
                f = {
                    k: r[k]
                    for k in [
                        "passed",
                        "tools",
                        "prompt_tag",
                        "tool_names",
                        "cpu_ms",
                        "wall_ms",
                        "rss_mib",
                        "clean_payload",
                    ]
                }
                f.update(
                    patched=lazy,
                    loaded_terminal=bool(int(terminal)),
                    modules=int(n),
                    origin_ok=path == str(mod / "code_execution_env.py"),
                )
                print(json.dumps(f), flush=True)
                if not f["origin_ok"] or not f["passed"]:
                    raise SystemExit(2)
            finally:
                bench.HERMES = original


if __name__ == "__main__":
    bench.require_live()
    probe(Path(sys.argv[1]).resolve())
