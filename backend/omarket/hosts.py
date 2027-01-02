"""What hosts do on the website: add a machine, and see what it has run and earned."""

from __future__ import annotations

import secrets
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from psycopg import AsyncConnection
from pydantic import BaseModel

from .auth import require_user, token_hash

router = APIRouter(prefix="/api")


class HostIn(BaseModel):
    name: str


def install_command(settings) -> str:
    """Asks for the token, so that it isn't in the command: a command stays in the
    shell's history, and its options are visible in `ps` and `docker inspect`."""
    return (
        f"docker run --rm -it -v omarket-host:/run/omarket {settings.agent_image} "
        "--save-token /run/omarket/token && "
        "docker run -d --name omarket-host --add-host=host.docker.internal:host-gateway "
        "-v /var/run/docker.sock:/var/run/docker.sock -v omarket-host:/run/omarket:ro "
        f"{settings.agent_image} --token-file /run/omarket/token "
        f"--server {settings.public_agent_url}"
    )


async def insert_host(conn: AsyncConnection, user_id, name: str, token: str) -> dict:
    return await (await conn.execute(
        "INSERT INTO hosts (user_id, name, node_id, token_hash) VALUES (%s, %s, %s, %s) "
        "RETURNING id, name, node_id",
        (user_id, name, f"host-{uuid4()}", token_hash(token)))).fetchone()


@router.post("/hosts", status_code=201)
async def add_host(body: HostIn, request: Request, user: dict = Depends(require_user)) -> dict:
    name = body.name.strip()
    if not 1 <= len(name) <= 64:
        raise HTTPException(422, "Give your machine a name of up to 64 characters.")
    token = "omh_" + secrets.token_urlsafe(32)
    async with request.app.state.pool.connection() as conn:
        host = await insert_host(conn, user["id"], name, token)
    # The token is shown here once. Only its hash is stored.
    return {"id": host["id"], "name": host["name"], "token": token,
            "install_command": install_command(request.app.state.settings)}


@router.get("/hosts")
async def list_hosts(request: Request, user: dict = Depends(require_user)) -> dict:
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            "SELECT h.id, h.name, h.node_id, h.created_at, "
            "count(j.id) FILTER (WHERE j.cost > 0) AS jobs_paid, "
            "coalesce(sum(j.cost), 0)::bigint AS earned "
            "FROM hosts h LEFT JOIN jobs j ON j.host_id = h.id AND j.settled_at IS NOT NULL "
            "WHERE h.user_id = %s GROUP BY h.id ORDER BY h.created_at", (user["id"],))).fetchall()
    try:
        nodes = {n["node_id"]: n for n in await request.app.state.coordinator.nodes()}
    except httpx.HTTPError:
        nodes = {}
    hosts = []
    for row in rows:
        node = nodes.get(row.pop("node_id"))
        online = node is not None and node["health"] == "alive"
        hosts.append({**row, "online": online, "running": node["running"] if online else 0,
                      "slots": node["slots"] if node else None})
    return {"hosts": hosts}


@router.get("/host-jobs")
async def host_jobs(request: Request, user: dict = Depends(require_user)) -> dict:
    """Jobs on this user's machines. Nothing here identifies the renter."""
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            "SELECT j.id, j.state, j.cost, j.started_at, j.ended_at, h.name AS host_name "
            "FROM jobs j JOIN hosts h ON h.id = j.host_id WHERE h.user_id = %s "
            "ORDER BY j.created_at DESC LIMIT 50", (user["id"],))).fetchall()
    return {"jobs": rows}
