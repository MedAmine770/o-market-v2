"""The safety policy and result delivery, against real Docker with real containers."""

from __future__ import annotations

import asyncio
import contextlib
import io
import tarfile
import threading
import time
import uuid

import docker
import pytest

from omarket_agent import runtime as runtime_module
from omarket_agent.backend import Rejected
from omarket_agent.runtime import MarketplaceRuntime

IMAGE = "python:3.12-alpine"


class FakeBackend:
    """Stands in for the backend's HTTP API and records what the runtime delivers."""

    def __init__(self):
        self.logs = bytearray()
        self.output: bytes | None = None
        self.sealed: dict | None = None
        self.reject_seal = False

    async def append_logs(self, job_id, attempt, offset, data):
        assert offset == len(self.logs)
        self.logs += data
        return len(self.logs)

    async def put_output(self, job_id, attempt, chunks):
        self.output = b"".join([c async for c in chunks()])

    async def seal(self, job_id, attempt, logs_truncated):
        if self.reject_seal:
            raise Rejected("no")
        self.sealed = {"job_id": job_id, "attempt": attempt, "logs_truncated": logs_truncated}


@pytest.fixture(scope="module")
def client():
    c = docker.from_env()
    c.images.pull(IMAGE)
    return c


def execute(client, script: str, max_runtime_s: int = 30, image: str = IMAGE, command=None):
    backend = FakeBackend()
    started = []

    async def on_started(pulled):
        started.append(pulled)

    runtime = MarketplaceRuntime(backend, client)
    spec = {"image": image, "command": command or ["python", "-u", "-c", script],
            "max_runtime_s": max_runtime_s}
    job_id = str(uuid.uuid4())
    outcome = asyncio.run(runtime.run(job_id, 3, spec, on_started))
    # Whatever happened, nothing is left behind.
    assert client.containers.list(all=True, filters={"label": f"orch.job_id={job_id}"}) == []
    return outcome, backend, started


def members(tar_bytes: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as tar:
        return {m.name: tar.extractfile(m).read() for m in tar if m.isfile()}


# ---- results -----------------------------------------------------------------

def test_output_logs_and_seal_are_delivered(client):
    outcome, backend, started = execute(client, (
        "print('hello from the job')\n"
        "open('result.txt', 'w').write('42')\n"
        "open('/output/second.txt', 'w').write('x')\n"))
    assert outcome.exit_code == 0 and outcome.error is None
    assert started == [False]
    assert backend.logs == b"hello from the job\n"
    assert members(backend.output) == {"output/result.txt": b"42", "output/second.txt": b"x"}
    assert backend.sealed["attempt"] == 3 and backend.sealed["logs_truncated"] is False


def test_no_files_means_no_output_upload(client):
    outcome, backend, _ = execute(client, "print('only logs')")
    assert outcome.exit_code == 0 and backend.output is None and backend.sealed is not None


def test_nonzero_exit_is_reported_with_its_logs(client):
    outcome, backend, _ = execute(client, "import sys; print('bye'); sys.exit(3)")
    assert outcome.exit_code == 3 and backend.logs == b"bye\n" and backend.sealed is not None


def test_stderr_is_captured(client):
    _, backend, _ = execute(client, "import sys; print('oops', file=sys.stderr)")
    assert b"oops" in backend.logs


def test_a_missing_image_fails_before_starting(client):
    outcome, backend, started = execute(client, "", image="alpine:no-such-tag-omarket",
                                        command=["true"])
    assert outcome.error.startswith("image not found") and started == []
    assert backend.sealed is None


def test_a_missing_command_fails_before_starting(client):
    outcome, backend, started = execute(client, "", command=["/no/such/command"])
    assert outcome.error.startswith("could not start the job") and started == []
    assert backend.sealed is None


def test_without_a_seal_the_host_reports_failure(client, monkeypatch):
    original = FakeBackend.seal

    async def refuse(self, *args):
        raise Rejected("refused")

    monkeypatch.setattr(FakeBackend, "seal", refuse)
    outcome, _, _ = execute(client, "print('done')")
    assert outcome.error == "the host could not deliver the results"
    monkeypatch.setattr(FakeBackend, "seal", original)


def test_cancelling_kills_and_removes_the_container(client):
    backend = FakeBackend()
    job_id = str(uuid.uuid4())

    async def scenario():
        started = asyncio.Event()

        async def on_started(_):
            started.set()

        task = asyncio.create_task(MarketplaceRuntime(backend, client).run(
            job_id, 1, {"image": IMAGE, "command": ["sleep", "60"], "max_runtime_s": 60},
            on_started))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(scenario(), 30))
    assert client.containers.list(all=True, filters={"label": f"orch.job_id={job_id}"}) == []
    assert backend.sealed is None


