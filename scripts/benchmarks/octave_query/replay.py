"""Replay paired contrasts without running a client or reading a profile."""

import json
import math
import statistics
from pathlib import Path

from octave.evidence import decide

DATA = Path(__file__).with_name("observations.json")
KINDS = ["read", "write", "search", "edit", "plain", "search", "write", "edit"]
ABBA = ["classic", "transport", "transport", "classic"]
METRICS = ["rss_mib", "wall_ms", "cpu_ms"]
GUARDS = {"exact", "same_prompt", "same_tools", "fresh", "persisted", "route"}
TOOLS = {
    "read": ["read_file"],
    "write": ["read_file", "write_file"],
    "search": ["search_files"],
    "edit": ["read_file", "patch"],
    "plain": [],
}


def require(ok, error):
    if not ok:
        raise ValueError(error)


def replay(blocks):
    require(len(blocks) == len(KINDS), "panel size")
    gains = {m: [] for m in METRICS}
    rows = []
    for index, (kind, block) in enumerate(zip(KINDS, blocks, strict=True)):
        require(block["kind"] == kind and block["block"] == index, "task order")
        runs = block["runs"]
        require([r["arm"] for r in runs] == ABBA + ["fx"], "arm order")
        for r in runs:
            require(
                all(
                    type(r[m]) in (int, float) and math.isfinite(r[m]) and r[m] > 0
                    for m in METRICS
                ),
                "metrics",
            )
            require(
                type(r["passed"]) is bool and type(r["clean_payload"]) is bool, "status"
            )
            if r["arm"] == "fx":
                continue  # descriptive only; include even failed attempts
            require(
                r["passed"]
                and set(r["guards"]) == GUARDS
                and all(v == 1 for v in r["guards"].values()),
                "parity",
            )
            require(r["tools"] == TOOLS[kind], "tool trace")
            allow_diff = r["arm"] == "classic" and kind in ("write", "edit")
            require(
                r["classic_diff"] is False
                if r["clean_payload"]
                else (allow_diff and r["classic_diff"] is True),
                "output",
            )
        rows.extend(runs)
        for m in METRICS:
            a, b, c, d = [r[m] for r in runs[:4]]
            ref = (a + d) / 2
            gains[m].append((ref - (b + c) / 2) / ref)
    arms = {}
    for arm in ("classic", "transport", "fx"):
        group = [r for r in rows if r["arm"] == arm]
        arms[arm] = {
            "n": len(group),
            "correct": sum(r["passed"] for r in group),
            "clean": sum(r["clean_payload"] for r in group),
            "median": {m: statistics.median(r[m] for r in group) for m in METRICS},
        }
    paired = {
        m: decide(values, min_effect=0.05, n_boot=10000, seed=12212028).to_dict()
        for m, values in gains.items()
    }
    # Diagnostic only, not a new promotion rule or a third paired arm.
    wall = gains["wall_ms"]
    return {
        "arms": arms,
        "paired": paired,
        "slower_blocks": [
            {"task": KINDS[i], "block": i, "slowdown_pct": round(-100 * g, 1)}
            for i, g in enumerate(wall)
            if g < 0
        ],
    }


if __name__ == "__main__":
    print(json.dumps(replay(json.loads(DATA.read_text())), indent=2, allow_nan=False))
