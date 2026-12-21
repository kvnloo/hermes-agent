"""Turn source leads into experiments. Never treat a keyword or a microbenchmark as a rollout."""

import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import re
from statistics import median
from urllib.parse import quote
import catalog
import collect
import probe
from split import CASES

# Existing target, treatment, primary endpoint, extra falsifier. Shared vetoes apply to all.
RECIPES = {
    "thin": (
        "hermes_cli/main.py → gateway_chat_startup.py",
        "Profile pre-init imports. A: stock stream; B: lazy CLI-only presentation imports, same launcher and bootstrap. Then try an already-running host as a separate arm.",
        "spawn to init ms, then full wall and peak client + idle host RSS",
        "Any difference in consent, owner selection, plugins, cwd, flags, error exit, resume or cancellation.",
    ),
    "connect": (
        "hermes_cli/gateway_connection.py + gateway_client.py",
        "Only for an already warm multi-query host. A: reopen; B: retain one connection while rechecking owner and capabilities per request.",
        "per-query attach + close ms, then burst wall and retained RSS",
        "Stale epoch, reconnect duplication, cross-profile event, unbounded idle state or fallback on wrong owner.",
    ),
    "catalog": (
        "tools/deferral.py + agent/tool_snapshot.py",
        "Cache only schema serialization within one immutable catalog generation; invalidate on plugin, toolset, permission and provider change. Never remove tools.",
        "serialization CPU ms, wire bytes and first useful output",
        "Any schema byte, order, authorization, deferred lookup or newly installed tool differs.",
    ),
    "parallel": (
        "agent/tool_call_batches.py + agent/tool_executor.py",
        "Compare current scheduler with bounded contiguous independent reads before the first barrier; include read/write/read and repeated subagent cases.",
        "matched multi-read critical path ms and p95 wait",
        "Read crossing a mutation, changed authorization count, callback order, failure handling or uncancelled work.",
    ),
    "prefix": (
        "agent/prompt_cache_boundary.py",
        "Measure stable-prefix byte churn across resumed requests; test deterministic serialization only inside an existing cache segment, with no priming calls.",
        "provider-reported cache reads, billable input, first token ms",
        "Prompt drift, stale instructions, added requests, vendor fallback or cross-tenant cache scope.",
    ),
    "events": (
        "hermes_cli/gateway_client.py + gateway/session_events.py",
        "Measure queue depth and slow-consumer lag. Batch internal wakeups only, not external events; compare bounded queues at fixed load.",
        "p95 delivery lag ms, peak RSS and first event",
        "Lost, duplicated or reordered event, broken gap signal, orphan RPC or stalled cancellation.",
    ),
    "index": (
        "tools/builtin/files/tool.py",
        "Use metadata to prioritize traversal of repeated workspace queries; keep the authoritative walker and exact result ordering. Include cold, churn and overflow.",
        "cold and repeated complete-search wall ms, background CPU and bytes",
        "Ignored paths, symlinks, hidden files, rename, overflow or concurrent edit diverge from uncached results.",
    ),
    "shell": (
        "tools/terminal_tool.py",
        "Profile repeated shell startup first. Test reuse of immutable launch metadata only, never rendered secrets or session state.",
        "cold and repeated harmless command wall ms",
        "Cwd, environment, approval, rc-file change, backend, isolation, exit or signal mismatch.",
    ),
}
VETO = [
    "Same route, model, effort, policy markers, prompt, tool catalog, session isolation, budgets and permissions.",
    "Exact answers, files, persisted messages, output contract, event order, timeout/error/cancel and resume semantics. Stop on any mismatch.",
    "Screen first. Freeze treatment and primary metric before independent held-out ABBA blocks. No speed credit for a failed or partial arm.",
    "Require host + client resource accounting, tail latency and an independent full-turn replication before considering rollout. No default changes here.",
]
CHECKS = set(
    "exit_ok model_ok answer_ok files_ok tools_ok metrics_ok saved_answer_ok persist_ok route_ok policy_ok stream_ok clean exact_tools fresh stable".split()
)


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def replay(data):
    from octave import engine
    from octave.archive import holdout_seeds
    from octave.evidence import Observation, decide, paired_diffs

    require(
        data["version"] == 1 and set(data["panels"]) == set(probe.ARMS),
        "wrong experiment",
    )
    for module in (engine, probe):
        path = Path(module.__file__)
        require(
            data["provenance"][path.name]
            == hashlib.sha256(path.read_bytes()).hexdigest(),
            "code changed: " + path.name,
        )
    require(
        re.fullmatch("[a-f0-9]{64}", data["provenance"]["gateway_client.py"]),
        "client version missing",
    )
    seeds = holdout_seeds(probe.SEED, probe.BLOCKS, (0,))
    scores = {}
    for name, (a, b) in probe.ARMS.items():
        panel = data["panels"][name]
        rows = panel["rows"]
        require(
            panel["control"] == "REJECT" and len(rows) == 4 * len(seeds),
            "control or coverage failure",
        )
        obs = []
        for slot, row in enumerate(rows):
            block, pos = divmod(slot, 4)
            require(
                row["same"] is True
                and row["arm"] == (a, b, b, a)[pos]
                and row["seed"] == seeds[block],
                "contract, seed or order drift",
            )
            times = {k: v for k, v in row.items() if k not in ("arm", "same", "seed")}
            require("digest" not in times, "unexpected private field")
            # The export only attests equality. We cannot reconstruct the live identities.
            probe.checked(dict(digest="same", **times), "same")
            obs.append(
                Observation(block, slot, "ABBA"[pos], seeds[block], row["total"])
            )
        decision = decide(
            paired_diffs(obs, relative=True),
            min_effect=probe.MIN_EFFECT,
            n_boot=10000,
            seed=probe.SEED,
        ).to_dict()
        require(
            json.loads(json.dumps(decision)) == panel["decision"]
            and decision["verdict"] == panel["verdict"],
            "Octave decision mismatch",
        )
        if panel["verdict"] == "KEEP":
            require(panel["stage"] == "admission", "not admitted")
        scores[name] = dict(
            decision=decision,
            arms=[a, b],
            median_ms=[
                median(x["total"] for x in rows if x["arm"] == arm) for arm in (a, b)
            ],
            paired_median_ms=median(paired_diffs(obs)),
            scope="runtime.describe only",
        )
    return scores


