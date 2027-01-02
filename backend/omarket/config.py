"""Settings, from the environment. Secrets come from files, so they never appear
in a container's environment (visible in docker inspect)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from psycopg.conninfo import make_conninfo

DEFAULT_IMAGES = ("python:3.12-alpine", "python:3.12-slim", "alpine:3.20", "ubuntu:24.04")


@dataclass(frozen=True)
class Settings:
    database_conninfo: str
    coordinator_admin_url: str
    blob_dir: str = "/var/lib/omarket/blobs"
    cluster_token: str = ""
    credits_per_second: int = 1
    signup_grant: int = 10_000
    allowed_images: tuple[str, ...] = DEFAULT_IMAGES
    python_image: str = "python:3.12-alpine"
    public_agent_url: str = "http://host.docker.internal:8000"
    agent_image: str = "omarket-agent:dev"
    cookie_secure: bool = False
    demo_host_tokens_dir: str | None = None
    reconcile_interval_s: float | None = 0.5  # None: no background work (tests)
    job_wait_timeout_s: int = 900
    # Credits never stay in escrow longer than this: after either limit the renter gets
    # everything back (docs/DESIGN.md §5.2). The second is far beyond the longest
    # possible job, so it only matters when something is broken.
    settle_failing_limit_s: int = 3600
    escrow_limit_s: int = 86_400


def load_settings() -> Settings:
    password = Path(os.environ["DATABASE_PASSWORD_FILE"]).read_text().strip()
    cluster_token = Path(os.environ["CLUSTER_TOKEN_FILE"]).read_text().strip()
    images = os.environ.get("ALLOWED_IMAGES")
    return Settings(
        database_conninfo=make_conninfo(os.environ["DATABASE_URL"], password=password),
        coordinator_admin_url=os.environ["COORDINATOR_ADMIN_URL"].rstrip("/"),
        blob_dir=os.environ.get("BLOB_DIR", Settings.blob_dir),
        cluster_token=cluster_token,
        allowed_images=tuple(images.split(",")) if images else DEFAULT_IMAGES,
        public_agent_url=os.environ.get("PUBLIC_AGENT_URL", Settings.public_agent_url),
        demo_host_tokens_dir=os.environ.get("DEMO_HOST_TOKENS_DIR"),
    )
