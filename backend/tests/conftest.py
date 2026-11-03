"""Tests run against a real Postgres, never a mock (DESIGN.md §9).

TEST_DATABASE_URL points at it, for example:
  docker run --rm -d -p 127.0.0.1:55432:5432 -e POSTGRES_PASSWORD=test postgres:17.6-alpine
  TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/postgres pytest
"""

from __future__ import annotations

import http.server
import os
import socket
import threading
from collections.abc import Iterator

import pytest


@pytest.fixture
def database_conninfo() -> str:
    conninfo = os.environ.get("TEST_DATABASE_URL")
    if not conninfo:
        pytest.fail("TEST_DATABASE_URL is not set (see tests/conftest.py)")
    return conninfo


@pytest.fixture
def closed_port_url() -> str:
    """A URL on which nothing is listening."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{s.getsockname()[1]}"


@pytest.fixture
def coordinator_stub() -> Iterator[str]:
    """Answers /healthz like the coordinator's admin port."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/healthz" else 404)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
