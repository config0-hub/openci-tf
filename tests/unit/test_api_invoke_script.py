# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""scripts/api_invoke.sh against a local HTTP server."""
from __future__ import annotations

import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ERROR_BODY = '{"error": "folder is not registered"}'


class _BadRequest(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = _ERROR_BODY.encode()
        self.send_response(400)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


def test_http_400_prints_status_and_body_and_exits_1(tmp_path: Path) -> None:
    server = HTTPServer(("127.0.0.1", 0), _BadRequest)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    terraform = tmp_path / "terraform"
    terraform.write_text(
        f"#!/usr/bin/env bash\nprintf 'http://127.0.0.1:{server.server_port}/'\n"
    )
    terraform.chmod(0o755)
    env = os.environ | {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "AWS_ACCESS_KEY_ID": "test",
        "AWS_SECRET_ACCESS_KEY": "test",
        "AWS_REGION": "us-east-1",
    }
    try:
        completed = subprocess.run(
            [_REPO_ROOT / "scripts/api_invoke.sh", "GET", "/runs/run-1"],
            cwd=_REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        server.shutdown()
        server.server_close()

    assert completed.returncode == 1
    assert completed.stdout == ""
    assert completed.stderr == f"HTTP 400: {_ERROR_BODY}\n"
