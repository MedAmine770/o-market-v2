"""Job lifecycle across both systems, and who pays, including after crashes."""

from __future__ import annotations

import asyncio
import random
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from omarket import ledger, reconciler
from omarket.reconciler import clean_text, decide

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


@pytest.mark.parametrize("sealed", [True, False])
def test_a_job_ended_by_the_run_deadline_costs_nothing(harness, sealed):
    h = harness
    renter, owner, host, job_id = setup(h)
    h.coordinator.run_on(job_id, h.node_id(host))
    h.reconcile()
    ran_for(h, job_id, 50)
    if sealed:
        seal(h, job_id, 1)
    h.coordinator.finish(job_id, "failed", None, "run deadline exceeded")
    h.reconcile()
    h.reconcile()
    row = job_row(h, job_id)
    assert (row["state"], row["cost"]) == ("failed", 0)
    assert "didn't finish in time" in row["reason"]
    assert h.balance(renter) == h.balance(owner) == GRANT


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


@pytest.mark.parametrize("path", ["settle", "refund"])
def test_settling_again_cannot_take_other_jobs_credits(harness, path):
    """Escrow is shared, so a repeat would be paid from what it holds for other jobs."""
    h = harness
    renter, owner, job_id = finished_job(h)
    h.reconcile()
    other = renter.post("/api/jobs", json=PY).json()["id"]
    h.reconcile()
    before = (h.balance(renter), h.balance(owner), job_row(h, job_id)["cost"])
    h.sql("UPDATE jobs SET settled_at = NULL WHERE id = %s", (job_id,))
    if path == "refund":
        h.sql("UPDATE jobs SET created_at = now() - interval '25 hours' WHERE id = %s", (job_id,))
    h.reconcile()
    row = job_row(h, job_id)
    assert (h.balance(renter), h.balance(owner), row["cost"]) == before
    assert (row["state"], row["settle_failures"]) == ("succeeded", 0)
    assert row["settled_at"] is not None and job_row(h, other)["settled_at"] is None
    assert h.audit() == []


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


# ---- one failing job must not affect the others ------------------------------

def delivered_job(h):
    """A running job whose host has delivered its results."""
    renter, owner, host, job_id = setup(h)
    h.coordinator.run_on(job_id, h.node_id(host))
    h.reconcile()
    seal(h, job_id, 1)
    return renter, owner, job_id


def finished_job(h, state="succeeded", exit_code=0, reason=""):
    """The same, after it ended and before it is settled."""
    job = delivered_job(h)
    h.coordinator.finish(job[2], state, exit_code, reason)
    return job


def break_record(h, job_id) -> dict:
    """Makes the coordinator's record of a job one that can't be settled."""
    record = h.coordinator.for_job(job_id)
    good = dict(record)
    record["attempts"] = [{"nonsense": True}]
    return good


def retry_now(h, job_id) -> None:
    h.sql("UPDATE jobs SET retry_after = NULL WHERE id = %s", (job_id,))


def test_failing_jobs_do_not_hold_up_later_ones(harness):
    h = harness
    broken = [delivered_job(h)[2] for _ in range(3)]
    renter, owner, good = delivered_job(h)
    for job_id in broken:
        h.coordinator.finish(job_id, "succeeded")
        break_record(h, job_id)
    h.coordinator.finish(good, "succeeded")
    h.reconcile()
    row = job_row(h, good)
    assert row["state"] == "succeeded" and row["settled_at"] is not None
    assert h.balance(renter) == GRANT - row["cost"] and h.balance(owner) == GRANT + row["cost"]
    for job_id in broken:
        row = job_row(h, job_id)
        assert row["settled_at"] is None and row["settle_failures"] == 1
    assert h.audit() == []  # the broken jobs' credits are still held, and accounted for


def test_a_failing_job_settles_once_when_the_cause_is_gone(harness):
    h = harness
    renter, owner, job_id = finished_job(h)
    good = break_record(h, job_id)
    for _ in range(3):
        h.reconcile()
        retry_now(h, job_id)
    assert job_row(h, job_id)["settle_failures"] == 3
    assert h.balance(renter) == GRANT - 60 and h.audit() == []

    h.coordinator.for_job(job_id).update(good)
    h.reconcile()
    h.reconcile()
    row = job_row(h, job_id)
    assert row["state"] == "succeeded" and row["cost"] >= 1
    assert h.balance(renter) + h.balance(owner) == 2 * GRANT and h.audit() == []


