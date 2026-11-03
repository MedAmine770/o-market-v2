"""Settings, from the environment. The database password comes from a file, so
it never appears in a container's environment (visible in docker inspect)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from psycopg.conninfo import make_conninfo


@dataclass(frozen=True)
class Settings:
    database_conninfo: str
    coordinator_admin_url: str


def load_settings() -> Settings:
    password = Path(os.environ["DATABASE_PASSWORD_FILE"]).read_text().strip()
    return Settings(
        database_conninfo=make_conninfo(os.environ["DATABASE_URL"], password=password),
        coordinator_admin_url=os.environ["COORDINATOR_ADMIN_URL"].rstrip("/"),
    )
