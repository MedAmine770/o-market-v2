"""Accounts, job submission, and above all who may see and do what."""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from omarket import auth

PY = {"kind": "python", "script": "print('hi')", "max_runtime_s": 60}


def submit(user, **overrides) -> dict:
    response = user.post("/api/jobs", json={**PY, **overrides})
    assert response.status_code == 201, response.text
    return response.json()


# ---- accounts ----------------------------------------------------------------

def test_signup_logs_you_in_and_grants_credits(harness):
    user = harness.user("a@x.io")
    me = user.get("/api/me").json()
    assert me["email"] == "a@x.io" and me["balance"] == 10_000


def test_duplicate_email_is_refused_case_insensitively(harness):
    harness.user("a@x.io")
    response = harness.client.post("/api/auth/signup", json={"email": "A@X.io", "password": "password1"})
    assert response.status_code == 409
    assert harness.sql("SELECT count(*) AS n FROM accounts WHERE kind = 'user'")[0]["n"] == 1
    assert harness.audit() == []


@pytest.mark.parametrize("body", [
    {"email": "not-an-email", "password": "password1"},
    {"email": "a@x.io", "password": "short"},
])
def test_invalid_signup_is_refused(harness, body):
    assert harness.client.post("/api/auth/signup", json=body).status_code == 422


def test_a_burst_of_logins_hashes_only_a_few_at_a_time(harness, monkeypatch):
    lock, running, most = threading.Lock(), 0, 0

    class SlowHasher:
        def verify(self, stored, password):
            nonlocal running, most
            with lock:
                running += 1
                most = max(most, running)
            time.sleep(0.05)
            with lock:
                running -= 1
            raise auth.VerificationError

    monkeypatch.setattr(auth, "_hasher", SlowHasher())
    body = {"email": "nobody@x.io", "password": "whatever1"}
    with ThreadPoolExecutor(20) as pool:
        codes = list(pool.map(
            lambda _: harness.client.post("/api/auth/login", json=body).status_code, range(20)))
    assert codes == [401] * 20
    assert most == auth.MAX_HASHES_AT_ONCE


def test_login_and_logout(harness):
    harness.user("a@x.io").post("/api/auth/logout")
    c = TestClient(harness.app)
    c.portal = harness.client.portal
    assert c.post("/api/auth/login", json={"email": "a@x.io", "password": "wrong password"}).status_code == 401
    assert c.post("/api/auth/login", json={"email": "nobody@x.io", "password": "whatever1"}).status_code == 401
    assert c.get("/api/me").status_code == 401
    assert c.post("/api/auth/login", json={"email": "a@x.io", "password": "correct horse"}).status_code == 200
    assert c.get("/api/me").status_code == 200
    assert c.post("/api/auth/logout").status_code == 200
    assert c.get("/api/me").status_code == 401


def test_logout_ends_the_session_on_the_server(harness):
    user = harness.user()
    stolen = user.cookies["omarket_session"]
    user.post("/api/auth/logout")
    c = TestClient(harness.app, cookies={"omarket_session": stolen})
    c.portal = harness.client.portal
    assert c.get("/api/me").status_code == 401


def test_the_demo_owner_cannot_log_in(harness):
    harness.sql("INSERT INTO users (email) VALUES ('demo@x.io')")
    response = harness.client.post("/api/auth/login", json={"email": "demo@x.io", "password": "anything1"})
    assert response.status_code == 401


def test_passwords_are_not_stored_in_plain_text(harness):
    harness.user("a@x.io")
    stored = harness.sql("SELECT password_hash FROM users")[0]["password_hash"]
    assert stored.startswith("$argon2id$") and "correct horse" not in stored


# ---- submitting --------------------------------------------------------------

def test_submit_holds_the_maximum_cost(harness):
    user = harness.user()
    job = submit(user, max_runtime_s=120)
    assert job["hold"] == 120 and job["state"] == "pending_submit"
    assert harness.balance(user) == 10_000 - 120
    assert harness.audit() == []


def test_a_job_you_cannot_afford_is_refused_and_leaves_nothing(small_grant):
    h = small_grant
    user = h.user()
    response = user.post("/api/jobs", json={**PY, "max_runtime_s": 101})
    assert response.status_code == 402
    assert h.balance(user) == 100
    assert h.sql("SELECT count(*) AS n FROM jobs")[0]["n"] == 0
    assert h.audit() == []


@pytest.mark.parametrize("body,fragment", [
    ({"kind": "python", "script": "   "}, "script"),
    ({"kind": "image", "image": "evil/miner:latest", "command": ["run"]}, "isn't allowed"),
    ({"kind": "image", "image": "alpine:3.20", "command": []}, "command"),
    ({"kind": "python", "script": "x" * (49 * 1024)}, "too large"),
])
def test_invalid_jobs_are_refused(harness, body, fragment):
    response = harness.user().post("/api/jobs", json=body)
    assert response.status_code == 422 and fragment in response.json()["detail"]


