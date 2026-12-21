"""Read recent commit diffs for review. Retain attribution, locations and identifiers only."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re
from urllib.parse import quote
import collect
import rank

# Intentionally independent of recipes: surface added declarations even when no pattern fires.
DECL = re.compile(
    r"\b(?:def|class|fn|struct|enum|interface|type|function|const|func)\s+([A-Za-z_][A-Za-z_0-9]{4,79})\b"
)


def inspect(lead):
    repo, sha = lead["repo"], lead["sha"]
    rank.require(
        collect.NAME.fullmatch(repo) and collect.OID.fullmatch(sha), "bad source"
    )
    item = collect.get(f"repos/{repo}/commits/{sha}?per_page=50")
    rank.require(item["sha"] == sha, "wrong commit")
    files = []
    hits = Counter()
    names = []
    missing = 0
    for f in item.get("files", []):
        path = f["filename"]
        if (
            not collect.LANG.search(path)
            or collect.EXCLUDE.search(path)
            or not re.fullmatch("[a-zA-Z0-9_./+-]{1,300}", path)
            or ".." in path.split("/")
        ):
            continue
        if not f.get("patch") or f["status"] == "removed":
            missing += 1
            continue
        added = [x[1:] for x in f["patch"].splitlines() if x.startswith("+")]
        lines = [
            x.strip()
            for x in added
            if 0 < len(x) < 400
            and not x.strip().startswith(("#", "//", "*", "/*", '"', "'"))
        ]
        tags = collect.detect("\n".join(lines))
        hits.update(tags.keys())
        local = list(dict.fromkeys(x for line in lines for x in DECL.findall(line)))[:6]
        names.extend(local)
        files.append(
            dict(
                path=path,
                url=f"https://github.com/{repo}/blob/{sha}/{quote(path)}",
                added_lines_seen=len(added),
                signals=sorted(tags),
                identifiers=local,
            )
        )
    return dict(
        **lead,
        files=files,
        unavailable_or_deleted=missing,
        possible_paging=len(item.get("files", [])) >= 50,
        recipe_leads=sorted(hits),
        unmapped_declarations=[] if hits else list(dict.fromkeys(names))[:12],
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("snapshot", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--previous", type=Path)
    p.add_argument("--limit", type=int, default=20)
    a = p.parse_args()
    if not 1 <= a.limit <= 40 or a.output.exists():
        p.error("choose a new output, 1..40 commits")
    _, out = rank.sources(
        rank.load(a.snapshot), rank.load(a.previous) if a.previous else None
    )
    groups = {}
    for r in out["commit_leads"]:
        groups.setdefault(r["repo"], []).append(r)
    order = [
        group[i]
        for i in range(max(map(len, groups.values()), default=0))
        for group in groups.values()
        if len(group) > i
    ]
    rows = []
    errors = []
    for lead in order[: a.limit]:
        try:
            row = inspect(lead)
            rows.append(row)
            print(
                row["repo"],
                len(row["files"]),
                row["recipe_leads"],
                row["unmapped_declarations"][:2],
                flush=True,
            )
        except Exception as exc:
            errors.append([lead["url"], collect.err(exc)])
            if collect.err(exc) in ("http-403", "http-429", "http-401"):
                break
    with a.output.open("x") as f:
        json.dump(
            dict(
                version=1, eligible=len(order), cap=a.limit, reviews=rows, errors=errors
            ),
            f,
            indent=2,
            sort_keys=True,
        )
        f.write("\n")
    if errors:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
