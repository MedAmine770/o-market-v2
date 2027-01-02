"""What host agents may do. A host can only write to an attempt that the
coordinator says is currently on its own node."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from omarket import agent_api

PY = {"kind": "python", "script": "print('hi')", "max_runtime_s": 60}


def running_job(h, renter=None):
    renter = renter or h.user()
    owner = h.user()
    host = h.host(owner)
    job_id = renter.post("/api/jobs", json=PY).json()["id"]
    h.reconcile()
    h.coordinator.run_on(job_id, h.node_id(host))
    h.reconcile()
    orch_id = h.coordinator.for_job(job_id)["job_id"]
    return renter, host, job_id, orch_id


def agent(h, host) -> TestClient:
    c = TestClient(h.app, headers={"Authorization": f"Bearer {host['token']}"})
    c.portal = h.client.portal
    return c


def test_register_gives_the_node_id_and_cluster_token(harness):
    h = harness
    host = h.host(h.user())
    body = agent(h, host).post("/agent/register").json()
    assert body == {"node_id": h.node_id(host), "cluster_token": "cluster-secret"}


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": "x"}])
@pytest.mark.parametrize("method,path", [
    ("POST", "/agent/register"),
    ("POST", "/agent/jobs/j/attempts/1/logs?offset=0"),
    ("PUT", "/agent/jobs/j/attempts/1/output"),
    ("POST", "/agent/jobs/j/attempts/1/seal"),
])
def test_a_bad_token_is_refused(harness, method, path, headers):
    assert harness.client.request(method, path, headers=headers).status_code == 401


def test_logs_reach_the_renter(harness):
    h = harness
    renter, host, job_id, orch = running_job(h)
    a = agent(h, host)
    assert a.post(f"/agent/jobs/{orch}/attempts/1/logs?offset=0", content=b"hello ").json() == {"size": 6}
    assert a.post(f"/agent/jobs/{orch}/attempts/1/logs?offset=6", content=b"world").json() == {"size": 11}
    response = renter.get(f"/api/jobs/{job_id}/logs")
    assert response.content == b"hello world"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-type"].startswith("text/plain")


def test_a_repeated_log_chunk_is_not_stored_twice(harness):
    h = harness
    renter, host, job_id, orch = running_job(h)
    a = agent(h, host)
    a.post(f"/agent/jobs/{orch}/attempts/1/logs?offset=0", content=b"abc")
    assert a.post(f"/agent/jobs/{orch}/attempts/1/logs?offset=0", content=b"abcde").json() == {"size": 5}
    assert renter.get(f"/api/jobs/{job_id}/logs").content == b"abcde"


def test_a_log_gap_is_refused_and_reports_the_size(harness):
    h = harness
    _renter, host, _job_id, orch = running_job(h)
    response = agent(h, host).post(f"/agent/jobs/{orch}/attempts/1/logs?offset=5", content=b"x")
    assert response.status_code == 409 and response.json()["detail"] == {"size": 0}


def test_output_reaches_only_the_renter(harness):
    h = harness
    renter, host, job_id, orch = running_job(h)
    a = agent(h, host)
    assert a.put(f"/agent/jobs/{orch}/attempts/1/output", content=b"tar-bytes").json() == {"size": 9}
    assert a.post(f"/agent/jobs/{orch}/attempts/1/seal", json={}).status_code == 200
    response = renter.get(f"/api/jobs/{job_id}/output")
    assert response.content == b"tar-bytes"
    assert "attachment" in response.headers["content-disposition"]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert h.user().get(f"/api/jobs/{job_id}/output").status_code == 404


def test_output_over_the_cap_is_refused_and_not_kept(harness, monkeypatch):
    h = harness
    monkeypatch.setattr(agent_api, "MAX_OUTPUT_BYTES", 4)
    renter, host, job_id, orch = running_job(h)
    a = agent(h, host)
    assert a.put(f"/agent/jobs/{orch}/attempts/1/output", content=b"12345").status_code == 413
    a.post(f"/agent/jobs/{orch}/attempts/1/seal", json={})
    assert renter.get(f"/api/jobs/{job_id}/output").status_code == 404


def test_another_host_cannot_write_to_this_job(harness):
    h = harness
    renter, _host, job_id, orch = running_job(h)
    intruder = agent(h, h.host(h.user(), "intruder"))
    assert intruder.post(f"/agent/jobs/{orch}/attempts/1/logs?offset=0", content=b"x").status_code == 409
    assert intruder.put(f"/agent/jobs/{orch}/attempts/1/output", content=b"x").status_code == 409
    assert intruder.post(f"/agent/jobs/{orch}/attempts/1/seal", json={}).status_code == 409
    assert renter.get(f"/api/jobs/{job_id}/logs").content == b""
    assert h.sql("SELECT count(*) AS n FROM job_attempts")[0]["n"] == 0


def test_a_stale_attempt_cannot_write(harness):
    h = harness
    _renter, host, job_id, orch = running_job(h)
    h.coordinator.run_on(job_id, h.node_id(host))  # now attempt 2
    a = agent(h, host)
    assert a.post(f"/agent/jobs/{orch}/attempts/1/logs?offset=0", content=b"x").status_code == 409
    assert a.post(f"/agent/jobs/{orch}/attempts/1/seal", json={}).status_code == 409


def test_a_job_that_ended_cannot_be_written(harness):
    h = harness
    _renter, host, job_id, orch = running_job(h)
    h.coordinator.finish(job_id, "succeeded")
    assert agent(h, host).post(f"/agent/jobs/{orch}/attempts/1/seal", json={}).status_code == 409


def test_nothing_is_accepted_once_a_job_is_settled(harness):
    """Even if the coordinator still shows it running, as after a forced refund."""
    h = harness
    renter, host, job_id, orch = running_job(h)
    a = agent(h, host)
    a.post(f"/agent/jobs/{orch}/attempts/1/logs?offset=0", content=b"early")
    h.sql("UPDATE jobs SET settled_at = now() WHERE id = %s", (job_id,))
    assert a.post(f"/agent/jobs/{orch}/attempts/1/logs?offset=5", content=b"late").status_code == 409
    assert a.put(f"/agent/jobs/{orch}/attempts/1/output", content=b"late").status_code == 409
    assert a.post(f"/agent/jobs/{orch}/attempts/1/seal", json={}).status_code == 409
    assert renter.get(f"/api/jobs/{job_id}/logs").content == b"early"
    assert not h.app.state.blobs.output_path(job_id, 1).exists()
    assert h.sql("SELECT count(*) AS n FROM job_attempts")[0]["n"] == 0


def test_output_that_finishes_uploading_after_settlement_is_dropped(harness):
    h = harness
    _renter, host, job_id, orch = running_job(h)

    def body():
        yield b"first"
        h.sql("UPDATE jobs SET settled_at = now() WHERE id = %s", (job_id,))
        yield b"second"

    response = agent(h, host).put(f"/agent/jobs/{orch}/attempts/1/output", content=body())
    assert response.status_code == 409
    folder = h.app.state.blobs.output_path(job_id, 1).parent
    assert not folder.exists() or list(folder.iterdir()) == []


def test_an_unknown_job_is_not_found(harness):
    host = harness.host(harness.user())
    assert agent(harness, host).post("/agent/jobs/nope/attempts/1/seal", json={}).status_code == 404


def test_a_coordinator_outage_asks_the_agent_to_retry(harness):
    h = harness
    _renter, host, _job_id, orch = running_job(h)
    h.coordinator.down = True
    assert agent(h, host).post(f"/agent/jobs/{orch}/attempts/1/seal", json={}).status_code == 503
