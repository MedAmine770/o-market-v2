"""Keeps our jobs in step with the coordinator, and settles them (docs/DESIGN.md §5).

Each pass asks for the current state of every unsettled job, so a crash or a
missed change can't cause lasting damage: the next pass sees the same truth.
Only one reconciler runs, because there is only one backend process.
"""

from __future__ import annotations

import asyncio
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
WAITING = {"pending_submit", "queued", "unschedulable"}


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
    if state in ("succeeded", "failed") and started:
        if sealed:
            return Decision(state, reason, metered)
        return Decision("failed", "The host delivered no results, so nothing was charged.", 0)
    return Decision(state if state != "succeeded" else "failed", reason, 0)


async def reconcile_once(pool: AsyncConnectionPool, coordinator: CoordinatorClient,
                         settings: Settings) -> None:
    async with pool.connection() as conn:
        jobs = await (await conn.execute(
            "SELECT * FROM jobs WHERE settled_at IS NULL ORDER BY created_at")).fetchall()
    for job in jobs:
        try:
            await _reconcile_job(pool, coordinator, settings, job)
        except httpx.HTTPError as e:  # the coordinator is down: try again next pass
            log.warning("job %s: coordinator unavailable: %s", job["id"], e)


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