@pytest.mark.parametrize("seconds", [0, -1, 3601])
def test_runtime_must_be_in_range(harness, seconds):
    assert harness.user().post("/api/jobs", json={**PY, "max_runtime_s": seconds}).status_code == 422


def test_a_python_job_runs_the_script_with_unbuffered_output(harness):
    harness.user().post("/api/jobs", json=PY)
    job = harness.sql("SELECT image, command FROM jobs")[0]
    assert job["image"] == harness.settings.python_image
    assert job["command"] == ["python", "-u", "-c", "print('hi')"]


# ---- who may see and do what -------------------------------------------------

JOB_ENDPOINTS = [
    ("GET", "/api/jobs/{id}"),
    ("POST", "/api/jobs/{id}/cancel"),
    ("GET", "/api/jobs/{id}/logs"),
    ("GET", "/api/jobs/{id}/output"),
]


@pytest.mark.parametrize("method,path", JOB_ENDPOINTS)
def test_another_users_job_looks_like_it_does_not_exist(harness, method, path):
    job = submit(harness.user())
    response = harness.user().request(method, path.format(id=job["id"]))
    assert response.status_code == 404
    assert response.json()["detail"] == "Job not found."


def test_cancelling_someone_elses_job_changes_nothing(harness):
    job = submit(harness.user())
    harness.user().post(f"/api/jobs/{job['id']}/cancel")
    assert harness.sql("SELECT cancel_requested FROM jobs")[0]["cancel_requested"] is False


def test_job_lists_only_show_your_own(harness):
    a, b = harness.user(), harness.user()
    job = submit(a)
    assert [j["id"] for j in a.get("/api/jobs").json()["jobs"]] == [job["id"]]
    assert b.get("/api/jobs").json()["jobs"] == []


def test_ledgers_only_show_your_own(harness):
    a, b = harness.user(), harness.user()
    submit(a)
    assert {e["kind"] for e in a.get("/api/ledger").json()["entries"]} == {"signup_grant", "job_hold"}
    assert {e["kind"] for e in b.get("/api/ledger").json()["entries"]} == {"signup_grant"}


def test_host_lists_only_show_your_own(harness):
    a, b = harness.user(), harness.user()
    harness.host(a)
    assert len(a.get("/api/hosts").json()["hosts"]) == 1
    assert b.get("/api/hosts").json()["hosts"] == []


def test_host_job_lists_only_show_your_own(harness):
    renter, owner, other = harness.user(), harness.user(), harness.user()
    host = harness.host(owner)
    job = submit(renter)
    harness.reconcile()
    harness.coordinator.run_on(job["id"], harness.node_id(host))
    harness.reconcile()
    assert [j["id"] for j in owner.get("/api/host-jobs").json()["jobs"]] == [job["id"]]
    assert other.get("/api/host-jobs").json()["jobs"] == []


def test_a_host_never_sees_who_the_renter_is_or_their_code(harness):
    renter, owner = harness.user("renter@x.io"), harness.user()
    host = harness.host(owner)
    job = submit(renter, script="print('secret-script')")
    harness.reconcile()
    harness.coordinator.run_on(job["id"], harness.node_id(host))
    harness.reconcile()
    text = owner.get("/api/host-jobs").text
    assert "renter@x.io" not in text and "secret-script" not in text


def test_an_expired_session_is_refused(harness):
    user = harness.user()
    harness.sql("UPDATE sessions SET expires_at = now() - interval '1 second'")
    assert user.get("/api/me").status_code == 401


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/me"), ("GET", "/api/ledger"), ("GET", "/api/jobs"), ("POST", "/api/jobs"),
    ("GET", "/api/hosts"), ("POST", "/api/hosts"), ("GET", "/api/host-jobs"),
    *[(m, p.format(id="00000000-0000-0000-0000-000000000000")) for m, p in JOB_ENDPOINTS],
])
def test_logged_out_requests_are_refused(harness, method, path):
    assert TestClient(harness.app).request(method, path, json={}).status_code == 401


def test_a_job_response_never_reveals_the_host_token(harness):
    owner = harness.user()
    host = harness.host(owner)
    assert host["token"].startswith("omh_")
    assert host["token"] not in host["install_command"]
    assert host["token"] not in owner.get("/api/hosts").text
    stored = harness.sql("SELECT token_hash FROM hosts")[0]["token_hash"]
    assert host["token"].encode() not in bytes(stored)


def test_cancel_after_the_end_is_refused(harness):
    user = harness.user()
    job = submit(user)
    harness.reconcile()
    harness.coordinator.finish(job["id"], "lost", None)
    harness.reconcile()
    assert user.post(f"/api/jobs/{job['id']}/cancel").status_code == 409


def test_a_script_postgres_cannot_store_is_refused(harness):
    user = harness.user()
    for script in ("print('\x00')", "print('\ud800')"):
        body = json.dumps({"kind": "python", "script": script, "max_runtime_s": 5})
        response = user.post("/api/jobs", content=body, headers={"Content-Type": "application/json"})
        assert response.status_code == 422, response.text
    assert harness.balance(user) == 10_000
