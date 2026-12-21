"""Offline: reverify selected objects, update pattern hits and merge previously empty samples."""

import argparse
import hashlib
import json
from pathlib import Path
import collect


def rescore(data, cache, addenda):
    for extra in addenda:
        for candidate in extra["repos"]:
            matches = [r for r in data["repos"] if r["repo"] == candidate["repo"]]
            if (
                len(matches) != 1
                or matches[0]["files"]
                or not candidate["complete"]
                or matches[0].get("head") != candidate["head"]
            ):
                raise ValueError("only fill empty samples at the identical revision")
            data.setdefault("supplements", []).append(
                dict(repo=candidate["repo"], started=extra["started"])
            )
            matches[0].update(candidate)
    for repo in data["repos"]:
        for f in repo["files"]:
            if not collect.OID.fullmatch(f["oid"]):
                raise ValueError("bad oid")
            text = collect.verified(
                (cache / f["oid"]).read_bytes(), {"sha": f["oid"], "size": f["bytes"]}
            )
            f["hits"] = collect.detect(text)
    data["collector_sha256"] = hashlib.sha256(
        Path(collect.__file__).read_bytes()
    ).hexdigest()
    return data


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("snapshot", type=Path)
    p.add_argument("cache", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--fill", action="append", default=[], type=Path)
    a = p.parse_args()
    result = rescore(
        json.loads(a.snapshot.read_text()),
        a.cache,
        [json.loads(f.read_text()) for f in a.fill],
    )
    with a.output.open("x") as dest:
        json.dump(result, dest, sort_keys=True, indent=2)
        dest.write("\n")
    print(
        len(result["repos"]),
        "repos; partial:",
        [r["repo"] for r in result["repos"] if not r["complete"]],
    )
