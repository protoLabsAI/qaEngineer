#!/usr/bin/env python3
"""Flip Vera between her LOCAL and CLOUD model lanes, instantly, on the live instance.

    vera-lane            # status: which lane is live (or "mixed" — a half-edit)
    vera-lane local      # protolabs/smart on the local replicas (the normal lane)
    vera-lane cloud      # Claude Sonnet 5.5 on the subscription, the whole panel included

    # From any tailnet host (e.g. the orchestrator), over HTTP instead of `docker exec`:
    VERA_TOKEN=... vera-lane cloud --url http://your-host:7870

OVER HTTP. The operator API answers on a private network behind the same bearer
as A2A (`A2A_AUTH_TOKEN`), so a caller already delegating to Vera holds the credential.
`--url` switches the transport; the token comes from `VERA_TOKEN` (or `A2A_AUTH_TOKEN`),
never from argv, so it stays out of process lists and shell history.

WHY A LANE IS MORE THAN `model.name`. Two parts of the panel never read the main model: the
structural engine (clawpatch) and the base verifier call an OpenAI-compatible endpoint named by
`pr_reviewer.gateway_base_url`, with the key in `pr_reviewer.gateway_api_key_env` and the model
in `pr_reviewer.model`. Those three are ONE decision, so every flip sets all of them:
  * local clears them: the host's own gateway and key, and clawpatch's `protolabs/smart` default;
  * cloud points them at Vera's own Claude passthrough, which serves Claude model ids only and
    exists only while the main model is on `anthropic-oauth`.
Setting the model without the endpoint is what broke every structural pass on 2026-12-29: the
passthrough answered 400 to `protolabs/cloud`, and after a flip to local it was not there at all.

`model.provider` changes with `model.name` (protoAgent#2623: one decision), and
`reasoning_effort` is cleared on every flip because it is lane-specific (a leftover `high` 400s
on the local backend).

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
import json
import os
import sys
import urllib.error
import urllib.request

from vera_api import operator_api_get, operator_api_post

LANES: dict[str, dict] = {
    "local": {
        "model": {"name": "protolabs/smart", "provider": "openai", "reasoning_effort": ""},
        "pr_reviewer": {"model": "", "gateway_base_url": "", "gateway_api_key_env": ""},
    },
    "cloud": {
        "model": {"name": "claude-sonnet-5-5", "provider": "anthropic-oauth", "reasoning_effort": ""},
        "pr_reviewer": {
            "model": "claude-sonnet-5-5",
            "gateway_base_url": "http://127.0.0.1:7870/api/models/anthropic-oauth/v1",
            "gateway_api_key_env": "A2A_AUTH_TOKEN",
        },
    },
}


class HttpApi:
    """The operator API over the tailnet: same calls as ``vera_api``, no ``docker exec``."""

    def __init__(self, url: str, token: str) -> None:
        self.url, self.token = url.rstrip("/"), token

    def _call(self, path: str, body: dict | None, timeout_s: int) -> dict:
        req = urllib.request.Request(
            self.url + path,
            data=None if body is None else json.dumps(body).encode(),
            method="GET" if body is None else "POST",
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            # Auth is the caller's problem (exit 2, like an unreachable host). Any other status
            # on a POST that carries a JSON body is the API's ANSWER — a refused config write or
            # a failed probe — so hand it back to be judged (exit 1), as `curl -s` does.
            if body is None or exc.code in (401, 403):
                # A GET has no "answer" to judge — a config read that errored must never pass
                # for an empty config (status "mixed" at exit 0, a flip POSTed blind).
                raise
            try:
                body = json.loads(exc.read() or b"null")
            except ValueError:
                raise exc from None
            if not isinstance(body, dict):
                raise
            return {"ok": False, "error": f"HTTP {exc.code}", **body}

    def get(self, path: str) -> dict:
        return self._call(path, None, 25)

    def post(self, path: str, body: dict, timeout_s: int) -> dict:
        return self._call(path, body, timeout_s)


class ExecApi:
    """The operator API from the Docker host, through ``docker exec`` (``vera_api``)."""

    def __init__(self, container: str) -> None:
        self.container = container

    def get(self, path: str) -> dict:
        return operator_api_get(self.container, path)

    def post(self, path: str, body: dict, timeout_s: int) -> dict:
        return operator_api_post(self.container, path, body, timeout_s=timeout_s)


def read_config(api) -> dict:
    """The live config, or raise. Both transports can hand back an error body instead of a
    config (`curl -s` on a 500 returns `{"detail": ...}`); reading that as `{}` would report
    "mixed" at exit 0 and let a flip POST against a config it never read."""
    doc = api.get("/api/config")
    cfg = doc.get("config") if isinstance(doc, dict) else None
    if not isinstance(cfg, dict) or not cfg:
        raise RuntimeError(f"GET /api/config returned no config: {str(doc)[:200]}")
    return cfg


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
    ap.add_argument("--container", default="vera", help="docker exec target (the default transport)")
    ap.add_argument("--url", help="operator API over HTTP, e.g. http://your-host:7870 (token: VERA_TOKEN)")
    ap.add_argument("--json", action="store_true", help="one JSON object on stdout (for a tool wrapper)")
    args = ap.parse_args()
    code, lane, cfg, line = run(args)
    if args.json:
        print(json.dumps({"ok": code == 0, "exit": code, "lane": lane, "config": summary(cfg), "detail": line}))
    else:
        print(line)
    return code


def summary(cfg: dict) -> dict:
    model, prr = cfg.get("model") or {}, cfg.get("pr_reviewer") or {}
    return {
        "main": model.get("name"),
        "provider": model.get("provider"),
        "structural_verifier": prr.get("model") or "",
        "deep_finder": prr.get("deep_finder_model"),
        "fallback": (cfg.get("routing") or {}).get("fallback_models"),
    }


def run(args, api=None) -> tuple[int, str | None, dict, str]:
    """(exit code, live lane or None when unreachable, live config, one-line report).
    ``api`` is injectable (tests); otherwise ``--url`` picks HTTP and its absence docker exec."""
    if api is None and args.url:
        token = os.environ.get("VERA_TOKEN") or os.environ.get("A2A_AUTH_TOKEN") or ""
        if not token:
            return 2, None, {}, "UNREACHABLE: --url needs the operator bearer in VERA_TOKEN (or A2A_AUTH_TOKEN)"
        api = HttpApi(args.url, token)
    elif api is None:
        api = ExecApi(args.container)

    try:
        cfg = read_config(api)
        if args.lane == "status":
            return 0, lane_of(cfg), cfg, f"{lane_of(cfg)}: {describe(cfg)}"
        if lane_of(cfg) != args.lane:
            res = api.post("/api/config", {"config": LANES[args.lane]}, timeout_s=60)
            if not res.get("ok"):
                return 1, lane_of(cfg), cfg, f"FAILED: config POST refused: {res}"
            cfg = read_config(api)
        probe = api.post("/api/config/test-model", {}, timeout_s=90)
    except Exception as exc:  # noqa: BLE001 — operational, exit 2
        return 2, None, {}, f"UNREACHABLE: {exc}"

    live = lane_of(cfg)
    if live != args.lane:
        return 1, live, cfg, f"FAILED: asked for {args.lane}, live config reads {live}: {describe(cfg)}"
    if not probe.get("ok"):
        return 1, live, cfg, f"FAILED: {args.lane} is set but the model probe failed: {probe.get('error')}"
    return 0, live, cfg, f"{live}: {describe(cfg)} · probe ok"


if __name__ == "__main__":
    sys.exit(main())
