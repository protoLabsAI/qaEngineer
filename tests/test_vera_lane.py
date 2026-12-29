"""Tests for `scripts/vera_lane.py`: lane detection (the rule `status` and the post-flip
read-back both trust), `run()`'s exit codes, the `--json` tool contract, and how the HTTP
transport maps error statuses. A wrong answer here either reports a half-edited config as a
clean lane, fails a flip that actually landed, or tells the orchestrator "unreachable" when
the API actually refused it.

    python3 -m unittest discover tests -v
"""

from __future__ import annotations

import copy
import io
import json
import sys
import unittest
import urllib.error
from argparse import Namespace
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import vera_lane  # noqa: E402
from vera_lane import LANES, HttpApi, lane_of, run  # noqa: E402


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

    def test_panel_model_and_endpoint_always_move_together(self):
        # 2026-12-29: a flip that left the Claude endpoint behind failed every structural pass.
        local, cloud = LANES["local"]["pr_reviewer"], LANES["cloud"]["pr_reviewer"]
        self.assertEqual(local.keys(), cloud.keys())
        self.assertFalse(any(local.values()))
        self.assertTrue(cloud["model"].startswith("claude-"))
        self.assertIn("anthropic-oauth", cloud["gateway_base_url"])
        cfg = live("local")
        cfg["pr_reviewer"]["gateway_base_url"] = cloud["gateway_base_url"]
        self.assertEqual(lane_of(cfg), "mixed")

    def test_leftover_reasoning_effort_is_mixed(self):
        cfg = live("local")
        cfg["model"]["reasoning_effort"] = "high"
        self.assertEqual(lane_of(cfg), "mixed")

    def test_missing_pr_reviewer_key_counts_as_empty(self):
        cfg = live("local")
        del cfg["pr_reviewer"]["model"]
        self.assertEqual(lane_of(cfg), "local")



class FakeApi:
    """The operator API as `run` sees it: a live config that a config POST deep-merges into."""

    def __init__(self, lane: str, *, post_ok: bool = True, apply: bool = True, probe_ok: bool = True):
        self.cfg, self.post_ok, self.apply, self.probe_ok = live(lane), post_ok, apply, probe_ok
        self.posts: list[tuple[str, dict]] = []

    def get(self, path):
        return {"config": copy.deepcopy(self.cfg)}

    def post(self, path, body, timeout_s):
        self.posts.append((path, body))
        if path == "/api/config/test-model":
            return {"ok": self.probe_ok, "error": "" if self.probe_ok else "429 rate limited"}
        if not self.post_ok:
            return {"ok": False, "error": "HTTP 422", "detail": "bad body"}
        if self.apply:
            for section, keys in body["config"].items():
                self.cfg.setdefault(section, {}).update(keys)
        return {"ok": True}


def args(lane: str) -> Namespace:
    return Namespace(lane=lane, url=None, container="vera")


class Run(unittest.TestCase):
    def test_status_reads_without_writing(self):
        api = FakeApi("local")
        self.assertEqual(run(args("status"), api)[:2], (0, "local"))
        self.assertEqual(api.posts, [])

    def test_flip_posts_the_whole_lane_then_probes(self):
        api = FakeApi("local")
        code, lane, _, _ = run(args("cloud"), api)
        self.assertEqual((code, lane), (0, "cloud"))
        self.assertEqual(api.posts[0], ("/api/config", {"config": LANES["cloud"]}))
        self.assertEqual(api.posts[-1][0], "/api/config/test-model")

    def test_already_on_lane_only_probes(self):
        api = FakeApi("cloud")
        self.assertEqual(run(args("cloud"), api)[0], 0)
        self.assertEqual([p for p, _ in api.posts], ["/api/config/test-model"])

    def test_refused_post_is_failed_not_unreachable(self):
        code, _, _, line = run(args("cloud"), FakeApi("local", post_ok=False))
        self.assertEqual(code, 1)
        self.assertIn("refused", line)

    def test_post_that_did_not_land_is_failed(self):
        code, lane, _, _ = run(args("cloud"), FakeApi("local", apply=False))
        self.assertEqual((code, lane), (1, "local"))

    def test_failed_probe_is_failed(self):
        code, _, _, line = run(args("cloud"), FakeApi("local", probe_ok=False))
        self.assertEqual(code, 1)
        self.assertIn("429", line)

    def test_transport_error_is_unreachable(self):
        api = FakeApi("local")
        api.get = mock.Mock(side_effect=OSError("connection refused"))
        self.assertEqual(run(args("status"), api)[:2], (2, None))

    def test_config_read_that_returns_an_error_body_is_unreachable(self):
        # The exec path's `curl -s` on a 500: an error body, not a config. Must not read as `{}`.
        for doc in ({"detail": "Internal Server Error"}, {"config": {}}, ["not", "a", "dict"]):
            api = FakeApi("local")
            api.get = mock.Mock(return_value=doc)
            code, lane, _, _ = run(args("cloud"), api)
            self.assertEqual((code, lane), (2, None), doc)
            self.assertEqual(api.posts, [], "a flip must never POST against a config it never read")

    def test_url_without_token_is_unreachable(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            code, _, _, line = run(Namespace(lane="status", url="http://x", container="vera"))
        self.assertEqual(code, 2)
        self.assertIn("VERA_TOKEN", line)


class JsonContract(unittest.TestCase):
    def test_json_output_shape(self):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["vera-lane", "cloud", "--json"]), \
                mock.patch.object(vera_lane, "ExecApi", lambda _c: FakeApi("local")), \
                mock.patch("sys.stdout", out):
            code = vera_lane.main()
        doc = json.loads(out.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(set(doc), {"ok", "exit", "lane", "config", "detail"})
        self.assertEqual((doc["ok"], doc["exit"], doc["lane"]), (True, 0, "cloud"))
        self.assertEqual(doc["config"]["main"], "claude-sonnet-5-5")


def http_error(code: int, body: bytes) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://x/api/config", code, "err", {}, io.BytesIO(body))


class HttpErrors(unittest.TestCase):
    def call(self, exc):
        with mock.patch("urllib.request.urlopen", side_effect=exc):
            return HttpApi("http://x", "t").post("/api/config", {}, 5)

    def test_json_error_body_is_an_answer(self):
        res = self.call(http_error(422, b'{"detail": "bad body"}'))
        self.assertEqual((res["ok"], res["error"], res["detail"]), (False, "HTTP 422", "bad body"))

    def test_get_error_raises_even_with_a_json_body(self):
        with mock.patch("urllib.request.urlopen", side_effect=http_error(500, b'{"detail": "boom"}')):
            with self.assertRaises(urllib.error.HTTPError):
                HttpApi("http://x", "t").get("/api/config")

    def test_non_dict_json_error_body_raises(self):
        with self.assertRaises(urllib.error.HTTPError):
            self.call(http_error(422, b'["a", "list"]'))

    def test_auth_failure_raises(self):
        with self.assertRaises(urllib.error.HTTPError):
            self.call(http_error(401, b'{"detail": "Unauthorized"}'))

    def test_non_json_error_raises(self):
        with self.assertRaises(urllib.error.HTTPError):
            self.call(http_error(502, b"<html>bad gateway</html>"))


if __name__ == "__main__":
    unittest.main()
