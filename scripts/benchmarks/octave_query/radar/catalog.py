"""Offline rejection screen, NOT an agent patch. Trusted installed Hermes only.

Inspired by wenshao's Qwen Code schema reuse (Apache-2.0), see ARCHITECTURE.md.
Test a different, deliberately simple one-entry JSON cache for one fixed mode.
Only plain JSON fixtures; never wrap the live converter. Output identity differs.
"""

import ast
import copy
import hashlib
import json
import math
from pathlib import Path
from statistics import median
import sys
from time import perf_counter_ns

BLOCKS = 12
REPEATS = 100
ORDER = ("stock", "cached", "cached", "stock")


def wire(x):
    return json.dumps(x, allow_nan=False, separators=(",", ":"))


def fixtures(root):
    # Literal built-in tool definitions only. Never import a tool or load a profile.
    found = {}
    for path in sorted((root / "tools").rglob("*.py")):
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            continue
        for node in ast.parse(path.read_bytes(), filename=str(path)).body:
            if (
                not isinstance(node, ast.Assign)
                or len(node.targets) != 1
                or not getattr(node.targets[0], "id", "").endswith("_SCHEMA")
            ):
                continue
            try:
                raw = ast.literal_eval(node.value)
                item = json.loads(wire(raw))
            except (ValueError, TypeError):
                continue
            if (
                isinstance(item, dict)
                and item == raw
                and isinstance(item.get("name"), str)
                and item["name"].strip()
                and isinstance(item.get("parameters"), dict)
            ):
                found.setdefault(item["name"], dict(type="function", function=item))
    if not found:
        raise ValueError("no literal schemas")
    return list(found.values())


class Last:
    def __init__(self, convert):
        self.convert = convert
        self.slot = None

    def __call__(self, tools):
        key = wire(tools)
        if self.slot is None or self.slot[0] != key:
            self.slot = (key, wire(self.convert(tools)))
        return json.loads(self.slot[1])


def controls(tools, convert):
    candidate = Last(convert)
    x = copy.deepcopy(tools)
    expected = wire(convert(x))
    output = candidate(x)
    output[0]["parameters"]["x-mutated"] = True
    if wire(candidate(x)) != expected:
        raise ValueError("poisoned output")
    x[0]["function"]["parameters"]["x-mutated"] = True
    if wire(convert(x)) == expected:
        raise ValueError("ineffective mutation")
    for sample in (x, list(reversed(x)), x[:-1], [], tools):
        if wire(candidate(sample)) != wire(convert(sample)):
            raise ValueError("stale conversion")


def summarize(data):
    rows = data["rows"]
    if (
        data["wire_controls"] is not True
        or data["repeats"] != REPEATS
        or data["schemas"] < 1
        or len(rows) != 4 * BLOCKS
    ):
        raise ValueError("incomplete screen")
    diffs = []
    for i in range(0, len(rows), 4):
        block = rows[i : i + 4]
        if tuple(r["arm"] for r in block) != ORDER or not all(
            r["same"] is True
            and type(r["us"]) in (int, float)
            and math.isfinite(r["us"])
            and r["us"] > 0
            for r in block
        ):
            raise ValueError("screen order, timing or wire drift")
        a, b, c, d = [r["us"] for r in block]
        diffs.append((a + d - b - c) / 2)
    return dict(
        stock_us=median(r["us"] for r in rows if r["arm"] == "stock"),
        cached_us=median(r["us"] for r in rows if r["arm"] == "cached"),
        paired_saved_us=median(diffs),
        wins=sum(d > 0 for d in diffs),
        blocks=len(diffs),
        status="reject JSON cache"
        if median(diffs) <= 0
        else "needs independent testing",
        deploy=False,
    )


def main():
    from agent import codex_responses_adapter as adapter

    path = Path(adapter.__file__).resolve()
    tools = fixtures(path.parents[1])
    convert = adapter._responses_tools
    controls(tools, convert)
    expected = wire(convert(tools))
    cache = Last(convert)
    if wire(cache(tools)) != expected:
        raise ValueError("initial divergence")
    rows = []
    for arm in ORDER * BLOCKS:
        run = convert if arm == "stock" else cache
        start = perf_counter_ns()
        for _ in range(REPEATS):
            out = run(tools)
        elapsed = perf_counter_ns() - start
        if wire(out) != expected:
            raise ValueError("wire drift")
        rows.append(dict(arm=arm, us=elapsed / (1000 * REPEATS), same=True))
    data = dict(
        adapter_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        script_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        schema_set_sha256=hashlib.sha256(wire(tools).encode()).hexdigest(),
        schemas=len(tools),
        wire_controls=True,
        repeats=REPEATS,
        rows=rows,
    )
    data["summary"] = summarize(data)
    with Path(sys.argv[1]).open("x") as f:
        json.dump(data, f, indent=2, allow_nan=False)
        f.write("\n")
    print(data["schemas"], data["summary"])


if __name__ == "__main__":
    main()