# ---- limits ------------------------------------------------------------------

def test_there_is_no_network(client):
    outcome, backend, _ = execute(client, (
        "import socket\n"
        "print('routes', open('/proc/net/route').read().splitlines()[1:])\n"
        "try:\n"
        "    socket.create_connection(('1.1.1.1', 53), timeout=2)\n"
        "    print('CONNECTED')\n"
        "except OSError as e:\n"
        "    print('refused', e)\n"))
    assert outcome.exit_code == 0
    assert b"CONNECTED" not in backend.logs and b"refused" in backend.logs
    assert backend.logs.startswith(b"routes []")


def test_the_job_is_not_root_and_has_no_capabilities(client):
    outcome, backend, _ = execute(client, (
        "import os\n"
        "print(os.getuid(), os.getgid())\n"
        "print(open('/proc/self/status').read())\n"))
    assert outcome.exit_code == 0
    assert backend.logs.startswith(b"65534 65534")
    assert b"CapEff:\t0000000000000000" in backend.logs
    assert b"NoNewPrivs:\t1" in backend.logs


def test_the_job_cannot_write_outside_its_own_directories(client):
    _, backend, _ = execute(client, (
        "try:\n"
        "    open('/etc/x', 'w')\n"
        "    print('WROTE')\n"
        "except OSError:\n"
        "    print('denied')\n"))
    assert backend.logs == b"denied\n"


def test_the_memory_limit_kills_the_job(client, monkeypatch):
    monkeypatch.setattr(runtime_module, "MEMORY_BYTES", 64 * 1024 * 1024)
    outcome, backend, _ = execute(client, (
        "x = []\n"
        "while True:\n"
        "    x.append(bytearray(8 * 1024 * 1024))\n"
        "    x[-1][::4096] = b'1' * len(x[-1][::4096])\n"))
    assert outcome.error == "memory limit exceeded"
    assert backend.sealed is not None  # it ran, so the logs still count


def test_a_memory_kill_is_reported_even_if_docker_misses_it(client, monkeypatch):
    """Docker on Linux sometimes never sets OOMKilled."""
    monkeypatch.setattr(runtime_module, "MEMORY_BYTES", 64 * 1024 * 1024)
    reload = docker.models.containers.Container.reload

    def reload_without_the_flag(self):
        reload(self)
        self.attrs["State"]["OOMKilled"] = False

    monkeypatch.setattr(docker.models.containers.Container, "reload", reload_without_the_flag)
    outcome, _, _ = execute(client, "x = bytearray(512 * 1024 * 1024); x[::4096] = b'1' * 131072")
    assert outcome.error == "memory limit exceeded"


def test_a_job_cannot_fake_a_memory_kill_by_killing_itself(client):
    outcome, backend, _ = execute(client, (
        "import os, signal\n"
        "os.kill(os.getpid(), signal.SIGKILL)\n"
        "print('still here')\n"))
    assert outcome.exit_code == 0 and backend.logs == b"still here\n"


def test_the_cpu_limit_is_applied(client):
    _, backend, _ = execute(client, "print(open('/sys/fs/cgroup/cpu.max').read())")
    assert backend.logs.startswith(b"100000 100000")  # one CPU's worth


def test_the_process_limit_stops_a_fork_bomb(client, monkeypatch):
    monkeypatch.setattr(runtime_module, "MAX_PROCESSES", 16)
    _, backend, _ = execute(client, (
        "import os, time\n"
        "count = 0\n"
        "try:\n"
        "    for _ in range(100):\n"
        "        if os.fork() == 0:\n"
        "            time.sleep(5)\n"
        "            os._exit(0)\n"
        "        count += 1\n"
        "except OSError:\n"
        "    print('stopped after', count)\n"), max_runtime_s=20)
    assert b"stopped after" in backend.logs