def test_retries_back_off(harness):
    h = harness
    _renter, _owner, job_id = finished_job(h)
    break_record(h, job_id)
    delays = []
    for _ in range(12):
        h.reconcile()
        h.reconcile()  # too early: not tried again
        row = h.sql("SELECT settle_failures, extract(epoch FROM retry_after - now())::float AS s "
                    "FROM jobs WHERE id = %s", (job_id,))[0]
        delays.append(row["s"])
        retry_now(h, job_id)
    assert row["settle_failures"] == 12
    assert 0 < delays[0] <= 1 and 3 <= delays[2] <= 4 and 295 <= delays[-1] <= 300


def test_a_success_clears_earlier_failures(harness):
    h = harness
    _renter, _owner, host, job_id = setup(h)
    h.coordinator.run_on(job_id, h.node_id(host))
    good = dict(h.coordinator.for_job(job_id))
    h.coordinator.for_job(job_id)["attempt"] = "nonsense"
    h.reconcile()
    assert job_row(h, job_id)["settle_failures"] == 1
    h.coordinator.for_job(job_id).update(good)
    retry_now(h, job_id)
    h.reconcile()
    row = job_row(h, job_id)
    assert (row["settle_failures"], row["failing_since"], row["retry_after"]) == (0, None, None)
    assert row["state"] == "running"


def test_an_outage_is_not_the_jobs_fault(harness):
    h = harness
    _renter, _owner, job_id = finished_job(h)
    h.coordinator.down = True
    for _ in range(3):
        h.reconcile()
    assert job_row(h, job_id)["settle_failures"] == 0


def test_a_job_the_coordinator_keeps_refusing_counts_as_failing(harness, monkeypatch):
    h = harness

    async def refuse(spec):
        request = httpx.Request("POST", "http://coordinator/v1/jobs")
        raise httpx.HTTPStatusError("no", request=request, response=httpx.Response(400, request=request))

    monkeypatch.setattr(h.coordinator, "submit", refuse)
    job_id = h.user().post("/api/jobs", json=PY).json()["id"]
    h.reconcile()
    assert job_row(h, job_id)["settle_failures"] == 1


# ---- credits never stay in escrow for good -----------------------------------

def test_a_job_that_keeps_failing_is_refunded_once(harness):
    h = harness
    renter, owner, job_id = finished_job(h)
    break_record(h, job_id)
    h.reconcile()
    h.sql("UPDATE jobs SET failing_since = now() - interval '59 minutes', retry_after = NULL")
    h.reconcile()
    assert job_row(h, job_id)["settled_at"] is None  # not before the hour is up
    h.sql("UPDATE jobs SET failing_since = now() - interval '61 minutes', retry_after = NULL")
    h.reconcile()
    h.reconcile()
    row = job_row(h, job_id)
    assert (row["state"], row["cost"]) == ("lost", 0) and "returned" in row["reason"]
    assert h.balance(renter) == GRANT and h.balance(owner) == GRANT
    assert h.sql("SELECT count(*) AS n FROM ledger_txns WHERE kind = 'job_settle'")[0]["n"] == 1
    assert h.audit() == []


@pytest.mark.parametrize("submitted", [True, False])
def test_an_endless_outage_ends_in_a_refund(harness, submitted):
    h = harness
    h.coordinator.down = not submitted
    renter = h.user()
    job_id = renter.post("/api/jobs", json=PY).json()["id"]
    h.reconcile()
    h.coordinator.down = True
    h.sql("UPDATE jobs SET created_at = now() - interval '23 hours'")
    h.reconcile()
    assert job_row(h, job_id)["settled_at"] is None
    h.sql("UPDATE jobs SET created_at = now() - interval '25 hours'")
    h.reconcile()
    assert job_row(h, job_id)["state"] == "lost"
    assert h.balance(renter) == GRANT and h.audit() == []


def test_giving_up_also_stops_the_job(harness):
    h = harness
    _renter, _owner, host, job_id = setup(h)
    h.coordinator.run_on(job_id, h.node_id(host))
    h.sql("UPDATE jobs SET created_at = now() - interval '25 hours'")
    h.reconcile()
    assert h.coordinator.cancels == [h.coordinator.by_key[job_id]]


