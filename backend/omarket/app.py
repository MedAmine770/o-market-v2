"""The HTTP application."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from . import __version__, agent_api, auth, hosts, jobs, reconciler
from .blobs import BlobStore
from .config import Settings, load_settings
from .coordinator import CoordinatorClient
from .db import migrate

log = logging.getLogger("omarket")

CHECK_TIMEOUT_S = 2
DEMO_OWNER_EMAIL = "demo-hosts@omarket.invalid"


async def seed_demo_hosts(conn: psycopg.AsyncConnection, tokens_dir: str) -> None:
    """Compose's demo hosts, owned by a user who can't log in. Each file in the
    directory is one host: its name is the host's, its content the token."""
    user = await (await conn.execute(
        "INSERT INTO users (email) VALUES (%s) ON CONFLICT (lower(email)) "
        "DO UPDATE SET email = EXCLUDED.email RETURNING id", (DEMO_OWNER_EMAIL,))).fetchone()
    await conn.execute("INSERT INTO accounts (kind, user_id) VALUES ('user', %s) "
                       "ON CONFLICT (user_id) DO NOTHING", (user["id"],))
    for path in sorted(Path(tokens_dir).iterdir()):
        token_hash = auth.token_hash(path.read_text().strip())
        await conn.execute(
            "INSERT INTO hosts (user_id, name, node_id, token_hash) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (node_id) DO UPDATE SET token_hash = EXCLUDED.token_hash",
            (user["id"], path.name, path.name, token_hash))


async def _background(app: FastAPI) -> None:
    """Waits for Postgres, migrates, then reconciles for as long as we run."""
    settings: Settings = app.state.settings
    while True:
        try:
            async with app.state.pool.connection() as conn, conn.transaction():
                await migrate(conn)
                if settings.demo_host_tokens_dir:
                    await seed_demo_hosts(conn, settings.demo_host_tokens_dir)
            break
        except (psycopg.Error, TimeoutError) as e:
            log.warning("waiting for the database: %s", e)
            await asyncio.sleep(1)
    app.state.migrated = True
    if settings.reconcile_interval_s is not None:
        await reconciler.run_forever(app.state.pool, app.state.coordinator, settings)


def create_app(settings: Settings | None = None,
               coordinator: CoordinatorClient | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        resolved = settings or load_settings()
        app.state.settings = resolved
        app.state.blobs = BlobStore(resolved.blob_dir)
        app.state.migrated = False
        app.state.coordinator = coordinator or CoordinatorClient(resolved.coordinator_admin_url,
                                                                 CHECK_TIMEOUT_S)
        pool = AsyncConnectionPool(resolved.database_conninfo, open=False, min_size=1, max_size=10,
                                   timeout=CHECK_TIMEOUT_S, kwargs={"row_factory": dict_row})
        # wait=False: the API must start, and report not ready, while Postgres is down.
        await pool.open(wait=False)
        app.state.pool = pool
        background = asyncio.create_task(_background(app))
        try:
            yield
        finally:
            background.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await background
            if coordinator is None:
                await app.state.coordinator.close()
            await pool.close()

    # API_DOCS=1 serves them while developing. They tell a stranger every endpoint.
    docs = os.environ.get("API_DOCS") == "1"
    app = FastAPI(title="O-Market", version=__version__, lifespan=lifespan, redoc_url=None,
                  docs_url="/api/docs" if docs else None,
                  openapi_url="/api/openapi.json" if docs else None)
    app.include_router(auth.router)
    app.include_router(jobs.router)
    app.include_router(hosts.router)
    app.include_router(agent_api.router)

    @app.get("/api/healthz")
    async def healthz() -> dict:
        """Liveness: this process is up. It checks no dependency, so that a
        Postgres outage doesn't get the backend restarted."""
        return {"status": "ok", "version": __version__}

    @app.get("/api/readyz")
    async def readyz(request: Request) -> JSONResponse:
        """Readiness: whether this process can reach what it depends on."""
        checks = {
            "database": await _database_ok(request.app),
            "coordinator": await request.app.state.coordinator.healthy(),
        }
        ready = all(checks.values())
        return JSONResponse({"status": "ok" if ready else "unavailable", "checks": checks},
                            status_code=200 if ready else 503)

    return app


async def _database_ok(app: FastAPI) -> bool:
    if not app.state.migrated:
        return False
    try:
        async with app.state.pool.connection() as conn:
            await conn.execute("SELECT 1")
        return True
    except (psycopg.Error, TimeoutError):  # PoolTimeout is a psycopg.Error
        return False


app = create_app()
