"""Tests for `scripts/vera_lane.py`'s lane detection — the rule `status` and the post-flip
read-back both trust. A wrong answer here either reports a half-edited config as a clean
lane, or fails a flip that actually landed.

    python3 -m unittest discover tests -v
"""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from vera_lane import LANES, lane_of  # noqa: E402


def live(lane: str) -> dict:
    """A live-config body on ``lane``, carrying the keys a flip leaves alone."""
    cfg = copy.deepcopy(LANES[lane])
    cfg["model"].update(temperature=0.2, api_base="http://gateway:4000/v1")
    cfg["pr_reviewer"]["deep_finder_model"] = "anthropic-oauth:claude-sonnet-5-5"
    cfg["routing"] = {"fallback_models": ["protolabs/cloud"]}
    return cfg


class LaneOf(unittest.TestCase):
    def test_each_lane_reads_back_as_itself(self):
        for lane in LANES:
            self.assertEqual(lane_of(live(lane)), lane)

    def test_name_flipped_without_provider_is_mixed(self):
        cfg = live("local")
        cfg["model"]["name"] = "claude-sonnet-5-5"
        self.assertEqual(lane_of(cfg), "mixed")

    def test_cloud_main_with_unset_verifier_model_is_mixed(self):
        # The half-edit that fails the base verifier closed: main on OAuth, verifier borrowing it.
        cfg = live("cloud")
        cfg["pr_reviewer"]["model"] = ""
        self.assertEqual(lane_of(cfg), "mixed")

    def test_leftover_reasoning_effort_is_mixed(self):
        cfg = live("local")
        cfg["model"]["reasoning_effort"] = "high"
        self.assertEqual(lane_of(cfg), "mixed")

    def test_missing_pr_reviewer_key_counts_as_empty(self):
        cfg = live("local")
        del cfg["pr_reviewer"]["model"]
        self.assertEqual(lane_of(cfg), "local")


if __name__ == "__main__":
    unittest.main()
