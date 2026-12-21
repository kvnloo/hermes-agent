"""Compare public fork leads to a pinned upstream head, by commit ancestry, not title.

A divergent commit may still be patch-equivalent. Never infer authorship from a fork.
"""

import argparse
from pathlib import Path
import json
import collect
import rank
import frontier


def classify(base, head, result):
    rank.require(result["base_commit"]["sha"] == base, "wrong upstream")
    common = result["merge_base_commit"]["sha"]
    rank.require(collect.OID.fullmatch(common), "wrong merge base")
    ahead, behind = result["ahead_by"], result["behind_by"]
    rank.require(
        all(type(x) is int and x >= 0 for x in (ahead, behind)), "invalid counts"
    )
    rank.require(
        (common == head) == (ahead == 0) and (common == base) == (behind == 0),
        "inconsistent ancestry",
    )
    expected = (
        ("diverged" if behind else "ahead")
        if ahead
        else ("behind" if behind else "identical")
    )
    rank.require(result["status"] == expected, "invalid comparison")
    return dict(
        status=expected,
        ahead=ahead,
        behind=behind,
        merge_base=common,
        review_diff=bool(ahead),
    )


def inspect(base, name, sha):
    rank.require(
        collect.NAME.fullmatch(name)
        and collect.OID.fullmatch(sha)
        and collect.OID.fullmatch(base),
        "bad lead",
    )
    meta = collect.get("repos/" + name)
    rank.require(
        meta["full_name"].lower() == name.lower()
        and not meta["private"]
        and meta["fork"]
        and meta["source"]["full_name"] == collect.HERMES,
        "not a public Hermes fork",
    )
    commit = collect.get(f"repos/{name}/commits/{sha}?per_page=1")
    rank.require(commit["sha"] == sha, "wrong head")
    path = f"{base}...{sha}"
    result = collect.get(f"repos/{collect.HERMES}/compare/{path}?per_page=1")
    status = classify(base, sha, result)
    lead = dict(
        repo=name,
        sha=sha,
        url=f"https://github.com/{name}/commit/{sha}",
        license=(meta.get("license") or {}).get("spdx_id") or "UNKNOWN",
        author=(commit.get("author") or {}).get("login"),
    )
    row = frontier.inspect(lead) if status["review_diff"] else lead
    return dict(
        **row,
        **status,
        compare=f"https://github.com/{collect.HERMES}/compare/{path}",
        deploy=False,
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("snapshot", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("leads", nargs="+", metavar="owner/repo@sha")
    a = p.parse_args()
    items = [s.partition("@")[::2] for s in a.leads]
    if (
        not 1 <= len(items) <= 20
        or a.output.exists()
        or not all(
            collect.NAME.fullmatch(n) and collect.OID.fullmatch(h) for n, h in items
        )
    ):
        p.error("choose 1..20 pinned leads and a new file")
    (base,) = [
        r["head"] for r in rank.load(a.snapshot)["repos"] if r["repo"] == collect.HERMES
    ]
    seen = set()
    out = dict(
        version=1, upstream=base, requested=a.leads, rows=[], duplicates=[], errors=[]
    )
    for name, sha in items:
        if sha in seen:
            out["duplicates"].append(name + "@" + sha)
            continue
        try:
            row = inspect(base, name, sha)
            out["rows"].append(row)
            seen.add(sha)
            print(
                name,
                row["status"],
                row["author"],
                row.get("recipe_leads", []),
                flush=True,
            )
        except Exception as exc:
            code = collect.err(exc)
            out["errors"].append([name, sha, code])
            print(name, code, flush=True)
            if code in (
                "http-401",
                "http-403",
                "http-429",
                "http-503",
                "TimeoutExpired",
            ):
                break
    with a.output.open("x") as f:
        json.dump(out, f, indent=2, sort_keys=True)
        f.write("\n")
    if out["errors"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
