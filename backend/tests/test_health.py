from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from omarket.app import create_app
from omarket.config import Settings


def readyz_eventually(c: TestClient, expected: dict) -> None:
    """Migrations run in the background, so the database check turns true shortly after start."""
    deadline = time.monotonic() + 10
    while True:
        body = c.get("/api/readyz").json()
        if body["checks"] == expected or time.monotonic() > deadline:
            assert body["checks"] == expected
            return
        time.sleep(0.05)


def client(database: str, coordinator: str, tmp_path) -> TestClient:
    return TestClient(create_app(Settings(database, coordinator, blob_dir=str(tmp_path),
                                          reconcile_interval_s=None)))


def test_ready_when_database_and_coordinator_answer(database_conninfo, coordinator_stub, tmp_path):
    with client(database_conninfo, coordinator_stub, tmp_path) as c:
        readyz_eventually(c, {"database": True, "coordinator": True})
        assert c.get("/api/readyz").status_code == 200


def test_not_ready_when_the_coordinator_is_down(database_conninfo, closed_port_url, tmp_path):
    with client(database_conninfo, closed_port_url, tmp_path) as c:
        readyz_eventually(c, {"database": True, "coordinator": False})
        assert c.get("/api/readyz").status_code == 503


def test_not_ready_when_the_database_is_down_but_still_alive(closed_port_url, coordinator_stub,
                                                             tmp_path):
    database = closed_port_url.replace("http://", "postgresql://postgres@")
    with client(database, coordinator_stub, tmp_path) as c:
        ready = c.get("/api/readyz")
        alive = c.get("/api/healthz")
    assert ready.status_code == 503
    assert ready.json()["checks"] == {"database": False, "coordinator": True}
    assert alive.status_code == 200


@pytest.mark.parametrize("path", ["/api/docs", "/api/openapi.json"])
def test_api_docs_are_off_unless_asked_for(monkeypatch, path):
    monkeypatch.delenv("API_DOCS", raising=False)
    assert TestClient(create_app()).get(path).status_code == 404
    monkeypatch.setenv("API_DOCS", "1")
    assert TestClient(create_app()).get(path).status_code == 200
