"""Diagnostic only, outside timing. Attribute the installed CLI's remaining import load."""

import json
import re
import subprocess
import tempfile
from pathlib import Path

import bench
from trials import exercise


def profile(arm):
    original = bench.HERMES
    with tempfile.TemporaryDirectory(prefix="octprof-", dir=bench.TMP) as wd:
        launcher = Path(wd) / "hermes"
        src = original.read_text()
        assert src.count(" -I -c ") == 1
        launcher.write_text(src.replace(" -I -c ", " -I -X importtime -c "))
        launcher.chmod(0o700)
        timed = subprocess.run
        mods = []

        def track(*args, **kwargs):
            p = timed(*args, **kwargs)
            for line in p.stderr.splitlines():
                m = re.match(r"^import time:\s+(\d+)\s+\|\s+(\d+)\s+\|\s+(\S+)$", line)
                if m:
                    mods.append((int(m[1]), int(m[2]), m[3]))
            return p

        try:
            bench.HERMES = launcher
            subprocess.run = track
            r = exercise(arm, "read", -232323)
        finally:
            bench.HERMES = original
            subprocess.run = timed
        assert r["passed"] and mods
        cum = sorted(mods, key=lambda m: -m[1])
        own = sorted(mods, reverse=True)
        return {
            "arm": arm,
            "exact_read": r["passed"],
            "prompt_tag": r["prompt_tag"],
            "tool_names": r["tool_names"],
            "import_events": len(mods),
            "top_cumulative_ms": [(m, round(c / 1000, 1)) for s, c, m in cum[:15]],
            "top_self_ms": [(m, round(s / 1000, 1)) for s, c, m in own[:12]],
        }


if __name__ == "__main__":
    bench.require_live()

    for arm in ["classic", "transport"]:
        print(json.dumps(profile(arm)), flush=True)
