"""vera-watchdog.sh's alerting state machine: transitions page, standing failures do not.

Runs the real script against stub checks (a fake $HOME/.local/bin) and a local webhook.
"""

from __future__ import annotations

import http.server
import os
import subprocess
import threading
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "vera-watchdog.sh"
STUBS = {
    "oauth": "vera-oauth-health.py",
    "fallback": "vera-model-fallback.py",
    "health": "vera-review-health.py",
}


class _Hook(http.server.BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("content-length", 0))).decode()
        self.server.posts.append(body)
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def dog(tmp_path):
    server = http.server.HTTPServer(("127.0.0.1", 0), _Hook)
    server.posts = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    bin_dir = tmp_path / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    rc_file = tmp_path / "rc"
    for name in STUBS.values():
        stub = bin_dir / name
        stub.write_text(f'#!/bin/sh\necho "stub verdict"\nexit "$(cat {rc_file})"\n')
        stub.chmod(0o755)

    def run(
        rc: int,
        mode: str = "oauth",
        *,
        hook_up: bool = True,
        realert_hours: str = "24",
        stamp: Path | None = None,
    ):
        rc_file.write_text(str(rc))
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "VERA_REALERT_HOURS": realert_hours,
            "DISCORD_WEBHOOK_ALERTS": f"http://127.0.0.1:{server.server_port if hook_up else 1}/hook",
        }
        if stamp is not None:
            env["VERA_WATCHDOG_STAMP"] = str(stamp)
        before = len(server.posts)
        proc = subprocess.run(
            ["bash", str(SCRIPT), mode],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == rc  # the check's exit code always passes through
        return server.posts[before:]

    yield run
    server.shutdown()


def test_standing_failure_alerts_once(dog):
    assert len(dog(1)) == 1
    assert dog(1) == []
    assert dog(1) == []


def test_changed_exit_code_alerts_again(dog):
    dog(1)
    posts = dog(2)
    assert len(posts) == 1 and "UNREACHABLE" in posts[0]


def test_recovery_posts_once(dog):
    dog(1)
    posts = dog(0)
    assert len(posts) == 1 and "RECOVERED" in posts[0]
    assert dog(0) == []


def test_never_failed_never_posts(dog):
    assert dog(0) == []


def test_realert_after_window(dog):
    dog(1)
    assert len(dog(1, realert_hours="0")) == 1


def test_failed_post_is_retried(dog):
    assert dog(1, hook_up=False) == []
    assert len(dog(1)) == 1


def test_failed_recovery_post_is_retried(dog):
    dog(1)
    assert dog(0, hook_up=False) == []
    posts = dog(0)
    assert len(posts) == 1 and "RECOVERED" in posts[0]


def test_fallback_is_never_deduplicated_and_never_recovers(dog):
    assert len(dog(1, "fallback")) == 1
    assert len(dog(1, "fallback")) == 1
    assert dog(0, "fallback") == []


def test_modes_keep_separate_state(dog):
    dog(1, "oauth")
    assert len(dog(1, "health")) == 1


def test_stamp_marks_that_the_check_ran(dog, tmp_path):
    stamp = tmp_path / "stamp"
    stamp.touch()
    dog(1, stamp=stamp)
    assert stamp.read_text().strip() == "ran"
