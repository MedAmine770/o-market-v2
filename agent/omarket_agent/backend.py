"""The backend's /agent API. Requests that can fail for a moment are retried."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable

import httpx

log = logging.getLogger("omarket_agent")

RETRIES = 5
RETRY_DELAY_S = 1.0
RETRYABLE_STATUS = {502, 503, 504}


class Rejected(Exception):
    """The backend refused for good, for example because this attempt isn't current."""


class InvalidToken(Exception):
    pass


class Backend:
    def __init__(self, server: str, token: str):
        self._client = httpx.AsyncClient(base_url=server.rstrip("/"), timeout=60,
                                         headers={"Authorization": f"Bearer {token}"})

    async def close(self) -> None:
        await self._client.aclose()

    async def register(self) -> dict:
        response = await self._client.post("/agent/register")
        if response.status_code == 401:
            raise InvalidToken
        response.raise_for_status()
        return response.json()

    async def append_logs(self, job_id: str, attempt: int, offset: int, data: bytes) -> int:
        """Returns the size now stored. A gap is answered with the size to resume from."""
        response = await self._request(
            lambda: self._client.post(f"/agent/jobs/{job_id}/attempts/{attempt}/logs",
                                      params={"offset": offset}, content=data),
            allow={409})
        if response.status_code == 409:
            detail = response.json().get("detail")
            if isinstance(detail, dict) and "size" in detail:
                return detail["size"]
            raise Rejected(str(detail))
        return response.json()["size"]

    async def put_output(self, job_id: str, attempt: int,
                         chunks: Callable[[], AsyncIterator[bytes]]) -> None:
        await self._request(lambda: self._client.put(
            f"/agent/jobs/{job_id}/attempts/{attempt}/output", content=chunks()))

    async def seal(self, job_id: str, attempt: int, logs_truncated: bool) -> None:
        await self._request(lambda: self._client.post(
            f"/agent/jobs/{job_id}/attempts/{attempt}/seal",
            json={"logs_truncated": logs_truncated}))

    async def _request(self, send, allow: frozenset[int] | set[int] = frozenset()) -> httpx.Response:
        for attempt in range(RETRIES):
            try:
                response = await send()
            except httpx.TransportError as e:
                failure = str(e) or type(e).__name__
            else:
                if response.status_code not in RETRYABLE_STATUS:
                    if response.is_success or response.status_code in allow:
                        return response
                    raise Rejected(f"{response.status_code}: {response.text[:200]}")
                failure = f"status {response.status_code}"
            log.warning("backend request failed (%s), try %d of %d", failure, attempt + 1, RETRIES)
            await asyncio.sleep(RETRY_DELAY_S)
        raise Rejected(f"gave up after {RETRIES} tries: {failure}")
