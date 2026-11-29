#!/usr/bin/env python3
"""Flip Vera between her LOCAL and CLOUD model lanes, instantly, on the live instance.

    vera-lane            # status: which lane is live (or "mixed" — a half-edit)
    vera-lane local      # protolabs/smart on the local replicas (the normal lane)
    vera-lane cloud      # Claude Sonnet 5.5 on the subscription; gateway-only parts on DeepSeek

WHY A LANE IS MORE THAN `model.name`. Two parts of the panel never read the main model:
  * the structural engine (clawpatch) talks only to the gateway and defaults to
    `protolabs/smart` unless `pr_reviewer.model` names something else;
  * the base verifier is gateway-only too and, with `pr_reviewer.model` empty, borrows the
    host's `model.name` — which, on the cloud lane, is a native-OAuth name the gateway does
    not serve, so the verifier would fail closed.
So the cloud lane sets `pr_reviewer.model: protolabs/cloud` (DeepSeek, off-node) and the
local lane clears it. `model.provider` changes with `model.name` (protoAgent#2623: one
decision), and `reasoning_effort` is cleared on every flip because it is lane-specific (a
leftover `high` 400s on the local backend).

Left alone on purpose: `pr_reviewer.deep_finder_model` (the correctness / removed-behavior
lanes are on Sonnet in BOTH modes, with their own fall-back to the main model) and
`routing.fallback_models` (`protolabs/cloud` in both).

The flip is a deep-merge `POST /api/config`: it reloads the agent in place (no restart) and
the pr-reviewer dispatcher is reused across the reload (plugin#198). A panel already running
finishes on the lane it started on; the next one picks up the new lane. The new lane is
read back from the live config and probed with `/api/config/test-model` before this exits 0.

Seed config is NOT touched — `deploy/vera.langgraph-config.yaml` deliberately leaves the
`model:` block unpinned, so a fresh instance boots on the box default (the local lane).

Exit 0 = the requested lane is live and answers; 1 = it is not (prints why); 2 = Vera
could not be reached.
"""

from __future__ import annotations

import argparse
import sys

from vera_api import operator_api_get, operator_api_post

LANES: dict[str, dict] = {
    "local": {
        "model": {"name": "protolabs/smart", "provider": "openai", "reasoning_effort": ""},
        "pr_reviewer": {"model": ""},
    },
    "cloud": {
        "model": {"name": "claude-sonnet-5-5", "provider": "anthropic-oauth", "reasoning_effort": ""},
        "pr_reviewer": {"model": "protolabs/cloud"},
    },
}


def lane_of(cfg: dict) -> str:
    """Which lane the live config is on: a LANES key, or "mixed" when it matches neither."""
    for name, want in LANES.items():
        if all(
            str((cfg.get(section) or {}).get(key) or "") == str(value)
            for section, keys in want.items()
            for key, value in keys.items()
        ):
            return name
    return "mixed"


def describe(cfg: dict) -> str:
    model = cfg.get("model") or {}
    prr = cfg.get("pr_reviewer") or {}
    return (
        f"main={model.get('name')!r} ({model.get('provider')}) · "
        f"structural/verifier={prr.get('model') or '(main / clawpatch default)'!r} · "
        f"deep lanes={prr.get('deep_finder_model')!r} · "
        f"fallback={(cfg.get('routing') or {}).get('fallback_models')}"
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="Flip Vera between her local and cloud model lanes.")
    ap.add_argument("lane", nargs="?", choices=["status", *LANES], default="status")
    ap.add_argument("--container", default="vera")
    args = ap.parse_args()

    try:
        cfg = operator_api_get(args.container, "/api/config").get("config", {})
        if args.lane == "status":
            print(f"{lane_of(cfg)}: {describe(cfg)}")
            return 0
        if lane_of(cfg) != args.lane:
            res = operator_api_post(args.container, "/api/config", {"config": LANES[args.lane]}, timeout_s=60)
            if not res.get("ok"):
                print(f"FAILED: config POST refused: {res}")
                return 1
            cfg = operator_api_get(args.container, "/api/config").get("config", {})
        probe = operator_api_post(args.container, "/api/config/test-model", {}, timeout_s=90)
    except Exception as exc:  # noqa: BLE001 — operational, exit 2
        print(f"UNREACHABLE: {exc}")
        return 2

    live = lane_of(cfg)
    if live != args.lane:
        print(f"FAILED: asked for {args.lane}, live config reads {live}: {describe(cfg)}")
        return 1
    if not probe.get("ok"):
        print(f"FAILED: {args.lane} is set but the model probe failed: {probe.get('error')}")
        return 1
    print(f"{live}: {describe(cfg)} · probe ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
