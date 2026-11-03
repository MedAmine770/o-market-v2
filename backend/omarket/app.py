"""The HTTP application. Only health endpoints so far (DESIGN.md §13)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from psycopg_pool import AsyncConnectionPool

from . import __version__
from .config import Settings, load_settings

CHECK_TIMEOUT_S = 2


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        resolved = settings or load_settings()
        app.state.settings = resolved
        pool = AsyncConnectionPool(resolved.database_conninfo, open=False, min_size=1, max_size=10,
                                   timeout=CHECK_TIMEOUT_S)
        # wait=False: the API must start, and report not ready, while Postgres is down.
        await pool.open(wait=False)
        app.state.pool = pool
        try:
            async with httpx.AsyncClient(timeout=CHECK_TIMEOUT_S) as coordinator:
                app.state.coordinator = coordinator
                yield
        finally:
            await pool.close()

    app = FastAPI(title="O-Market", version=__version__, lifespan=lifespan,
                  docs_url="/api/docs", openapi_url="/api/openapi.json", redoc_url=None)

    @app.get("/api/healthz")
    async def healthz() -> dict:
        """Liveness: this process is up. It checks no dependency, so that a
        Postgres outage doesn't get the backend restarted."""
        return {"status": "ok", "version": __version__}

    @app.get("/api/readyz")
    async def readyz(request: Request) -> JSONResponse:
        """Readiness: whether this process can reach what it depends on."""
        checks = {
            "database": await _database_ok(request.app.state.pool),
            "coordinator": await _coordinator_ok(request.app.state.coordinator,
                                                 request.app.state.settings),
        }
        ready = all(checks.values())
        return JSONResponse({"status": "ok" if ready else "unavailable", "checks": checks},
                            status_code=200 if ready else 503)

    return app


async def _database_ok(pool: AsyncConnectionPool) -> bool:
    try:
        async with pool.connection() as conn:
            await conn.execute("SELECT 1")
        return True
    except (psycopg.Error, TimeoutError):  # PoolTimeout is a psycopg.Error
        return False


async def _coordinator_ok(client: httpx.AsyncClient, settings: Settings) -> bool:
    try:
        response = await client.get(f"{settings.coordinator_admin_url}/healthz")
        return response.status_code == 200
    except httpx.HTTPError:
        return False


app = create_app()
