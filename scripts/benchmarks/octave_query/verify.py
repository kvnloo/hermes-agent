"""Verify a private completed driver run locally. Never export its directory."""

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

from octave.evidence import decide

from driver_block import BASE, KINDS, MASTER, S, pin


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def verify(path):
    if not __debug__:
        raise RuntimeError("enable assertions")
    lock = json.loads((path / "lock.json").read_text())
    v = json.loads((path / "verdict.json").read_text())
    assert lock["seeds"] == list(S) and lock["kinds"] == list(KINDS)
    assert lock["files"] == {
        name: pin(BASE / name) for name in ("bench.py", "trials.py", "driver_block.py")
    }
    assert (
        v["head_ok"]
        and v["control"]["verdict"] == "REJECT"
        and v["control"]["stage"] == "cutlist"
    )
    with sqlite3.connect(
        (path / "ledger/evidence.db").resolve().as_uri() + "?mode=ro", uri=True
    ) as db:
        assert db.execute("pragma integrity_check").fetchone() == ("ok",)
        receipts = list(
            db.execute(
                "SELECT split, receipt_json, receipt_sha256 FROM evidence ORDER BY id"
            )
        )
    assert receipts and all(digest(text) == tag for _, text, tag in receipts)
    rows = [
        json.loads(line) for line in (path / "hermes.jsonl").read_text().splitlines()
    ]
    assert len(rows) == len(set(r["session_tag"] for r in rows)) == 2 + len(S) * 4
    assert len(set(r["prompt_tag"] for r in rows)) == 1
    assert [(r["split"], r["arm"], r["seed"]) for r in rows[:2]] == [
        ("tier_s", "classic", 0),
        ("tier_s", "transport", 0),
    ]
    pins = lock["tool_pins"] or [rows[0]["tool_names"]]
    assert rows[0]["tool_names"] == rows[1]["tool_names"]
    for r in rows:
        assert (
            r["passed"]
            and all(r["checks"].values())
            and all(r["guards"].values())
            and r["route_ok"]
            and r["tool_names"] in pins
        )
        assert (
            digest(digest("Hermes e2e cell:" + str(r["seed"]))[:12])
            == r["expected_tag"]
            == r["actual_tag"]
            == r["persisted_answer_tag"]
        )
        assert (r["raw_tag"] == r["expected_tag"]) == r["clean_payload"]
        if not r["clean_payload"]:
            assert (
                r["classic_diff"]
                and r["arm"] == "classic"
                and r["kind"] in ["write", "edit"]
            )
    gains = []
    for i, (seed, kind) in enumerate(zip(S, KINDS, strict=True)):
        block = rows[2 + i * 4 : 6 + i * 4]
        assert [r["arm"] for r in block] == [
            "classic",
            "transport",
            "transport",
            "classic",
        ]
        assert all(
            (r["split"], r["seed"], r["kind"], r["tool_names"])
            == ("tier_b", seed, kind, block[0]["tool_names"])
            for r in block
        )
        a, b, c, d = [r["rss_mib"] for r in block]
        gains.append(((a + d) / 2 - (b + c) / 2) / ((a + d) / 2))
    rss = decide(gains, min_effect=0.05, n_boot=10000, seed=MASTER).to_dict()
    assert rss == v["result"]["decision"]
    receipt = next(json.loads(text) for split, text, _ in receipts if split == "tier_b")
    assert (
        all(rss[k] == receipt[k] for k in rss)
        and receipt["seeds"] == list(S)
        and receipt["scheme"] == "ABBA"
    )
    if rss["verdict"] == "KEEP":
        assert v["result"]["promoted"] and v["champion"] == "transport"
    return rss


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    print(json.dumps(verify(parser.parse_args().directory), indent=2))
