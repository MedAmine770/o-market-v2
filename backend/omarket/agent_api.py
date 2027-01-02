"""What host agents call: logs and output go here rather than through the
coordinator (docs/DESIGN.md §3). A host may only write to an attempt the
coordinator says is currently on its node."""

from __future__ import annotations

import os
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from psycopg import AsyncConnection
from pydantic import BaseModel

from .auth import token_hash
from .blobs import MAX_LOG_BYTES, MAX_OUTPUT_BYTES, LogGap, TooLarge

router = APIRouter(prefix="/agent")


class SealIn(BaseModel):
    logs_truncated: bool = False


async def require_host(request: Request) -> dict:
    header = request.headers.get("authorization", "")
    if header.startswith("Bearer "):
        async with request.app.state.pool.connection() as conn:
            row = await (await conn.execute(
                "SELECT id, node_id FROM hosts WHERE token_hash = %s",
                (token_hash(header[len("Bearer "):]),))).fetchone()
        if row:
            return row
    raise HTTPException(401, "Invalid host token.")


async def _authorize_attempt(request: Request, host: dict, orch_job_id: str, attempt: int) -> UUID:
    """Asks the coordinator, the owner of who runs what. Returns our job id, which
    the coordinator holds as the idempotency key."""
    try:
        remote = await request.app.state.coordinator.get(orch_job_id)
    except httpx.HTTPError:
        raise HTTPException(503, "Try again shortly.") from None
    if remote is None or not remote.get("idempotency_key"):
        raise HTTPException(404, "Job not found.")
    if remote["attempt"] != attempt or remote["node"] != host["node_id"]:
        raise HTTPException(409, "This attempt is not current on this host.")
    return UUID(remote["idempotency_key"])


async def _lock_open_job(conn: AsyncConnection, job_id: UUID) -> None:
    """Refuses anything that arrives after a job was settled. The row lock makes this
    and settlement take turns, so results can't change once credits have moved."""
    row = await (await conn.execute(
        "SELECT 1 FROM jobs WHERE id = %s AND settled_at IS NULL FOR UPDATE", (job_id,))).fetchone()
    if row is None:
        raise HTTPException(409, "This job is already settled.")


@router.post("/register")
async def register(request: Request, host: dict = Depends(require_host)) -> dict:
    """Gives an agent what it needs to join the cluster. The coordinator has one
    shared worker token until per-host tokens exist (docs/DESIGN.md §14)."""
    return {"node_id": host["node_id"], "cluster_token": request.app.state.settings.cluster_token}


@router.post("/jobs/{orch_job_id}/attempts/{attempt}/logs")
async def append_logs(orch_job_id: str, attempt: int, offset: int, request: Request,
                      host: dict = Depends(require_host)) -> dict:
    job_id = await _authorize_attempt(request, host, orch_job_id, attempt)
    data = await request.body()
    if len(data) > MAX_LOG_BYTES:
        raise HTTPException(413, "Too many logs.")
    try:
        async with request.app.state.pool.connection() as conn, conn.transaction():
            await _lock_open_job(conn, job_id)
            return {"size": request.app.state.blobs.append_logs(job_id, attempt, offset, data)}
    except LogGap as gap:
        raise HTTPException(409, {"size": gap.size}) from None
    except TooLarge:
        raise HTTPException(413, "Too many logs.") from None


@router.put("/jobs/{orch_job_id}/attempts/{attempt}/output")
async def put_output(orch_job_id: str, attempt: int, request: Request,
                     host: dict = Depends(require_host)) -> dict:
    job_id = await _authorize_attempt(request, host, orch_job_id, attempt)
    pool, blobs = request.app.state.pool, request.app.state.blobs
    async with pool.connection() as conn, conn.transaction():
        await _lock_open_job(conn, job_id)  # before reading up to 100 MiB for nothing
    tmp = blobs.open_output_upload(job_id, attempt)
    size = 0
    try:
        with tmp.open("wb") as f:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_OUTPUT_BYTES:
                    raise HTTPException(413, "Output is too large.")
                f.write(chunk)
        async with pool.connection() as conn, conn.transaction():
            await _lock_open_job(conn, job_id)
            os.replace(tmp, blobs.output_path(job_id, attempt))
    finally:
        tmp.unlink(missing_ok=True)
    return {"size": size}


@router.post("/jobs/{orch_job_id}/attempts/{attempt}/seal")
async def seal(orch_job_id: str, attempt: int, body: SealIn, request: Request,
               host: dict = Depends(require_host)) -> dict:
    """The attempt's logs and output are final. Sent before `finished`, so a job
    that reports done already has its results stored."""
    job_id = await _authorize_attempt(request, host, orch_job_id, attempt)
    path = request.app.state.blobs.output_path(job_id, attempt)
    output_bytes = path.stat().st_size if path.exists() else None
    async with request.app.state.pool.connection() as conn, conn.transaction():
        await _lock_open_job(conn, job_id)
        await conn.execute(
            "INSERT INTO job_attempts (job_id, attempt, logs_truncated, output_bytes) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT (job_id, attempt) DO UPDATE SET "
            "logs_truncated = EXCLUDED.logs_truncated, output_bytes = EXCLUDED.output_bytes",
            (job_id, attempt, body.logs_truncated, output_bytes))
    return {"ok": True}
