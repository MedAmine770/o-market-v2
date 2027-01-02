"""What renters do with jobs. Every query is scoped to the logged-in user, and
another user's job answers 404, so job ids can't be probed."""

from __future__ import annotations

import json
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse
from psycopg import AsyncConnection
from pydantic import BaseModel, Field

from . import ledger
from .auth import account_id, require_user

router = APIRouter(prefix="/api")

# The spec travels in a REST body and a WebSocket frame, each capped at 64 KiB.
MAX_SPEC_BYTES = 48 * 1024

JOB_COLUMNS = """
    j.id, j.kind, j.image, j.command, j.max_runtime_s, j.hold, j.state, j.reason, j.exit_code,
    j.attempt, j.cancel_requested, j.started_at, j.ended_at, j.cost, j.settled_at, j.created_at,
    h.name AS host_name, a.sealed_at IS NOT NULL AS sealed,
    coalesce(a.output_bytes, 0) AS output_bytes, coalesce(a.logs_truncated, false) AS logs_truncated
"""
JOB_FROM = """
    FROM jobs j LEFT JOIN hosts h ON h.id = j.host_id
    LEFT JOIN job_attempts a ON a.job_id = j.id AND a.attempt = j.attempt
"""


class JobIn(BaseModel):
    kind: Literal["python", "image"]
    script: str | None = None
    image: str | None = None
    command: list[str] | None = None
    max_runtime_s: int = Field(60, ge=1, le=3600)


def _storable(text: str) -> bool:
    """Postgres can't store NUL, and JSON can carry half of a surrogate pair."""
    return "\x00" not in text and text == text.encode(errors="ignore").decode()


def _resolve_spec(body: JobIn, settings) -> tuple[str, list[str]]:
    if body.kind == "python":
        if not body.script or not body.script.strip():
            raise HTTPException(422, "Write a script to run.")
        image, command = settings.python_image, ["python", "-u", "-c", body.script]
    else:
        if body.image not in settings.allowed_images:
            allowed = ", ".join(settings.allowed_images)
            raise HTTPException(422, f"That image isn't allowed. Choose one of: {allowed}.")
        if not body.command or not any(arg.strip() for arg in body.command):
            raise HTTPException(422, "Enter a command to run.")
        image, command = body.image, body.command
    if not all(_storable(arg) for arg in command):
        raise HTTPException(422, "The job contains characters that can't be stored.")
    if len(json.dumps(command)) > MAX_SPEC_BYTES:
        raise HTTPException(422, f"The job is too large (limit {MAX_SPEC_BYTES // 1024} KiB).")
    return image, command


async def _owned_job(conn: AsyncConnection, job_id: UUID, user_id: UUID) -> dict:
    row = await (await conn.execute(
        f"SELECT {JOB_COLUMNS} {JOB_FROM} WHERE j.id = %s AND j.user_id = %s",
        (job_id, user_id))).fetchone()
    if row is None:
        raise HTTPException(404, "Job not found.")
    return row


@router.post("/jobs", status_code=201)
async def submit(body: JobIn, request: Request, user: dict = Depends(require_user)) -> dict:
    settings = request.app.state.settings
    image, command = _resolve_spec(body, settings)
    hold = settings.credits_per_second * body.max_runtime_s
    async with request.app.state.pool.connection() as conn, conn.transaction():
        job = await (await conn.execute(
            "INSERT INTO jobs (user_id, kind, image, command, max_runtime_s, hold) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            (user["id"], body.kind, image, command, body.max_runtime_s, hold))).fetchone()
        account = await account_id(conn, user["id"])
        try:
            await ledger.post(conn, "job_hold", f"job:{job['id']}:hold",
                              [(account, -hold), (ledger.ESCROW, hold)], job_id=job["id"])
        except ledger.InsufficientCredits:
            raise HTTPException(
                402, f"This job can hold up to {hold} credits, which is more than you have."
            ) from None
        return await _owned_job(conn, job["id"], user["id"])


@router.get("/jobs")
async def list_jobs(request: Request, user: dict = Depends(require_user)) -> dict:
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            f"SELECT {JOB_COLUMNS} {JOB_FROM} WHERE j.user_id = %s "
            "ORDER BY j.created_at DESC LIMIT 50", (user["id"],))).fetchall()
    return {"jobs": rows}


@router.get("/jobs/{job_id}")
async def get_job(job_id: UUID, request: Request, user: dict = Depends(require_user)) -> dict:
    async with request.app.state.pool.connection() as conn:
        return await _owned_job(conn, job_id, user["id"])


@router.post("/jobs/{job_id}/cancel")
async def cancel(job_id: UUID, request: Request, user: dict = Depends(require_user)) -> dict:
    """Records the request. The reconciler tells the coordinator and settles."""
    async with request.app.state.pool.connection() as conn:
        job = await _owned_job(conn, job_id, user["id"])
        if job["settled_at"] is not None:
            raise HTTPException(409, "This job has already finished.")
        await conn.execute("UPDATE jobs SET cancel_requested = true WHERE id = %s", (job_id,))
        return await _owned_job(conn, job_id, user["id"])


@router.get("/jobs/{job_id}/logs")
async def logs(job_id: UUID, request: Request, user: dict = Depends(require_user)) -> Response:
    """Text only, and nosniff: a job's output is untrusted, so a browser must
    never treat it as a page."""
    async with request.app.state.pool.connection() as conn:
        job = await _owned_job(conn, job_id, user["id"])
    data = request.app.state.blobs.read_logs(job_id, job["attempt"])
    return Response(data, media_type="text/plain; charset=utf-8",
                    headers={"X-Content-Type-Options": "nosniff"})


@router.get("/jobs/{job_id}/output")
async def output(job_id: UUID, request: Request, user: dict = Depends(require_user)) -> Response:
    async with request.app.state.pool.connection() as conn:
        job = await _owned_job(conn, job_id, user["id"])
    if not job["output_bytes"]:
        raise HTTPException(404, "This job has no output files.")
    path = request.app.state.blobs.output_path(job_id, job["attempt"])
    return FileResponse(path, media_type="application/x-tar", filename=f"job-{job_id}-output.tar",
                        headers={"X-Content-Type-Options": "nosniff"})