def live(rows):
    require(
        [r["kind"] for r in rows] == list(CASES), "incomplete or reordered live panel"
    )

    def valid(x):
        return type(x) in (int, float) and math.isfinite(x) and x > 0

    for r in rows:
        require(
            set(r["checks"]) == CHECKS and all(v is True for v in r["checks"].values()),
            "live parity veto",
        )
        m = r["ms"]
        require(
            all(
                valid(x)
                for x in (
                    r["cpu_ms"],
                    r["rss_mib"],
                    m["before_init"],
                    m["turn"],
                    m["after_result"],
                    m["wall"],
                )
            ),
            "invalid metrics",
        )
        require(
            abs(m["wall"] - m["before_init"] - m["turn"] - m["after_result"]) < 0.00001,
            "clock mismatch",
        )
        require(
            (valid(m["first_use"]) and m["first_use"] <= m["turn"])
            if CASES[r["kind"]]
            else m["first_use"] is None,
            "first tool mismatch",
        )
    return {
        key: median(r["ms"][key] for r in rows)
        for key in ("before_init", "turn", "after_result", "wall")
    }


def sources(snapshot, previous=None):
    require(snapshot["version"] == 1 and snapshot["repos"], "no snapshot")
    prior = {} if previous is None else {r["repo"]: r for r in previous["repos"]}
    refs = {k: [] for k in RECIPES}
    recent = []
    changes = []
    gaps = []
    seen = set()
    counts = Counter()
    for q in snapshot["searches"]:
        if q.get("error") or q.get("incomplete"):
            gaps.append("search: " + q["query"])
    for r in snapshot["repos"]:
        name = r["repo"]
        require(
            collect.NAME.fullmatch(name) and name.lower() not in seen,
            "invalid or duplicate repo",
        )
        seen.add(name.lower())
        if not r["complete"]:
            gaps.append(name)
        if not r["files"] and not r.get("head"):
            continue
        require(collect.OID.fullmatch(r["head"]), "invalid head")
        link = "https://github.com/" + name
        old = prior.get(name, {})
        old_files = {f["path"]: f["oid"] for f in old.get("files", [])}
        old_commits = {c["sha"] for c in old.get("recent", [])}
        if previous and r["head"] != old.get("head"):
            changes.append(
                dict(
                    repo=name,
                    from_head=old.get("head"),
                    head=r["head"],
                    changed_in_sample=[
                        f["path"]
                        for f in r["files"]
                        if f["path"] in old_files and f["oid"] != old_files[f["path"]]
                    ],
                    new_to_sample=[
                        f["path"] for f in r["files"] if f["path"] not in old_files
                    ],
                )
            )
        if r["files"]:
            counts["with_source"] += 1
        for c in r.get("recent", []):
            require(collect.OID.fullmatch(c["sha"]), "bad commit")
            if c["sha"] not in old_commits:
                recent.append(
                    dict(
                        **c,
                        repo=name,
                        license=r["license"],
                        url=link + "/commit/" + c["sha"],
                    )
                )
        for f in r["files"]:
            require(
                collect.valid(
                    dict(
                        type="blob",
                        mode="100644",
                        path=f["path"],
                        sha=f["oid"],
                        size=f["bytes"],
                    )
                ),
                "invalid source",
            )
            counts["files"] += 1
            if f["hits"]:
                counts["matching_files"] += 1
            for k, lines in f["hits"].items():
                require(
                    k in refs
                    and lines
                    and all(type(n) is int and 1 <= n <= f["bytes"] for n in lines),
                    "invalid hit",
                )
                refs[k].append(
                    dict(
                        repo=name,
                        license=r["license"],
                        path=f["path"],
                        url=f"{link}/blob/{r['head']}/{quote(f['path'])}#L{lines[0]}",
                        matches=len(lines),
                        path_match=bool(
                            re.search(collect.RULES[k][0], f["path"], re.I)
                        ),
                        changed=bool(previous and old_files.get(f["path"]) != f["oid"]),
                        archived=r["archived"],
                    )
                )
    counts["attempted"] = len(seen)
    counts["new_commit_leads"] = len(recent)
    return refs, dict(
        coverage=dict(counts),
        gaps=gaps,
        changes=changes,
        commit_leads=sorted(recent, key=lambda c: c["date"], reverse=True),
    )


