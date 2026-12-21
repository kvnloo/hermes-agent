"""Run offline from this directory with the pinned Octave checkout on PYTHONPATH."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import catalog
import collect
import frontier
import fork_delta
import rank
import split

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import bench  # noqa: E402


def fixture(name):
    return json.loads((HERE / (name + ".json")).read_text())


class Stream(unittest.TestCase):
    def test_terminal(self):
        msg = json.dumps(dict(type="text"))
        last = json.dumps(dict(type="result", result="ok"))
        logs, final = bench.parse_stream(msg + "\n" + last + "\n")
        self.assertEqual(final["result"], "ok")
        self.assertEqual(logs[-1], final)
        for bad in ("", msg, last + "\n" + msg, last + "\n" + last, "[]", "{"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                bench.parse_stream(bad)

    def test_timing_boundaries(self):
        events = [
            (10, dict(type="system", subtype="init")),
            (20, dict(type="tool_use", name="read_file")),
            (30, dict(type="tool_result", name="read_file")),
            (40, dict(type="result", session_id="x", exit_code=0)),
        ]

        def run(e):
            return split.timings(e, 0, 50, ["read_file"])

        self.assertEqual(run(events)["first_use"], 10 / 1e6)
        for bad in (
            events[:2] + events[-1:],
            events[1:],
            events[:-1],
            [*events[:-1], (55, events[-1][1])],
            [events[0], (20, events[2][1]), (30, events[1][1]), events[-1]],
        ):
            with self.assertRaises(ValueError):
                run(bad)

    def test_live_parity(self):
        rows = [
            json.loads(line) for line in (HERE / "split.jsonl").read_text().splitlines()
        ]
        self.assertGreater(rank.live(rows)["wall"], 0)
        with self.assertRaises(ValueError):
            rank.live(rows[:-1])
        for section, key, value in [
            ("checks", "fresh", False),
            ("ms", "wall", 1),
            ("ms", "turn", float("nan")),
        ]:
            with (
                patch.dict(rows[0][section], {key: value}),
                self.assertRaises(ValueError),
            ):
                rank.live(rows)


class Sampling(unittest.TestCase):
    def test_source(self):
        self.assertEqual(collect.detect("# runAskTurn(\nrunAskTurn("), {"thin": [2]})
        meta = dict(
            type="blob", mode="100644", path="src/module.py", sha="0" * 40, size=3
        )
        self.assertTrue(collect.valid(meta))
        for bad in ("src/test_thing.py", "../module.py", "a/../module.py"):
            self.assertFalse(collect.valid(dict(meta, path=bad)))
        self.assertFalse(collect.valid(dict(meta, mode="120000")))
        self.assertFalse(collect.NAME.fullmatch("a/b/../c"))
        with self.assertRaises(ValueError):
            collect.verified(b"bad", meta)

    def test_novel_diff(self):
        lead = dict(repo="example/project", sha="1" * 40)
        item = dict(
            sha=lead["sha"],
            files=[
                dict(
                    filename="src/module.ts",
                    status="added",
                    patch="+const UnclassifiedExample = true;",
                )
            ],
        )
        with patch.object(collect, "get", return_value=item):
            self.assertEqual(
                frontier.inspect(lead)["unmapped_declarations"], ["UnclassifiedExample"]
            )
            with self.assertRaises(ValueError):
                frontier.inspect(dict(lead, sha="2" * 40))

    def test_fork_ancestry(self):
        base, head, common = "1" * 40, "2" * 40, "3" * 40

        def result(a, b, shared, status):
            return dict(
                base_commit=dict(sha=base),
                merge_base_commit=dict(sha=shared),
                ahead_by=a,
                behind_by=b,
                status=status,
            )

        for a, b, shared, status, review in [
            (0, 2, head, "behind", False),
            (1, 0, base, "ahead", True),
            (2, 3, common, "diverged", True),
        ]:
            self.assertEqual(
                fork_delta.classify(base, head, result(a, b, shared, status))[
                    "review_diff"
                ],
                review,
            )
        for bad in [
            result(0, 1, common, "behind"),
            result(1, 0, base, "behind"),
            result(-1, 1, common, "diverged"),
        ]:
            with self.assertRaises(ValueError):
                fork_delta.classify(base, head, bad)
        with patch.object(
            collect, "get", return_value=dict(full_name="u/project", private=True)
        ) as get:
            with self.assertRaises(ValueError):
                fork_delta.inspect(base, "u/project", head)
            self.assertEqual(get.call_count, 1)

    def test_delta(self):
        snap = fixture("snapshot")
        same = rank.plan(snap, snap)
        self.assertEqual(same, rank.plan(snap, snap))
        for x in ("gaps", "changes", "commit_leads"):
            self.assertEqual(same[x], [])
        self.assertTrue(all(q["deploy"] is False for q in same["queue"]))
        new = fixture("snapshot")
        r = new["repos"][0]
        r["complete"] = False
        r["head"] = "1" * 40
        r["files"][0]["oid"] = "2" * 40
        out = rank.plan(new, snap)
        self.assertIn(r["repo"], out["gaps"])
        self.assertEqual(
            out["changes"][0]["changed_in_sample"], [r["files"][0]["path"]]
        )


class Evidence(unittest.TestCase):
    def test_replay(self):
        data = fixture("phase")
        scores = rank.replay(data)
        self.assertEqual(set(scores), {"thin", "connect"})
        for value in scores.values():
            self.assertEqual(value["scope"], "runtime.describe only")
        panel = data["panels"]["thin"]
        row = panel["rows"][0]
        for obj, k, v in [
            (data["provenance"], "probe.py", ""),
            (row, "same", False),
            (row, "arm", "other"),
            (row, "seed", -1),
            (row, "total", True),
            (row, "total", float("nan")),
            (panel, "rows", panel["rows"][:-1]),
            (panel, "control", "KEEP"),
            (panel["decision"], "wins", 0),
        ]:
            with (
                self.subTest(k=k),
                patch.dict(obj, {k: v}),
                self.assertRaises(ValueError),
            ):
                rank.replay(data)

    def test_cache(self):
        def convert(t):
            return [dict(parameters=x["function"]["parameters"]) for x in t]

        catalog.controls(
            [
                dict(function=dict(parameters=dict(a=1))),
                dict(function=dict(parameters=dict(b=2))),
            ],
            convert,
        )
        data = fixture("catalog")
        self.assertEqual(rank.screen(data)["wins"], data["summary"]["wins"])
        for obj, k, v in [
            (data, "wire_controls", False),
            (data, "script_sha256", ""),
            (data["rows"][0], "us", True),
            (data["rows"][0], "arm", "cached"),
            (data["summary"], "wins", -1),
        ]:
            with (
                self.subTest(k=k),
                patch.dict(obj, {k: v}),
                self.assertRaises(ValueError),
            ):
                rank.screen(data)


if __name__ == "__main__":
    unittest.main()
