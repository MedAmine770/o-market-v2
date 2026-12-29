"""Tests run against a real Postgres, never a mock (DESIGN.md §9).

TEST_DATABASE_URL points at it, for example:
  docker run --rm -d -p 127.0.0.1:55432:5432 -e POSTGRES_PASSWORD=test postgres:17.6-alpine
  TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/postgres pytest

Each test gets its own new database. The coordinator is replaced by an in-memory
fake here; scripts/smoke.sh runs the real one.
"""

from __future__ import annotations

import http.server
import os
import socket
import threading
import uuid
from collections.abc import Iterator
from dataclasses import replace

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

from omarket.app import create_app
from omarket.config import Settings
from omarket.reconciler import reconcile_once


@pytest.fixture
def database_conninfo() -> Iterator[str]:
    admin = os.environ.get("TEST_DATABASE_URL")
    if not admin:
        pytest.fail("TEST_DATABASE_URL is not set (see tests/conftest.py)")
    name = f"test_{uuid.uuid4().hex}"
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")
    yield make_conninfo(**{**conninfo_to_dict(admin), "dbname": name})
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE {name} WITH (FORCE)")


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


class FakeCoordinator:
    """The coordinator's REST behaviour, driven by the test."""

    def __init__(self):
        self.jobs: dict[str, dict] = {}
        self.by_key: dict[str, str] = {}
        self.down = False
        self.node_list: list[dict] = []
        self.cancels: list[str] = []

    def _check(self) -> None:
        if self.down:
            raise httpx.ConnectError("coordinator down")

    async def healthy(self) -> bool:
        return not self.down

    async def submit(self, spec: dict) -> dict:
        self._check()
        key = spec["idempotency_key"]
        if key in self.by_key:
            return self.jobs[self.by_key[key]]
        job_id = f"orch-{uuid.uuid4()}"
        self.by_key[key] = job_id
        self.jobs[job_id] = {"job_id": job_id, "idempotency_key": key, "state": "queued",
                             "reason": "", "attempt": 0, "node": None, "exit_code": None,
                             "attempts": [], "spec": spec}
        return self.jobs[job_id]

    async def get(self, job_id: str) -> dict | None:
        self._check()
        return self.jobs.get(job_id)

    async def cancel(self, job_id: str) -> None:
        self._check()
        self.cancels.append(job_id)
        job = self.jobs[job_id]
        if job["state"] not in ("succeeded", "failed", "lost"):
            job["state"] = "cancelled"
            job["node"] = None

    async def nodes(self) -> list[dict]:
        self._check()
        return self.node_list

    # What the test drives:
    def for_job(self, our_id) -> dict:
        return self.jobs[self.by_key[str(our_id)]]

    def run_on(self, our_id, node: str) -> dict:
        """A new attempt, which reports `started` on `node`."""
        job = self.for_job(our_id)
        job["attempt"] += 1
        job.update(state="running", node=node)
        job["attempts"].append({"attempt": job["attempt"], "node": node, "image_pulled": False})
        return job

    def assign_without_start(self, our_id, node: str) -> dict:
        job = self.for_job(our_id)
        job["attempt"] += 1
        job.update(state="starting", node=node)
        job["attempts"].append({"attempt": job["attempt"], "node": node, "image_pulled": None})
        return job

    def finish(self, our_id, state: str, exit_code: int | None = 0, reason: str = "") -> None:
        job = self.for_job(our_id)
        job.update(state=state, exit_code=exit_code, reason=reason, node=None)


class Harness:
    """A running app, its fake coordinator, and helpers for what tests repeat."""

    def __init__(self, app, coordinator: FakeCoordinator, settings: Settings):
        self.app = app
        self.coordinator = coordinator
        self.settings = settings
        self.client = TestClient(app)

    def __enter__(self):
        self.client.__enter__()
        for _ in range(100):  # migrations run in the background
            if self.app.state.migrated:
                return self
            threading.Event().wait(0.05)
        raise AssertionError("migrations did not finish")

    def __exit__(self, *exc):
        self.client.__exit__(*exc)

    def user(self, email: str | None = None) -> TestClient:
        """A new signed-up user, with their own cookie jar."""
        c = TestClient(self.app)
        c.portal = self.client.portal  # requests run on the app's event loop, not a new one
        response = c.post("/api/auth/signup", json={"email": email or f"{uuid.uuid4().hex}@x.io",
                                                    "password": "correct horse"})
        assert response.status_code == 201, response.text
        return c

    def host(self, owner: TestClient, name: str = "box") -> dict:
        response = owner.post("/api/hosts", json={"name": name})
        assert response.status_code == 201, response.text
        return response.json()

    def node_id(self, host: dict) -> str:
        return self.sql("SELECT node_id FROM hosts WHERE id = %s", (host["id"],))[0]["node_id"]

    def sql(self, query: str, params=()) -> list[dict]:
        conninfo = self.settings.database_conninfo
        with psycopg.connect(conninfo, row_factory=dict_row, autocommit=True) as conn:
            cursor = conn.execute(query, params)
            return cursor.fetchall() if cursor.description else []

    def reconcile(self) -> None:
        self.client.portal.call(reconcile_once, self.app.state.pool, self.coordinator,
                                self.settings)

    def balance(self, user: TestClient) -> int:
        return user.get("/api/me").json()["balance"]

    def audit(self) -> list[str]:
        from omarket.ledger import audit

        async def run():
            async with self.app.state.pool.connection() as conn:
                return await audit(conn)

        return self.client.portal.call(run)

    def run(self, coroutine_function, *args):
        return self.client.portal.call(coroutine_function, *args)


@pytest.fixture
def harness(database_conninfo, tmp_path) -> Iterator[Harness]:
    settings = Settings(database_conninfo, "http://unused", blob_dir=str(tmp_path / "blobs"),
                        cluster_token="cluster-secret", reconcile_interval_s=None)
    coordinator = FakeCoordinator()
    with Harness(create_app(settings, coordinator), coordinator, settings) as h:
        yield h


@pytest.fixture
def small_grant(harness) -> Harness:
    """Users start with 100 credits instead of the default grant."""
    harness.settings = replace(harness.settings, signup_grant=100)
    harness.app.state.settings = harness.settings
    return harness
