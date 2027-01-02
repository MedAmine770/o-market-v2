"""Runs a stranger's job in a locked-down container and delivers what it produced.

The limits are set here, in the agent, so that nothing a backend or a renter sends
can turn them off. Containers are still not strong isolation for hostile code
(docs/DESIGN.md §8).

Input and output are copied in and out rather than bind-mounted: the agent runs in
a container, and a mount path would refer to the host's filesystem, not its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import tarfile
import tempfile
import time
from collections.abc import AsyncIterator

import docker
from docker import errors as docker_errors
from docker.types import Ulimit
from orch_worker.runtimes import OnStarted, Outcome

from .backend import Backend, Rejected

log = logging.getLogger("omarket_agent")

NOBODY = 65534
OUTPUT_DIR = "/output"
CPUS = 1
MEMORY_BYTES = 1024 * 1024 * 1024
MAX_PROCESSES = 256
MAX_FILE_BYTES = 1024 * 1024 * 1024
MAX_LOG_BYTES = 1024 * 1024
MAX_OUTPUT_BYTES = 100 * 1024 * 1024
LOG_FLUSH_INTERVAL_S = 1.0
CHUNK_BYTES = 1024 * 1024
KILLED = 128 + 9  # the exit code of a process ended by SIGKILL
HOST_LABEL = "omarket.host"


def container_options(job_id: str, attempt: int, host: str = "") -> dict:
    """The safety policy for every job. Tested against real Docker."""
    return {
        "network_mode": "none",
        "user": f"{NOBODY}:{NOBODY}",
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges"],
        "nano_cpus": CPUS * 1_000_000_000,
        "mem_limit": MEMORY_BYTES,
        "memswap_limit": MEMORY_BYTES,  # equal to mem_limit: no swap
        "pids_limit": MAX_PROCESSES,
        "ulimits": [Ulimit(name="fsize", soft=MAX_FILE_BYTES, hard=MAX_FILE_BYTES)],
        "log_config": {"type": "json-file", "config": {"max-size": "10m", "max-file": "1"}},
        "working_dir": OUTPUT_DIR,
        "labels": {"orch.job_id": job_id, "orch.attempt": str(attempt), HOST_LABEL: host},
        "privileged": False,
    }


def _output_dir_archive() -> bytes:
    """A tar holding an empty /output that the job's user can write to."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        info = tarfile.TarInfo("output")
        info.type = tarfile.DIRTYPE
        info.mode = 0o755
        info.uid = info.gid = NOBODY
        tar.addfile(info)
    return buffer.getvalue()


class _LogStream:
    """Collects a container's output up to the cap, and uploads what's new."""

    def __init__(self, backend: Backend, job_id: str, attempt: int):
        self.backend = backend
        self.job_id = job_id
        self.attempt = attempt
        self.buffer = bytearray()
        self.sent = 0
        self.truncated = False

    def add(self, chunk: bytes) -> None:
        room = MAX_LOG_BYTES - len(self.buffer)
        if len(chunk) > room:
            self.truncated = True
        self.buffer += chunk[:room]

    async def flush(self) -> None:
        if self.sent < len(self.buffer):
            self.sent = await self.backend.append_logs(
                self.job_id, self.attempt, self.sent, bytes(self.buffer[self.sent:]))

    async def flush_periodically(self) -> None:
        while True:
            await asyncio.sleep(LOG_FLUSH_INTERVAL_S)
            try:
                await self.flush()
            except Rejected as e:  # the final flush decides whether this matters
                log.warning("job %s: log upload failed: %s", self.job_id, e)