def test_the_time_limit_kills_the_job(client):
    outcome, backend, _ = execute(client, "import time; print('up', flush=True); time.sleep(60)",
                                  max_runtime_s=2)
    assert outcome.error == "max_runtime_s exceeded"
    assert 2000 <= outcome.run_ms < 10_000
    assert backend.logs == b"up\n" and backend.sealed is not None


def test_a_single_file_cannot_grow_past_the_limit(client, monkeypatch):
    monkeypatch.setattr(runtime_module, "MAX_FILE_BYTES", 1024 * 1024)
    _, backend, _ = execute(client, (
        "import signal; signal.signal(signal.SIGXFSZ, signal.SIG_IGN)\n"
        "f = open('big', 'wb')\n"
        "try:\n"
        "    for _ in range(5):\n"
        "        f.write(b'x' * 1024 * 1024); f.flush()\n"
        "except OSError as e:\n"
        "    print('stopped', e.errno)\n"))
    assert b"stopped" in backend.logs


def test_logs_over_the_cap_are_truncated_and_marked(client, monkeypatch):
    monkeypatch.setattr(runtime_module, "MAX_LOG_BYTES", 1000)
    _, backend, _ = execute(client, "print('x' * 5000)")
    assert len(backend.logs) == 1000 and backend.sealed["logs_truncated"] is True


def test_output_over_the_cap_is_not_uploaded_and_is_reported(client, monkeypatch):
    monkeypatch.setattr(runtime_module, "MAX_OUTPUT_BYTES", 10_000)
    outcome, backend, _ = execute(client, "open('big', 'wb').write(b'x' * 50_000)")
    assert outcome.error.startswith("output over") and backend.output is None
    assert backend.sealed is not None


# ---- nothing keeps running ---------------------------------------------------

def containers_for(client, job_id: str) -> list:
    return client.containers.list(all=True, filters={"label": f"orch.job_id={job_id}"})


def test_a_cancelled_job_stops_and_delivers_nothing(client):
    """How the coordinator ends a job that ran out of time or was cancelled."""
    job_id = str(uuid.uuid4())
    backend = FakeBackend()

    async def scenario():
        running = asyncio.Event()

        async def on_started(pulled):
            running.set()

        spec = {"image": IMAGE, "command": ["sleep", "300"], "max_runtime_s": 300}
        task = asyncio.create_task(MarketplaceRuntime(backend, client).run(job_id, 1, spec, on_started))
        await asyncio.wait_for(running.wait(), 20)
        assert [c.status for c in containers_for(client, job_id)] == ["running"]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 20)

    asyncio.run(scenario())
    assert containers_for(client, job_id) == []
    assert backend.sealed is None and backend.output is None


def test_cancelling_while_the_container_is_created_leaves_nothing(client):
    job_id = str(uuid.uuid4())
    runtime = MarketplaceRuntime(FakeBackend(), client)
    creating = threading.Event()
    create = runtime._create

    def slow_create(*args):
        creating.set()
        time.sleep(0.5)
        return create(*args)

    runtime._create = slow_create

    async def scenario():
        spec = {"image": IMAGE, "command": ["sleep", "300"], "max_runtime_s": 300}
        task = asyncio.create_task(runtime.run(job_id, 1, spec, None))
        await asyncio.to_thread(creating.wait, 20)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 20)

    asyncio.run(scenario())
    assert containers_for(client, job_id) == []


def test_leftovers_are_removed_but_only_this_hosts(client):
    """An agent that was killed can't stop its jobs. The next one does."""
    mine, other = f"host-{uuid.uuid4()}", f"host-{uuid.uuid4()}"
    spec = {"image": IMAGE, "command": ["sleep", "300"]}
    made = []
    try:
        for host in (mine, other):
            container = MarketplaceRuntime(FakeBackend(), client, host)._create("job", 1, spec)
            made.append(container)
            container.start()
        assert MarketplaceRuntime(FakeBackend(), client, mine).remove_leftovers() == 1
        with pytest.raises(docker.errors.NotFound):
            made[0].reload()
        made[1].reload()
        assert made[1].status == "running"
    finally:
        for container in made:
            with contextlib.suppress(docker.errors.NotFound):
                container.remove(force=True)
