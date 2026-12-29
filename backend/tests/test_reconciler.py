"""Job lifecycle across both systems, and who pays, including after crashes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from omarket.reconciler import decide

PY = {"kind": "python", "script": "print('hi')", "max_runtime_s": 60}


def seal(h, job_id, attempt):
    h.sql("INSERT INTO job_attempts (job_id, attempt) VALUES (%s, %s)", (job_id, attempt))


def setup(h):
    """A renter with a submitted job, and a host belonging to someone else."""
    renter, owner = h.user(), h.user()
    host = h.host(owner)
    job = renter.post("/api/jobs", json=PY).json()
    h.reconcile()
    return renter, owner, host, job["id"]


def ran_for(h, job_id, seconds: float) -> None:
    h.sql("UPDATE jobs SET started_at = %s WHERE id = %s",
          (datetime.now(UTC) - timedelta(seconds=seconds), job_id))


def job_row(h, job_id) -> dict:
    return h.sql("SELECT * FROM jobs WHERE id = %s", (job_id,))[0]


GRANT = 10_000


# ---- the decision table ------------------------------------------------------

@pytest.mark.parametrize("state,started,sealed,elapsed,expect_state,expect_cost", [
    ("succeeded", True, True, 10.2, "succeeded", 11),     # rounds up
    ("succeeded", True, True, 0, "succeeded", 1),         # the minimum
    ("succeeded", True, True, 9999, "succeeded", 60),     # never above the hold
    ("succeeded", True, False, 10, "failed", 0),          # no results, no payment
    ("failed", True, True, 10, "failed", 10),             # the compute was used
    ("failed", True, False, 10, "failed", 0),
    ("failed", False, False, 0, "failed", 0),             # e.g. image not found
    ("cancelled", False, False, 0, "cancelled", 0),       # before it started
    ("cancelled", True, False, 7.5, "cancelled", 8),      # stopped without uploading
    ("lost", True, False, 30, "lost", 0),
    ("lost", False, False, 0, "lost", 0),
    ("succeeded", False, False, 0, "failed", 0),          # can't happen honestly
])
def test_decide(state, started, sealed, elapsed, expect_state, expect_cost):
    decision = decide(state, "", started, sealed, elapsed, hold=60, credits_per_second=1)
    assert (decision.state, decision.cost) == (expect_state, expect_cost)


def test_rate_multiplies_seconds():
    assert decide("succeeded", "", True, True, 3, 100, 5).cost == 15


# ---- settlement through the whole path ---------------------------------------

def test_success_pays_the_host_and_refunds_the_rest(harness):
    h = harness
    renter, owner, host, job_id = setup(h)
    assert h.balance(renter) == GRANT - 60

    h.coordinator.run_on(job_id, h.node_id(host))
    h.reconcile()
    assert job_row(h, job_id)["state"] == "running"
    ran_for(h, job_id, 10)
    seal(h, job_id, 1)
    h.coordinator.finish(job_id, "succeeded")
    h.reconcile()

    row = job_row(h, job_id)
    assert row["state"] == "succeeded" and row["settled_at"] is not None
    assert 10 <= row["cost"] <= 12  # 10 s plus the time this test took
    assert h.balance(renter) == GRANT - row["cost"]
    assert h.balance(owner) == GRANT + row["cost"]
    assert h.audit() == []


def test_a_nonzero_exit_is_charged_and_reports_the_code(harness):
    h = harness
    _renter, owner, host, job_id = setup(h)
    h.coordinator.run_on(job_id, h.node_id(host))
    h.reconcile()
    seal(h, job_id, 1)
    h.coordinator.finish(job_id, "failed", 3, "exit code 3")
    h.reconcile()
    row = job_row(h, job_id)
    assert (row["state"], row["exit_code"], row["reason"]) == ("failed", 3, "exit code 3")
    assert row["cost"] >= 1 and h.balance(owner) == GRANT + row["cost"]
    assert h.audit() == []


def test_success_with_no_results_pays_nothing(harness):
    h = harness
    renter, owner, host, job_id = setup(h)
    h.coordinator.run_on(job_id, h.node_id(host))
    h.reconcile()
    h.coordinator.finish(job_id, "succeeded")
    h.reconcile()
    row = job_row(h, job_id)
    assert (row["state"], row["cost"]) == ("failed", 0)
    assert h.balance(renter) == GRANT and h.balance(owner) == GRANT
    assert h.audit() == []


def test_failing_before_starting_refunds_everything(harness):
    h = harness
    renter, _owner, host, job_id = setup(h)
    h.coordinator.assign_without_start(job_id, h.node_id(host))
    h.coordinator.finish(job_id, "failed", None, "image not found")
    h.reconcile()
    row = job_row(h, job_id)
    assert (row["cost"], row["reason"]) == (0, "image not found")
    assert h.balance(renter) == GRANT and h.audit() == []


def test_lost_refunds_everything(harness):
    h = harness
    renter, owner, host, job_id = setup(h)
    h.coordinator.run_on(job_id, h.node_id(host))
    h.reconcile()
    h.coordinator.finish(job_id, "lost", None, "retries exhausted")
    h.reconcile()
    assert h.balance(renter) == GRANT and h.balance(owner) == GRANT
    assert h.audit() == []


def test_cancel_while_waiting_refunds_everything(harness):
    h = harness
    renter, _owner, _host, job_id = setup(h)
    assert renter.post(f"/api/jobs/{job_id}/cancel").status_code == 200
    h.reconcile()
    assert job_row(h, job_id)["state"] == "cancelled"
    assert h.balance(renter) == GRANT and h.audit() == []


def test_cancel_while_running_pays_for_the_time_used(harness):
    h = harness
    renter, owner, host, job_id = setup(h)
    h.coordinator.run_on(job_id, h.node_id(host))
    h.reconcile()
    ran_for(h, job_id, 5)
    renter.post(f"/api/jobs/{job_id}/cancel")
    h.reconcile()
    row = job_row(h, job_id)
    assert row["state"] == "cancelled" and 5 <= row["cost"] <= 7
    assert h.balance(owner) == GRANT + row["cost"]
    assert h.balance(renter) == GRANT - row["cost"]
    assert h.audit() == []


def test_a_retry_pays_only_the_host_of_the_accepted_attempt(harness):
    h = harness
    _renter, owner, host, job_id = setup(h)
    other_owner = h.user()
    other = h.host(other_owner, "second")

    h.coordinator.run_on(job_id, h.node_id(host))
    h.reconcile()
    ran_for(h, job_id, 40)  # a long first attempt must not be billed
    seal(h, job_id, 1)      # even if that host sealed it
    h.coordinator.run_on(job_id, h.node_id(other))
    h.reconcile()
    row = job_row(h, job_id)
    assert row["attempt"] == 2 and (row["started_at"] > datetime.now(UTC) - timedelta(seconds=5))

    seal(h, job_id, 2)
    h.coordinator.finish(job_id, "succeeded")
    h.reconcile()
    row = job_row(h, job_id)
    assert row["cost"] <= 3
    assert h.balance(owner) == GRANT
    assert h.balance(other_owner) == GRANT + row["cost"]
    assert h.audit() == []


def test_only_the_accepted_attempts_seal_counts(harness):
    h = harness
    renter, _owner, host, job_id = setup(h)
    h.coordinator.run_on(job_id, h.node_id(host))
    h.reconcile()
    seal(h, job_id, 1)
    h.coordinator.run_on(job_id, h.node_id(host))
    h.reconcile()
    h.coordinator.finish(job_id, "succeeded")  # attempt 2 delivered nothing
    h.reconcile()
    assert job_row(h, job_id)["cost"] == 0
    assert h.balance(renter) == GRANT and h.audit() == []


def test_renting_your_own_machine_nets_to_zero(harness):
    h = harness
    user = h.user()
    host = h.host(user)
    job_id = user.post("/api/jobs", json=PY).json()["id"]
    h.reconcile()
    h.coordinator.run_on(job_id, h.node_id(host))
    h.reconcile()
    ran_for(h, job_id, 5)
    seal(h, job_id, 1)
    h.coordinator.finish(job_id, "succeeded")
    h.reconcile()
    assert job_row(h, job_id)["cost"] >= 5
    assert h.balance(user) == GRANT
    assert h.audit() == []


def test_a_node_we_do_not_know_is_not_paid(harness):
    h = harness
    renter, _owner, _host, job_id = setup(h)
    h.coordinator.run_on(job_id, "stranger")
    h.reconcile()
    seal(h, job_id, 1)
    h.coordinator.finish(job_id, "succeeded")
    h.reconcile()
    assert job_row(h, job_id)["cost"] == 0
    assert h.balance(renter) == GRANT and h.audit() == []


def test_jobs_that_wait_too_long_are_cancelled_and_refunded(harness):
    h = harness
    renter, _owner, _host, job_id = setup(h)
    h.reconcile()
    h.sql("UPDATE jobs SET created_at = now() - interval '1 hour' WHERE id = %s", (job_id,))
    h.reconcile()
    h.reconcile()
    row = job_row(h, job_id)
    assert row["state"] == "cancelled"
    assert h.balance(renter) == GRANT and h.audit() == []


# ---- crashes and repeats -----------------------------------------------------

def test_a_crash_after_submitting_does_not_create_a_second_job(harness):
    h = harness
    renter = h.user()
    job_id = renter.post("/api/jobs", json=PY).json()["id"]
    h.reconcile()
    # As if we crashed after the coordinator took it, before we recorded its id.
    h.sql("UPDATE jobs SET orch_job_id = NULL WHERE id = %s", (job_id,))
    h.reconcile()
    assert len(h.coordinator.jobs) == 1


def test_settling_twice_moves_credits_once(harness):
    h = harness
    renter, owner, host, job_id = setup(h)
    h.coordinator.run_on(job_id, h.node_id(host))
    h.reconcile()
    seal(h, job_id, 1)
    h.coordinator.finish(job_id, "succeeded")
    h.reconcile()
    before = (h.balance(renter), h.balance(owner))
    # As if a crash had left the job looking unsettled.
    h.sql("UPDATE jobs SET settled_at = NULL WHERE id = %s", (job_id,))
    h.reconcile()
    assert (h.balance(renter), h.balance(owner)) == before
    assert h.sql("SELECT count(*) AS n FROM ledger_txns WHERE job_id = %s AND kind = 'job_settle'",
                 (job_id,))[0]["n"] == 1


def test_a_coordinator_outage_changes_nothing_and_recovers(harness):
    h = harness
    _renter, _owner, host, job_id = setup(h)
    h.coordinator.run_on(job_id, h.node_id(host))
    h.reconcile()
    h.coordinator.down = True
    h.reconcile()  # must not raise
    assert job_row(h, job_id)["settled_at"] is None
    h.coordinator.down = False
    seal(h, job_id, 1)
    h.coordinator.finish(job_id, "succeeded")
    h.reconcile()
    assert job_row(h, job_id)["state"] == "succeeded"
    assert h.audit() == []


def test_a_job_submitted_while_the_coordinator_is_down_is_submitted_later(harness):
    h = harness
    h.coordinator.down = True
    job_id = h.user().post("/api/jobs", json=PY).json()["id"]
    h.reconcile()
    assert job_row(h, job_id)["orch_job_id"] is None
    h.coordinator.down = False
    h.reconcile()
    assert job_row(h, job_id)["orch_job_id"] is not None


def test_a_job_the_coordinator_lost_is_refunded(harness):
    h = harness
    renter, _owner, _host, job_id = setup(h)
    h.coordinator.jobs.clear()
    h.reconcile()
    row = job_row(h, job_id)
    assert (row["state"], row["cost"]) == ("lost", 0)
    assert h.balance(renter) == GRANT and h.audit() == []


def test_a_settled_job_is_left_alone(harness):
    h = harness
    _renter, _owner, _host, job_id = setup(h)
    h.coordinator.finish(job_id, "lost", None)
    h.reconcile()
    h.coordinator.cancels.clear()
    h.reconcile()
    assert h.coordinator.cancels == []