@pytest.mark.parametrize("path", ["settle", "refund"])
@pytest.mark.parametrize("crash", ["before", "after"])
def test_a_crash_while_moving_credits_changes_nothing(harness, monkeypatch, path, crash):
    h = harness
    renter, owner, job_id = finished_job(h)
    if path == "refund":
        h.sql("UPDATE jobs SET created_at = now() - interval '25 hours'")
    post = ledger.post

    async def crashing(*args, **kwargs):
        if crash == "after":
            await post(*args, **kwargs)
        raise RuntimeError("crash")

    monkeypatch.setattr(reconciler.ledger, "post", crashing)
    h.reconcile()
    assert job_row(h, job_id)["settled_at"] is None
    assert h.balance(renter) == GRANT - 60 and h.balance(owner) == GRANT and h.audit() == []

    monkeypatch.undo()
    retry_now(h, job_id)
    h.reconcile()
    assert job_row(h, job_id)["settled_at"] is not None
    assert h.balance(renter) + h.balance(owner) == 2 * GRANT and h.audit() == []


def test_settling_and_refunding_at_once_moves_credits_once(harness):
    h = harness
    jobs = [delivered_job(h) for _ in range(8)]
    for _renter, _owner, job_id in jobs:
        h.coordinator.finish(job_id, "succeeded")
    pool = h.app.state.pool

    async def race():
        calls = []
        for _renter, _owner, job_id in jobs:
            remote = h.coordinator.for_job(job_id)
            row = {"id": job_id, "orch_job_id": None}
            calls += [reconciler._settle(pool, h.settings, job_id, "succeeded", "", remote),
                      reconciler._give_up(pool, h.coordinator, row)]
        random.Random(7).shuffle(calls)
        await asyncio.gather(*calls)

    h.run(race)
    assert {job_row(h, j[2])["state"] for j in jobs} == {"succeeded", "lost"}  # both won some
    assert h.sql("SELECT count(*) AS n FROM ledger_txns WHERE kind = 'job_settle'")[0]["n"] == 8
    for renter, owner, job_id in jobs:
        row = job_row(h, job_id)
        expected = {"succeeded": row["cost"], "lost": 0}[row["state"]]
        assert (h.balance(renter), h.balance(owner)) == (GRANT - expected, GRANT + expected)
    assert h.audit() == []


def test_giving_up_on_a_settled_job_touches_nothing(harness):
    """Its row was read before another path settled it."""
    h = harness
    _renter, _owner, job_id = finished_job(h)
    h.reconcile()
    before = job_row(h, job_id)
    h.run(reconciler._give_up, h.app.state.pool, h.coordinator, {"id": job_id, "orch_job_id": None})
    assert job_row(h, job_id) == before and h.audit() == []


def test_the_limits_are_far_beyond_an_honest_job(harness):
    """Waiting, then the longest job with every retry, each starting as slowly as allowed."""
    s = harness.settings
    attempts = 3  # the coordinator's default: 2 retries
    longest = s.job_wait_timeout_s + attempts * (3600 + 2 * 120)
    assert longest < s.escrow_limit_s / 2


# ---- text from hosts ---------------------------------------------------------

def test_any_text_from_a_host_settles(harness):
    h = harness
    rng = random.Random(1)
    alphabet = ["\x00", "\n", "\x1b", "\x7f", "\ud800", "\u202e", "\U0001f600", "é", "a", " "]
    reasons = ["".join(rng.choices(alphabet, k=rng.choice([1, 20, 600, 5000]))) for _ in range(12)]
    jobs = [finished_job(h, "failed", None, reason)[2] for reason in reasons]
    h.reconcile()
    for job_id in jobs:
        row = job_row(h, job_id)
        assert row["settled_at"] is not None, row
        assert len(row["reason"]) <= 500 and (row["reason"].isprintable())
    assert h.audit() == []


def test_ordinary_text_is_kept():
    assert clean_text("could not start the job: no such file “x” é") == (
        "could not start the job: no such file “x” é")


def test_settings_decide_the_limits(harness):
    h = harness
    _renter, _owner, _host, job_id = setup(h)
    h.settings = replace(h.settings, escrow_limit_s=0)
    h.reconcile()
    assert job_row(h, job_id)["state"] == "lost"
