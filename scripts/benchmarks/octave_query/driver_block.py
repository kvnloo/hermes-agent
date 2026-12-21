"""One fixed candidate. Octave's local champion is a launch descriptor, not an installed change."""

import dataclasses
import hashlib
import json
import os
import subprocess
from pathlib import Path

from octave.adapter import BuildResult, EvaluationError, Inspection, Measurement
from octave.archive import Axis, FunnelConfig, holdout_seeds
from octave.cutlist import CutList
from octave.engine import OctaveEngine
from octave.guards import ConstraintSpec

from bench import BASE, FX, cmd, require_live
from trials import append, exercise

MASTER = 12212028
TOOL_PINS = [
    v.strip() for v in os.getenv("OCTAVE_TOOL_PINS", "").split(",") if v.strip()
]
KINDS = ["read", "write", "search", "edit", "plain", "search", "write", "edit"]
S = holdout_seeds(MASTER, len(KINDS), (0,))


def pin(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def git(p):
    return subprocess.check_output(
        ["git", "-C", p, "rev-parse", "HEAD"], text=True
    ).strip()


def doc(a):
    return json.dumps({"arm": a, "argv": cmd(a, "<fixture>")}, sort_keys=True).encode()


A = doc("classic")
B = doc("transport")


def save(p, d):
    with p.open("x") as f:
        json.dump(d, f, indent=2, sort_keys=True, allow_nan=False)


class Trial:
    name = "hermes-full-cli"
    metric = "launcher_peak_RSS_MiB"
    lower_is_better = True
    axes = [Axis.categorical("client")]
    constraints = [
        ConstraintSpec(k + "_" + s, k, "==", 1, split=s)
        for k in ("exact", "same_prompt", "same_tools", "fresh", "persisted", "route")
        for s in ("tier_s", "tier_b")
    ]

    def __init__(self, out):
        self.out = out
        self.ref = None
        self.sessions = set()
        self.index = 0
        self.fx_errors = 0

    def inspect_source(self, src):
        return Inspection(src.decode())

    def build(self, src):
        return BuildResult(src in (A, B), src)

    def descriptor(self, src, m):
        return {"client": json.loads(src)["arm"]}

    def fx(self, kind, seed):
        if self.fx_errors >= 2:
            return
        try:
            f = exercise("fx", kind, seed)
            append(self.out / "fx.jsonl", f)
            if not f["passed"]:
                self.fx_errors += 1
        except Exception as e:
            self.fx_errors += 1
            with (self.out / "fx-failures.log").open("a") as log:
                print(kind, seed, type(e).__name__, file=log)

    def cell(self, src, seed, kind, split):
        arm = json.loads(src)["arm"]
        try:
            f = exercise(arm, kind, seed)
        except Exception as e:
            raise EvaluationError(f"{arm} {kind} {type(e).__name__}") from e
        if self.ref is None:
            self.ref = f
        if arm == "classic" and (split == "tier_s" or (self.index - 1) % 4 == 0):
            self.block_pin = f.get("tool_names")
        guard = dict(
            exact=int(f["passed"]),
            same_prompt=int(
                bool(f.get("prompt_tag"))
                and f["prompt_tag"] == self.ref.get("prompt_tag")
            ),
            same_tools=int(
                (
                    f.get("tool_names") in TOOL_PINS
                    if TOOL_PINS
                    else f.get("tool_names") == self.ref.get("tool_names")
                )
                and f["tool_names"] == self.block_pin
            ),
            fresh=int(
                bool(f.get("session_tag")) and f["session_tag"] not in self.sessions
            ),
            persisted=int(f["checks"]["persist_ok"]),
            route=int(f["checks"]["route_ok"]),
        )
        self.sessions.add(f.get("session_tag"))
        f.update(guards=guard, split=split)
        append(self.out / "hermes.jsonl", f)
        if not all(guard.values()):
            print("STOP", guard, flush=True)
            raise EvaluationError(
                f"{arm} {kind} failed " + str([k for k, v in guard.items() if not v])
            )
        return Measurement(True, f["rss_mib"], metrics=guard)

    def eval_tier_s(self, src):
        return self.cell(src, 0, "read", "tier_s")

    def eval_tier_b(self, src, seed):
        block, pos = divmod(self.index, 4)
        self.index += 1
        if (seed, src) != (S[block], (A, B, B, A)[pos]):
            raise EvaluationError("sequence")
        kind = KINDS[block]
        if pos == 0 and block % 2 == 0:
            self.fx(kind, seed)
        m = self.cell(src, seed, kind, "tier_b")
        if pos == 3 and block % 2 == 1:
            self.fx(kind, seed)
        return m


def main(out):
    require_live()
    if not FX.is_file():
        raise SystemExit("Set OCTAVE_FX to the reference client")
    out = out.resolve()
    if out.is_relative_to(BASE) or out.is_relative_to(
        Path(os.environ["OCTAVE_HERMES_REPO"]).resolve()
    ):
        raise SystemExit("Keep local receipts outside the benchmark directory")
    out.mkdir(mode=0o700)
    from octave import __file__ as opath

    engine = Path(opath).resolve().parents[1]
    repo = Path(os.environ["OCTAVE_HERMES_REPO"]).resolve()
    pre = {
        "octave": git(engine),
        "hermes": git(repo),
        "fx": subprocess.check_output([FX, "--version"], text=True).strip(),
        "files": {
            p: pin(BASE / p) for p in ("bench.py", "trials.py", "driver_block.py")
        },
        "tool_pins": TOOL_PINS,
        "parity": "exact full tool snapshot within every ABBA block; globally match the first screen or a preset allowlist. Same normalized system prompt throughout.",
        "arms": [json.loads(d) for d in (A, B)],
        "seeds": S,
        "kinds": KINDS,
        "min_relative_rss": 0.05,
        "secondary_metrics": [
            "wall_ms",
            "cpu_ms",
            "input_tokens",
            "cache_read_tokens",
            "clean_payload",
        ],
        "stdout_rule": "require exact saved answer plus exact final answer. Only classic may emit the two known exact fixture diff prefixes; count separately.",
        "max_tier_b_hermes_calls": 4 * len(S),
    }
    save(out / "lock.json", pre)
    cuts = CutList()
    cuts.add(
        "no-feature-cuts",
        r'--(?:safe-mode|ignore-rules|ignore-user-config|toolsets|yolo)|"-t"|"-z"',
        "must preserve tools, memory, rules and approval policy",
        "2026-12-21 parity contract",
    )
    cuts.add_policy(
        "exact-launch",
        lambda text: text.encode() not in (A, B),
        "only one launch option varies",
        "lock.json arms",
    )
    t = Trial(out)
    cfg = FunnelConfig(
        n_blocks=len(S),
        master_seed=MASTER,
        scheme="ABBA",
        n_boot=10000,
        min_effect=0.05,
    )
    with OctaveEngine(t, out / "ledger", cutlist=cuts, funnel=cfg) as e:
        e.start(A)
        control = e.step(b'{"arm":"--ignore-rules"}')
        if control.stage != "cutlist" or control.verdict != "REJECT":
            raise RuntimeError("control admitted")
        r = e.step(B)
        print(r, flush=True)
        save(
            out / "verdict.json",
            {
                "control": dataclasses.asdict(control),
                "result": dataclasses.asdict(r),
                "head_ok": git(repo) == pre["hermes"] and git(engine) == pre["octave"],
                "champion": json.loads(e.champion_artifact())["arm"],
            },
        )
        if (
            t.index != 4 * len(S)
            or not r.decision
            or git(repo) != pre["hermes"]
            or git(engine) != pre["octave"]
        ):
            raise SystemExit(2)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    main(parser.parse_args().out)
