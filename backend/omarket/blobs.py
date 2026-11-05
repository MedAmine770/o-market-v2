"""Logs and output on disk, one directory per attempt. Metadata is in Postgres."""

from __future__ import annotations

import os
from pathlib import Path
from uuid import UUID

MAX_LOG_BYTES = 1024 * 1024
MAX_OUTPUT_BYTES = 100 * 1024 * 1024


class LogGap(Exception):
    """An append started past the end of the file. Carries the current size."""

    def __init__(self, size: int):
        super().__init__(size)
        self.size = size


class TooLarge(Exception):
    pass


class BlobStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)

    def _dir(self, job_id: UUID, attempt: int) -> Path:
        return self.root / str(job_id) / str(attempt)

    def logs_path(self, job_id: UUID, attempt: int) -> Path:
        return self._dir(job_id, attempt) / "logs"

    def output_path(self, job_id: UUID, attempt: int) -> Path:
        return self._dir(job_id, attempt) / "output.tar"

    def append_logs(self, job_id: UUID, attempt: int, offset: int, data: bytes) -> int:
        """Writes `data` at `offset`. Bytes already stored are skipped, so a retry
        after a lost response is harmless. Returns the new size."""
        path = self.logs_path(job_id, attempt)
        path.parent.mkdir(parents=True, exist_ok=True)
        size = path.stat().st_size if path.exists() else 0
        if offset > size:
            raise LogGap(size)
        new = data[size - offset:]
        if size + len(new) > MAX_LOG_BYTES:
            raise TooLarge
        if new:
            with path.open("ab") as f:
                f.write(new)
        return size + len(new)

    def read_logs(self, job_id: UUID, attempt: int) -> bytes:
        path = self.logs_path(job_id, attempt)
        return path.read_bytes() if path.exists() else b""

    def open_output_upload(self, job_id: UUID, attempt: int) -> Path:
        path = self.output_path(job_id, attempt)
        path.parent.mkdir(parents=True, exist_ok=True)
        return path.with_suffix(f".tmp{os.getpid()}")
