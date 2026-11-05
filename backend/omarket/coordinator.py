"""The coordinator's REST API, on its private admin port."""

from __future__ import annotations

import httpx


class CoordinatorClient:
    def __init__(self, base_url: str, timeout_s: float = 2):
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout_s)

    async def close(self) -> None:
        await self._client.aclose()

    async def healthy(self) -> bool:
        try:
            return (await self._client.get("/healthz")).status_code == 200
        except httpx.HTTPError:
            return False

    async def submit(self, spec: dict) -> dict:
        """Safe to repeat: spec's idempotency_key returns the original job."""
        response = await self._client.post("/v1/jobs", json=spec)
        response.raise_for_status()
        return response.json()

    async def get(self, job_id: str) -> dict | None:
        response = await self._client.get(f"/v1/jobs/{job_id}")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    async def cancel(self, job_id: str) -> None:
        response = await self._client.post(f"/v1/jobs/{job_id}/cancel")
        if response.status_code not in (200, 404, 409):  # 409: it already finished
            response.raise_for_status()

    async def nodes(self) -> list[dict]:
        response = await self._client.get("/v1/nodes")
        response.raise_for_status()
        return response.json()["nodes"]
