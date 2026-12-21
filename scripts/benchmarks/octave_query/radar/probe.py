"""Read-only phase ablation on a ready local Hermes gateway. No chat/session RPCs."""

import asyncio
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from time import perf_counter_ns

ARMS = {"thin": ("spawn", "reopen"), "connect": ("reopen", "retain")}
BLOCKS = 12
SEED = 12212107
MIN_EFFECT = 0.05


def millis(start):
    return (perf_counter_ns() - start) / 1e6


def contract(reply):
    # Compare across arms in memory. Never store the owner/profile, contract or digest.
    if not all(
        reply.get(k) not in (None, "", [], {})
        for k in (
            "profile_id",
            "authority_epoch",
            "instance_id",
            "session_create",
            "capabilities",
        )
    ):
        raise ValueError("unidentified owner or missing capabilities")
    sc = reply["session_create"]
    if "oneshot" not in sc["sources"] or not {
        "cwd",
        "provider",
        "model",
        "toolsets",
        "reasoning",
        "client_env",
    }.issubset(sc["parameters"]):
        raise ValueError("unsupported contract")
    return hashlib.sha256(
        json.dumps(reply, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def discover():
    from hermes_constants import get_hermes_home
    from hermes_cli.gateway_runtime import discover_gateway_endpoint

    home = Path(os.environ["HERMES_HOME"]).resolve(strict=True)
    if get_hermes_home().resolve() != home or os.getenv("HERMES_TUI_GATEWAY_URL"):
        raise ValueError("requires explicit local profile home and no remote override")
    d = discover_gateway_endpoint(home, timeout=2)
    if d.state != "ready" or d.endpoint is None:
        raise ValueError("local gateway not ready; refusing to launch it")
    return d.endpoint


async def call(retained=None):
    from hermes_cli.gateway_client import connect_gateway

    start = perf_counter_ns()
    endpoint = discover()
    discovered = perf_counter_ns()
    if retained is None:
        async with connect_gateway(endpoint=endpoint) as client:
            connected = perf_counter_ns()
            reply = await client.rpc("runtime.describe", _timeout=5)
            answered = perf_counter_ns()
    else:
        pinned, client = retained
        if endpoint != pinned:
            raise ValueError("gateway changed; do not reuse")
        connected = perf_counter_ns()
        reply = await client.rpc("runtime.describe", _timeout=5)
        answered = perf_counter_ns()
    done = perf_counter_ns()
    return dict(
        digest=contract(reply),
        discover=(discovered - start) / 1e6,
        attach=(connected - discovered) / 1e6,
        rpc=(answered - connected) / 1e6,
        close=(done - answered) / 1e6,
    )


def checked(sample, expected):
    if not expected or sample.pop("digest") != expected:
        raise ValueError("owner or contract drift")
    if (
        set(sample) != {"discover", "attach", "rpc", "close", "total"}
        or not all(
            type(t) in (int, float) and 0 <= t < 15000 and math.isfinite(t)
            for t in sample.values()
        )
        or sample["total"] <= 0
        or sum(v for k, v in sample.items() if k != "total") > sample["total"] + 0.00001
    ):
        raise ValueError("invalid timing")
    return sample


def measure(arm, loop, retained, ref):
    t = perf_counter_ns()
    if arm == "spawn":
        data = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--once"],
            capture_output=True,
            check=True,
            timeout=15,
        )
        s = json.loads(data.stdout)
    elif arm == "reopen" or (arm == "retain" and retained is not None):
        s = loop.run(
            asyncio.wait_for(call(retained if arm == "retain" else None), timeout=12)
        )
    else:
        raise ValueError("unknown arm")
    s["total"] = millis(t)
    return checked(s, ref)


def experiment(name, loop, retained, ref, path):
    from octave.engine import OctaveEngine
    from octave.adapter import Inspection, BuildResult, Measurement, EvaluationError
    from octave.archive import Axis, FunnelConfig, holdout_seeds
    from octave.guards import ConstraintSpec
    from octave.cutlist import CutList

    a, b = ARMS[name]
    seeds = holdout_seeds(SEED, BLOCKS, (0,))
    rows = []

    class Phase:
        metric = "describe_ms"
        lower_is_better = True
        axes = [Axis.categorical("client")]
        constraints = [
            ConstraintSpec("contract_" + split, "same", "==", 1, split=split)
            for split in ("tier_s", "tier_b")
        ]

        def inspect_source(self, src):
            return Inspection(src.decode())

        def build(self, src):
            return BuildResult(src.decode() in (a, b), src)

        def descriptor(self, src, m):
            return {"client": src.decode()}

        def cell(self, src, seed=None):
            arm = src.decode()
            try:
                if seed is not None:
                    block, pos = divmod(len(rows), 4)
                    if (seed, arm) != (seeds[block], (a, b, b, a)[pos]):
                        raise ValueError("order")
                sample = measure(arm, loop, retained, ref)
            except Exception as exc:
                raise EvaluationError(type(exc).__name__) from exc
            if seed is not None:
                rows.append(dict(arm=arm, seed=seed, same=True, **sample))
            return Measurement(True, sample["total"], metrics={"same": 1})

        def eval_tier_s(self, src):
            return self.cell(src)

        def eval_tier_b(self, src, seed):
            return self.cell(src, seed)

    Phase.name = "describe-" + name
    cuts = CutList()
    cuts.add_policy(
        "phase-only",
        lambda text: text not in (a, b),
        "fixed describe arms only",
        "probe.py ARMS",
    )
    cfg = FunnelConfig(
        master_seed=SEED,
        n_blocks=BLOCKS,
        scheme="ABBA",
        min_effect=MIN_EFFECT,
        n_boot=10000,
    )
    with OctaveEngine(Phase(), path / name, cutlist=cuts, funnel=cfg) as eng:
        eng.start(a.encode())
        control = eng.step(b"skip-contract")
        if control.stage != "cutlist" or control.verdict != "REJECT":
            raise RuntimeError("negative control")
        r = eng.step(b.encode())
        if len(rows) != 4 * BLOCKS or r.decision is None:
            raise RuntimeError(
                "incomplete " + name + " at " + r.stage + ": " + str(r.reason)
            )
        return dict(
            stage=r.stage,
            control=control.verdict,
            verdict=r.verdict,
            decision=r.decision,
            rows=rows,
        )


def main():
    if sys.argv[1:] == ["--once"]:
        print(json.dumps(asyncio.run(asyncio.wait_for(call(), 12))))
        return
    if len(sys.argv) != 3:
        raise SystemExit(
            "usage: <Hermes Python> -IB probe.py /trusted/octave/checkout NEW_OUTPUT_DIR"
        )
    octdir = Path(sys.argv[1]).resolve(strict=True)
    out = Path(sys.argv[2])
    out.mkdir(mode=0o700)
    sys.path.insert(0, str(octdir))
    import octave
    from hermes_cli import gateway_client
    from octave import engine

    if not Path(octave.__file__).resolve().is_relative_to(octdir):
        raise ValueError("unexpected octave")

    def provenance():
        return {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in [
                Path(__file__),
                Path(engine.__file__),
                Path(gateway_client.__file__),
            ]
        }

    before = provenance()
    results = {}
    with asyncio.Runner() as loop:
        ref = loop.run(asyncio.wait_for(call(), 12))["digest"]
        results["thin"] = experiment("thin", loop, None, ref, out)
        endpoint = discover()
        manager = gateway_client.connect_gateway(endpoint=endpoint)
        client = loop.run(asyncio.wait_for(manager.__aenter__(), 12))
        try:
            results["connect"] = experiment(
                "connect", loop, (endpoint, client), ref, out
            )
        finally:
            loop.run(asyncio.wait_for(manager.__aexit__(None, None, None), 12))
        if (
            ref != loop.run(asyncio.wait_for(call(), 12))["digest"]
            or before != provenance()
        ):
            raise RuntimeError("drift")
    with (out / "phase.json").open("x") as f:
        json.dump(
            dict(
                version=1,
                provenance=before,
                python=sys.version.split()[0],
                panels=results,
            ),
            f,
            indent=2,
            allow_nan=False,
        )
        f.write("\n")
    for name, res in results.items():
        print(name, res["decision"])


if __name__ == "__main__":
    main()
