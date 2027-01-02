"""omarket-agent: shares this machine on O-Market.

Exit codes: 0 after SIGTERM/SIGINT, 1 on an unexpected error, 2 on bad configuration
or no reachable Docker, 3 when the host token is rejected, 4 when another agent took
over this machine's id. Never restart on 2, 3 or 4: it would fail the same way.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
import signal
import sys
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import docker
import httpx
from orch_worker.agent import EXIT_CONFIG, EXIT_REJECTED, Config, FatalError, run
from orch_worker.backoff import Backoff
from orch_worker.capabilities import detect

from .backend import Backend, InvalidToken
from .runtime import MarketplaceRuntime

log = logging.getLogger("omarket_agent")


def workers_url(server: str) -> str:
    """The coordinator's WebSocket, which the server routes to."""
    parts = urlsplit(server.rstrip("/"))
    scheme = "wss" if parts.scheme == "https" else "ws"
    return urlunsplit((scheme, parts.netloc, parts.path + "/v1/workers", "", ""))


def save_token(path: Path) -> int:
    """Asks for the host token and stores it where --token-file can read it."""
    try:
        token = getpass.getpass("Host token: ").strip()
    except EOFError:
        token = ""
    if not token.startswith("omh_"):
        log.error("that isn't a host token: it starts with omh_")
        return EXIT_CONFIG
    try:
        path.unlink(missing_ok=True)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400), "w") as f:
            f.write(token)
    except OSError as e:
        log.error("--save-token: %s", e)
        return EXIT_CONFIG
    return 0


async def _register(backend: Backend) -> dict:
    """Waits for the server, which may not have started yet."""
    backoff = Backoff()
    while True:
        try:
            return await backend.register()
        except (httpx.TransportError, httpx.HTTPStatusError) as e:
            delay = backoff.next()
            log.warning("server unavailable (%s); retrying in %.1fs", e, delay)
            await asyncio.sleep(delay)


async def _run(args: argparse.Namespace, token: str, client: docker.DockerClient) -> None:
    task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, task.cancel)
    backend = Backend(args.server, token)
    try:
        identity = await _register(backend)
        # CPU only for now (docs/DESIGN.md D10), and only ever the docker runtime.
        capabilities = detect({"accelerator": "cpu", "runtimes": ["docker"]})
        log.info("sharing this machine as %s, %d job(s) at a time", identity["node_id"], args.slots)
        config = Config(url=workers_url(args.server), token=identity["cluster_token"],
                        node_id=identity["node_id"], slots=args.slots, capabilities=capabilities)
        runtime = MarketplaceRuntime(backend, client, identity["node_id"])
        await asyncio.to_thread(runtime.remove_leftovers)
        await run(config, runtime=runtime)
    except asyncio.CancelledError:
        log.info("signal received; disconnected")
    finally:
        await backend.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="omarket-agent",
        description="Shares this machine on O-Market. The host token comes from OMARKET_TOKEN "
                    "or --token-file, never from a flag.")
    parser.add_argument("--server", help="the O-Market site's URL")
    parser.add_argument("--slots", type=int, default=1, help="concurrent jobs (default: 1)")
    parser.add_argument("--token-file", help="file containing the host token")
    parser.add_argument("--save-token", metavar="FILE", type=Path,
                        help="ask for the host token, save it to FILE and exit")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if args.save_token:
        return save_token(args.save_token)
    if not args.server:
        parser.error("--server is required")

    try:
        token = (Path(args.token_file).read_text().strip() if args.token_file
                 else os.environ.get("OMARKET_TOKEN", ""))
    except OSError as e:
        log.error("--token-file: %s", e)
        return EXIT_CONFIG
    if not token:
        log.error("no host token: set OMARKET_TOKEN or pass --token-file")
        return EXIT_CONFIG
    if args.slots < 1:
        log.error("--slots must be at least 1")
        return EXIT_CONFIG
    try:
        client = docker.from_env()
    except docker.errors.DockerException as e:
        log.error("cannot reach Docker, which every job runs in: %s", e)
        return EXIT_CONFIG

    try:
        asyncio.run(_run(args, token, client))
    except InvalidToken:
        log.error("the server rejected this host token")
        return EXIT_REJECTED
    except FatalError as e:
        log.error("%s; exiting", e)
        return e.exit_code
    return 0


if __name__ == "__main__":
    sys.exit(main())
