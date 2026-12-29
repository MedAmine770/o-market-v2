"""Schema migrations: numbered SQL files, each applied once, in order."""

from __future__ import annotations

from importlib import resources

from psycopg import AsyncConnection

MIGRATION_LOCK = 7217001  # any constant: serialises concurrent starts


async def migrate(conn: AsyncConnection) -> None:
    await conn.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK,))
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
    )
    cursor = await conn.execute("SELECT name FROM schema_migrations")
    applied = {row["name"] for row in await cursor.fetchall()}
    files = resources.files("omarket") / "migrations"
    for path in sorted(files.iterdir(), key=lambda p: p.name):
        if path.name.endswith(".sql") and path.name not in applied:
            await conn.execute(path.read_text())
            await conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (path.name,))