class MarketplaceRuntime:
    def __init__(self, backend: Backend, client: docker.DockerClient | None = None,
                 host: str = ""):
        self.backend = backend
        self.client = client or docker.from_env()
        self.host = host

    def remove_leftovers(self) -> int:
        """Removes jobs that an earlier agent for this host left behind when it was
        killed. Nothing enforces their time limit any more, and their results can't be
        delivered. Only containers with this host's own label are touched."""
        leftovers = self.client.containers.list(
            all=True, filters={"label": f"{HOST_LABEL}={self.host}"})
        for container in leftovers:
            log.warning("removing a job container left by an earlier run: %s", container.name)
            with contextlib.suppress(docker_errors.NotFound):
                container.remove(force=True)
        return len(leftovers)

    async def run(self, job_id: str, attempt: int, spec: dict, on_started: OnStarted) -> Outcome:
        image = spec["image"]
        try:
            pulled = await asyncio.to_thread(self._ensure_image, image)
            creating = asyncio.create_task(
                asyncio.to_thread(self._create, job_id, attempt, spec))
            try:
                container = await asyncio.shield(creating)
            except asyncio.CancelledError:
                # A thread can't be interrupted: it still creates the container.
                with contextlib.suppress(docker_errors.APIError):
                    leftover = await creating
                    await asyncio.to_thread(leftover.remove, force=True)
                raise
        except docker_errors.NotFound:
            return Outcome(error=f"image not found: {image}")
        except docker_errors.APIError as e:
            return Outcome(error=f"could not create the container: {e.explanation or e}")

        try:
            try:
                await asyncio.to_thread(container.start)
            except docker_errors.APIError as e:  # for example, no such command in the image
                return Outcome(error=f"could not start the job: {e.explanation or e}")
            start = time.monotonic()
            await on_started(pulled)
            return await self._supervise(container, job_id, attempt, spec, start)
        finally:
            # Also on cancel: force-remove kills the container if it still runs.
            await asyncio.shield(asyncio.to_thread(container.remove, force=True))

    def _ensure_image(self, image: str) -> bool:
        """Returns True if the image had to be pulled."""
        try:
            self.client.images.get(image)
            return False
        except docker_errors.ImageNotFound:
            self.client.images.pull(image)
            return True

    def _create(self, job_id: str, attempt: int, spec: dict):
        container = self.client.containers.create(spec["image"], spec["command"],
                                                  **container_options(job_id, attempt, self.host))
        container.put_archive("/", _output_dir_archive())
        return container

    async def _supervise(self, container, job_id: str, attempt: int, spec: dict,
                         start: float) -> Outcome:
        logs = _LogStream(self.backend, job_id, attempt)

        def pump() -> None:
            for chunk in container.logs(stream=True, follow=True):
                logs.add(chunk)

        pumping = asyncio.create_task(asyncio.to_thread(pump))
        flushing = asyncio.create_task(logs.flush_periodically())
        error = None
        exit_code = None
        try:
            try:
                result = await asyncio.wait_for(asyncio.to_thread(container.wait),
                                                spec["max_runtime_s"])
                exit_code = result["StatusCode"]
            except TimeoutError:
                error = "max_runtime_s exceeded"
                await asyncio.to_thread(container.kill)
            # The stream ends when the container does. Bounded, so that a stuck
            # stream can't hold the result back.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(pumping), 5)
        finally:
            flushing.cancel()
            pumping.cancel()

        run_ms = int((time.monotonic() - start) * 1000)
        if error is None and await asyncio.to_thread(self._out_of_memory, container, exit_code):
            error = "memory limit exceeded"
        try:
            over_limit = await self._deliver_output(container, job_id, attempt)
            if over_limit and error is None:
                error = f"output over the {MAX_OUTPUT_BYTES // (1024 * 1024)} MiB limit"
            await logs.flush()
            await self.backend.seal(job_id, attempt, logs.truncated)
        except Rejected as e:
            # Without a seal the host isn't paid and the renter isn't charged.
            log.error("job %s attempt %d: could not deliver results: %s", job_id, attempt, e)
            return Outcome(error="the host could not deliver the results", run_ms=run_ms)
        if error is not None:
            return Outcome(error=error, run_ms=run_ms)
        return Outcome(exit_code=exit_code, run_ms=run_ms)

    @staticmethod
    def _out_of_memory(container, exit_code: int | None) -> bool:
        """Docker on Linux sometimes never sets OOMKilled (6-18% of kills, measured on
        28.0.4). A container's main process can't be SIGKILLed from inside it, and we
        didn't kill it here, so that exit code means the kernel did."""
        container.reload()
        return container.attrs["State"]["OOMKilled"] or exit_code == KILLED

    async def _deliver_output(self, container, job_id: str, attempt: int) -> bool:
        """Uploads /output if the job wrote anything. Returns True if it was over
        the limit, in which case nothing is uploaded."""
        with tempfile.TemporaryFile() as spool:
            over_limit = await asyncio.to_thread(self._spool_output, container, spool)
            if over_limit or not self._has_files(spool):
                return over_limit

            async def chunks() -> AsyncIterator[bytes]:
                spool.seek(0)
                while chunk := spool.read(CHUNK_BYTES):
                    yield chunk

            await self.backend.put_output(job_id, attempt, chunks)
        return False

    @staticmethod
    def _spool_output(container, spool) -> bool:
        stream, _ = container.get_archive(OUTPUT_DIR)
        size = 0
        for chunk in stream:
            size += len(chunk)
            if size > MAX_OUTPUT_BYTES:
                return True
            spool.write(chunk)
        return False

    @staticmethod
    def _has_files(spool) -> bool:
        spool.seek(0)
        with tarfile.open(fileobj=spool, mode="r:") as tar:
            return any(not member.isdir() for member in tar)
