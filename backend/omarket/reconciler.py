"""Keeps our jobs in step with the coordinator, and settles them (docs/DESIGN.md §5).

Each pass asks for the current state of every unsettled job, so a crash or a
missed change can't cause lasting damage: the next pass sees the same truth.
Only one reconciler runs, because there is only one backend process.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

import httpx
from psycopg_pool import AsyncConnectionPool

from . import ledger
from .auth import account_id
from .config import Settings
from .coordinator import CoordinatorClient

log = logging.getLogger("omarket.reconciler")

TERMINAL = {"succeeded", "failed", "lost", "cancelled"}
# The engine's reason when a host never reported a result in time (its DESIGN.md §5.3).
RUN_DEADLINE = "run deadline exceeded"
WAITING = {"pending_submit", "queued", "unschedulable"}
MAX_REASON_CHARS = 500
MAX_RETRY_DELAY_S = 300
FAILURES_BEFORE_ERROR = 5


@dataclass(frozen=True)
class Decision:
    state: str
    reason: str
    cost: int


def decide(state: str, reason: str, started: bool, sealed: bool, elapsed_s: float, hold: int,
           credits_per_second: int) -> Decision:
    """Who pays. Pure logic: the table in docs/DESIGN.md §5.3.

    A cancelled job's agent stops without uploading, so a cancel is billed for the
    time it ran with or without a seal. Otherwise no sealed results, no payment.
    """
    metered = min(hold, max(1, math.ceil(elapsed_s)) * credits_per_second)
    if state == "cancelled":
        return Decision(state, reason, metered if started else 0)
    if state == "failed" and reason == RUN_DEADLINE:
        # The renter never got an outcome, whatever the host delivered before it.
        return Decision(state, "The host didn't finish in time, so nothing was charged.", 0)
    if state in ("succeeded", "failed") and started:
        if sealed:
            return Decision(state, reason, metered)
        return Decision("failed", "The host delivered no results, so nothing was charged.", 0)
    return Decision(state if state != "succeeded" else "failed", reason, 0)


def clean_text(text: str) -> str:
    """Text that came from a host, as one short line that Postgres can store."""
    return "".join(c if c.isprintable() else " " for c in text[:MAX_REASON_CHARS])


async def reconcile_once(pool: AsyncConnectionPool, coordinator: CoordinatorClient,
                         settings: Settings) -> None:
    """One pass. A job that fails is retried later on its own, never in the way of others."""
    async with pool.connection() as conn:
        jobs = await (await conn.execute(
            "SELECT * FROM jobs WHERE settled_at IS NULL "
            "AND (retry_after IS NULL OR retry_after <= now()) ORDER BY created_at")).fetchall()
    for job in jobs:
        try:
            if _overdue(job, settings):
                await _give_up(pool, coordinator, job)
            else:
                await _reconcile_job(pool, coordinator, settings, job)
                if job["settle_failures"]:
                    await _clear_failures(pool, job["id"])
        except Exception as e:  # noqa: BLE001 - whatever it is, the other jobs go on
            if _is_outage(e):  # not this job's fault: try again next pass
                log.warning("job %s: coordinator unavailable: %s", job["id"], e)
            else:
                # Raises if the database is down, which ends the pass.
                await _record_failure(pool, job, e)


def _is_outage(error: Exception) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code >= 500
    return isinstance(error, httpx.TransportError)


def _overdue(job: dict, settings: Settings) -> bool:
    now = datetime.now(UTC)
    if (now - job["created_at"]).total_seconds() > settings.escrow_limit_s:
        return True
    failing_since = job["failing_since"]
    return (failing_since is not None
            and (now - failing_since).total_seconds() > settings.settle_failing_limit_s)


async def _record_failure(pool: AsyncConnectionPool, job: dict, error: Exception) -> None:
    failures = job["settle_failures"] + 1
    delay = min(MAX_RETRY_DELAY_S, 2 ** min(failures - 1, 10))
    level = logging.ERROR if failures >= FAILURES_BEFORE_ERROR else logging.WARNING
    log.log(level, "job %s: failed %d time(s) in a row, next try in %d s",
            job["id"], failures, delay, exc_info=error)
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE jobs SET settle_failures = %s, failing_since = coalesce(failing_since, now()), "
            "retry_after = now() + make_interval(secs => %s) WHERE id = %s AND settled_at IS NULL",
            (failures, delay, job["id"]))


async def _clear_failures(pool: AsyncConnectionPool, job_id: UUID) -> None:
    async with pool.connection() as conn:
        await conn.execute("UPDATE jobs SET settle_failures = 0, failing_since = NULL, "
                           "retry_after = NULL WHERE id = %s", (job_id,))


async def _give_up(pool: AsyncConnectionPool, coordinator: CoordinatorClient, job: dict) -> None:
    """Returns a job's credits when it can't be settled normally. Uses nothing but our own
    job row, so whatever is wrong with the coordinator's record can't get in the way.
    The key is the one every settlement uses, so credits still move only once."""
    if job["orch_job_id"] is not None:
        with contextlib.suppress(httpx.HTTPError):  # so a host doesn't work for nothing
            await coordinator.cancel(job["orch_job_id"])
    async with pool.connection() as conn, conn.transaction():
        row = await (await conn.execute(
            "SELECT user_id, hold FROM jobs WHERE id = %s AND settled_at IS NULL FOR UPDATE",
            (job["id"],))).fetchone()
        if row is None:
            return
        renter = await account_id(conn, row["user_id"])
        moved = await ledger.post(
            conn, "job_settle", f"job:{job['id']}:settle",
            [(ledger.ESCROW, -row["hold"]), (renter, row["hold"])], job_id=job["id"])
        if not moved:  # settled before, and only the mark was lost: its outcome stands
            await conn.execute("UPDATE jobs SET settled_at = now() WHERE id = %s", (job["id"],))
            return
        await conn.execute(
            "UPDATE jobs SET state = 'lost', cost = 0, ended_at = now(), settled_at = now(), "
            "reason = 'We could not finish this job, so your credits were returned.' "
            "WHERE id = %s", (job["id"],))
    log.error("job %s: gave up and refunded %d credits", job["id"], row["hold"])


async def _reconcile_job(pool: AsyncConnectionPool, coordinator: CoordinatorClient,
                         settings: Settings, job: dict) -> None:
    orch_job_id = job["orch_job_id"]
    if orch_job_id is None:
        # A crash here is safe: submitting again returns the same job.
        remote = await coordinator.submit({
            "image": job["image"], "command": job["command"],
            "max_runtime_s": job["max_runtime_s"], "idempotency_key": str(job["id"]),
        })
        orch_job_id = remote["job_id"]
        async with pool.connection() as conn:
            await conn.execute("UPDATE jobs SET orch_job_id = %s WHERE id = %s",
                               (orch_job_id, job["id"]))

    waited = (datetime.now(UTC) - job["created_at"]).total_seconds()
    timed_out = job["state"] in WAITING and waited > settings.job_wait_timeout_s
    if timed_out and not job["cancel_requested"]:
        async with pool.connection() as conn:
            await conn.execute(
                "UPDATE jobs SET cancel_requested = true, reason = 'No host was available.' "
                "WHERE id = %s", (job["id"],))
    if job["cancel_requested"] or timed_out:
        await coordinator.cancel(orch_job_id)

    remote = await coordinator.get(orch_job_id)
    if remote is not None:
        remote = {**remote, "reason": clean_text(remote["reason"])}
    if remote is None:
        # It committed this job before answering us, so its database was lost.
        await _settle(pool, settings, job["id"], "lost", "The job's record was lost.", None)
    elif remote["state"] in TERMINAL:
        await _settle(pool, settings, job["id"], remote["state"], remote["reason"], remote)
    else:
        await _mirror(pool, job, remote)


async def _mirror(pool: AsyncConnectionPool, job: dict, remote: dict) -> None:
    started_at = None
    if remote["state"] == "running":
        same_attempt = job["attempt"] == remote["attempt"] and job["started_at"] is not None
        started_at = job["started_at"] if same_attempt else datetime.now(UTC)
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE jobs SET state = %s, reason = %s, attempt = %s, started_at = %s, "
            "host_id = (SELECT id FROM hosts WHERE node_id = %s) "
            "WHERE id = %s AND settled_at IS NULL",
            (remote["state"], remote["reason"], remote["attempt"], started_at, remote["node"],
             job["id"]))


async def _settle(pool: AsyncConnectionPool, settings: Settings, job_id: UUID, state: str,
                  reason: str, remote: dict | None) -> None:
    """Records the end of a job and moves its credits, in one transaction."""
    attempts = remote["attempts"] if remote else []
    last = attempts[-1] if attempts else None
    attempt = remote["attempt"] if remote else 0
    # `started` set this; it stays None for an attempt that never got that far.
    started = last is not None and last["image_pulled"] is not None
    ended_at = datetime.now(UTC)

    async with pool.connection() as conn, conn.transaction():
        job = await (await conn.execute("SELECT * FROM jobs WHERE id = %s FOR UPDATE",
                                        (job_id,))).fetchone()
        if job["settled_at"] is not None:
            return
        sealed = await (await conn.execute(
            "SELECT 1 FROM job_attempts WHERE job_id = %s AND attempt = %s",
            (job_id, attempt))).fetchone() is not None
        host = None
        if last is not None:
            host = await (await conn.execute("SELECT id, user_id FROM hosts WHERE node_id = %s",
                                             (last["node"],))).fetchone()
        # The start is only meaningful for this attempt. A job too quick for us to
        # see running has no start time, and costs the minimum.
        started_at = job["started_at"] if job["attempt"] == attempt else None
        elapsed = (ended_at - started_at).total_seconds() if started_at else 0
        decision = decide(state, reason, started, sealed, elapsed, job["hold"],
                          settings.credits_per_second)
        cost = decision.cost if host is not None else 0

        renter = await account_id(conn, job["user_id"])
        entries = [(ledger.ESCROW, -job["hold"]), (renter, job["hold"] - cost)]
        if cost:
            entries.append((await account_id(conn, host["user_id"]), cost))
        await ledger.post(conn, "job_settle", f"job:{job_id}:settle", entries, job_id=job_id)
        await conn.execute(
            "UPDATE jobs SET state = %s, reason = %s, attempt = %s, exit_code = %s, cost = %s, "
            "host_id = %s, started_at = %s, ended_at = %s, settled_at = %s WHERE id = %s",
            (decision.state, decision.reason, attempt, remote["exit_code"] if remote else None,
             cost, host["id"] if host else None, started_at, ended_at, ended_at, job_id))


async def run_forever(pool: AsyncConnectionPool, coordinator: CoordinatorClient,
                      settings: Settings) -> None:
    while True:
        try:
            await reconcile_once(pool, coordinator, settings)
        except Exception:  # never let one bad pass end the loop; the next one retries
            log.exception("reconcile pass failed")
        await asyncio.sleep(settings.reconcile_interval_s)