def screen(data):
    require(
        data["script_sha256"]
        == hashlib.sha256(Path(catalog.__file__).read_bytes()).hexdigest(),
        "screen code changed",
    )
    for k in ("adapter_sha256", "schema_set_sha256"):
        require(re.fullmatch("[a-f0-9]{64}", data[k]), "missing provenance")
    require(
        type(data["schemas"]) is int and data["schemas"] > 0, "invalid fixture count"
    )
    summary = catalog.summarize(data)
    require(data["summary"] == summary, "screen summary mismatch")
    return dict(summary, schemas=data["schemas"])


def plan(snapshot, previous=None, scores=None, clocks=None, catalog_screen=None):
    refs, out = sources(snapshot, previous)
    queue = []
    for key, (target, treatment, endpoint, veto) in RECIPES.items():
        signals = refs[key]
        examples = {}
        for hit in sorted(
            signals,
            key=lambda s: (
                s["archived"],
                not s["path_match"],
                not s["changed"],
                -s["matches"],
                s["repo"],
                s["path"],
            ),
        ):
            examples.setdefault(hit["repo"], hit)
        own = examples.pop(collect.HERMES, None)
        measured = (scores or {}).get(key)
        status = "inspect" if examples else "no external sample"
        if measured:
            status = (
                "phase only" if measured["decision"]["verdict"] == "KEEP" else "hold"
            )
        variant = catalog_screen if key == "catalog" else None
        if variant and variant["paired_saved_us"] <= 0:
            status = "hold JSON variant"
        changed = sum(x["changed"] for x in examples.values())
        item = dict(
            key=key,
            target=target,
            treatment=treatment,
            primary=endpoint,
            veto=veto,
            hermes_signal=own,
            external=list(examples.values()),
            changed_examples=changed,
            status=status,
            phase=measured,
            screen=variant,
            deploy=False,
        )
        queue.append(item)

    def priority(q):
        # Absolute differences are comparable ONLY because both panels measure the same RPC and unit.
        if q["status"] == "phase only":
            return (0, -q["phase"]["paired_median_ms"], q["key"])
        if q["status"] == "inspect":
            return (
                1,
                -q["changed_examples"],
                -sum(x["path_match"] and not x["archived"] for x in q["external"]),
                q["key"],
            )
        return (2, 0, q["key"])

    return dict(
        version=1,
        started=snapshot["started"],
        comparison=previous["started"] if previous else None,
        **out,
        live_median_ms=clocks,
        global_veto=VETO,
        queue=sorted(queue, key=priority),
    )


