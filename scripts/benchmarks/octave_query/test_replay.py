"""Offline only. No Hermes or fx calls."""

import json
import unittest

from replay import DATA, replay


class ReplayTest(unittest.TestCase):
    def setUp(self):
        self.blocks = json.loads(DATA.read_text())

    def test_measured_panel(self):
        result = replay(self.blocks)
        self.assertEqual(result["arms"]["fx"]["correct"], 7)
        self.assertEqual(result["arms"]["classic"]["clean"], 8)
        self.assertEqual(result["arms"]["transport"]["clean"], 16)
        self.assertEqual(result["paired"]["rss_mib"]["verdict"], "KEEP")
        self.assertEqual(result["paired"]["wall_ms"]["verdict"], "INCONCLUSIVE")
        self.assertEqual(result["paired"]["wall_ms"]["wins"], 4)
        self.assertEqual([b["task"] for b in result["slower_blocks"]].count("edit"), 2)

    def test_incomplete(self):
        with self.assertRaisesRegex(ValueError, "panel size"):
            replay(self.blocks[:-1])

    def test_out_of_order(self):
        r = self.blocks[0]["runs"]
        r[0], r[1] = r[1], r[0]
        with self.assertRaisesRegex(ValueError, "arm order"):
            replay(self.blocks)

    def test_tool_drift(self):
        self.blocks[0]["runs"][1]["guards"]["same_tools"] = 0
        with self.assertRaisesRegex(ValueError, "parity"):
            replay(self.blocks)

    def test_nonfinite(self):
        self.blocks[0]["runs"][3]["rss_mib"] = float("nan")
        with self.assertRaisesRegex(ValueError, "metrics"):
            replay(self.blocks)

    def test_stream_diff(self):
        self.blocks[1]["runs"][2].update(classic_diff=True, clean_payload=False)
        with self.assertRaisesRegex(ValueError, "output"):
            replay(self.blocks)

    def test_extra_tool(self):
        self.blocks[0]["runs"][0]["tools"].append("write_file")
        with self.assertRaisesRegex(ValueError, "tool trace"):
            replay(self.blocks)


if __name__ == "__main__":
    unittest.main()
