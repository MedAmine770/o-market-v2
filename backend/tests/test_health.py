from __future__ import annotations

from fastapi.testclient import TestClient

from omarket.app import create_app
from omarket.config import Settings


def client(database: str, coordinator: str) -> TestClient:
    return TestClient(create_app(Settings(database, coordinator)))


def test_ready_when_database_and_coordinator_answer(database_conninfo, coordinator_stub):
    with client(database_conninfo, coordinator_stub) as c:
        response = c.get("/api/readyz")
    assert response.status_code == 200
    assert response.json()["checks"] == {"database": True, "coordinator": True}


def test_not_ready_when_the_coordinator_is_down(database_conninfo, closed_port_url):
    with client(database_conninfo, closed_port_url) as c:
        response = c.get("/api/readyz")
    assert response.status_code == 503
    assert response.json()["checks"] == {"database": True, "coordinator": False}


def test_not_ready_when_the_database_is_down_but_still_alive(closed_port_url, coordinator_stub):
    database = closed_port_url.replace("http://", "postgresql://postgres@")
    with client(database, coordinator_stub) as c:
        ready = c.get("/api/readyz")
        alive = c.get("/api/healthz")
    assert ready.status_code == 503
    assert ready.json()["checks"] == {"database": False, "coordinator": True}
    assert alive.status_code == 200