def report(out):
    c = out["coverage"]
    m = out["live_median_ms"]
    lines = [
        "# Research queue — no deployment",
        "",
        out["started"],
        "",
        f"{c.get('with_source', 0)}/{c['attempted']} repositories with sampled source, {c.get('files', 0)} files, {c.get('matching_files', 0)} with pattern hits. {c['new_commit_leads']} recent commit leads not in the comparison sample.",
        "Partial or empty samples: "
        + (", ".join(out["gaps"]) or "none")
        + ". A missing match does not prove absence.",
        "",
    ]
    if out["comparison"]:
        lines += [
            "Compared with "
            + out["comparison"]
            + f"; {len(out['changes'])} changed or new heads. Changed files are relative to sample, not full history.",
            "",
        ]
    if m:
        lines += [
            f"Live stream medians (ms): launch → init {m['before_init']:.1f}, init → result {m['turn']:.1f}, result → exit {m['after_result']:.1f}, wall {m['wall']:.1f}. One of each task; not an A/B. Medians need not add.",
            "",
        ]
    lines += [
        "First: held-out runtime.describe phase keeps by absolute paired milliseconds. Then: untested ideas by new sample signals and breadth of matching paths, not projected gains. Held or unsampled ideas last. Links are leads, not permission or confirmation. Check code, original authors, file licenses and notices before any port.",
        "",
    ] + ["- " + x for x in out["global_veto"]]
    for q in out["queue"]:
        lines += [
            "",
            f"## {q['key']} — {q['status']}",
            "",
            "Target: `" + q["target"] + "`. " + q["treatment"],
            "",
            "Measure: " + q["primary"] + ". Veto: " + q["veto"],
            "",
        ]
        if q["phase"]:
            s = q["phase"]
            d = s["decision"]
            a, b = s["median_ms"]
            lines += [
                f"{s['scope']}: {s['arms'][0]} {a:.2f} → {s['arms'][1]} {b:.2f} ms median. Paired median saved {s['paired_median_ms']:.2f} ms. Mean paired reduction {d['mean']:.1%} (95% bootstrap {d['ci_low']:.1%}–{d['ci_high']:.1%}); {d['wins']}/{d['n']} blocks faster. {d['verdict']}.",
                "",
            ]
        if q["screen"]:
            v = q["screen"]
            lines += [
                f"Fixed-mode Responses projection only ({v['schemas']} schemas): stock {v['stock_us']:.2f} → warm one-entry JSON cache {v['cached_us']:.2f} µs per call; {v['wins']}/{v['blocks']} blocks faster. {v['status']}. This screens one implementation, not the broader recipe or the original Qwen Code cache.",
                "",
            ]
        ex = q["external"]
        samples = ([q["hermes_signal"]] if q["hermes_signal"] else []) + ex[:5]
        lines.append(
            f"{len(ex)} external projects flagged. "
            + " · ".join(f"[{x['repo']}]({x['url']}) ({x['license']})" for x in samples)
        )
    lines += [
        "",
        "## Recent leads beyond the recipes",
        "",
        "Review diffs manually. Subject tags are not claims about implementations or performance. Full URLs, authors when available, licenses and changes in queue.json.",
        "",
    ]
    for r in out["commit_leads"][:12]:
        lines.append(
            f"- [{r['repo']}]({r['url']}) — {r['date'][:10]} — {', '.join(r['tags'])}"
        )
    return "\n".join(lines) + "\n"


def load(p):
    return json.loads(p.read_text())


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("snapshot", type=Path)
    p.add_argument("output", type=Path)
    for flag in ("previous", "phase", "live", "catalog"):
        p.add_argument("--" + flag, type=Path)
    args = p.parse_args()
    result = plan(
        load(args.snapshot),
        load(args.previous) if args.previous else None,
        replay(load(args.phase)) if args.phase else None,
        live([json.loads(x) for x in args.live.read_text().splitlines()])
        if args.live
        else None,
        screen(load(args.catalog)) if args.catalog else None,
    )
    args.output.mkdir()
    (args.output / "queue.json").write_text(
        json.dumps(result, indent=2, sort_keys=True, allow_nan=False) + "\n"
    )
    (args.output / "QUEUE.md").write_text(report(result))
    print(result["coverage"], result["gaps"], [x["key"] for x in result["queue"]])


if __name__ == "__main__":
    main()
