from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx


class RuntimeBridgeError(RuntimeError):
    pass


class RuntimeUnavailable(RuntimeBridgeError):
    pass


@dataclass
class RuntimeBridgeClient:
    base_url: str
    command_timeout: float = 900.0

    async def health(self) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
                response = await client.get(f"{self.base_url}/health")
                response.raise_for_status()
                return response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise RuntimeUnavailable(f"Runtime Bridge health failed: {error}") from error

    async def command(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        request_id: str,
    ) -> dict[str, Any]:
        payload = {"id": request_id, "method": method, "params": params or {}}
        try:
            timeout = httpx.Timeout(self.command_timeout, connect=5.0)
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
                response = await client.post(f"{self.base_url}/command", json=payload)
        except httpx.TimeoutException as error:
            raise RuntimeUnavailable(f"Runtime Bridge command timed out: {method}") from error
        except httpx.HTTPError as error:
            raise RuntimeUnavailable(f"Runtime Bridge unavailable: {error}") from error
        try:
            body = response.json()
        except ValueError as error:
            raise RuntimeUnavailable("Runtime Bridge returned invalid JSON") from error
        if response.status_code >= 500:
            raise RuntimeUnavailable(body.get("error", f"Runtime Bridge HTTP {response.status_code}"))
        if response.status_code >= 400:
            error = body.get("error", f"Runtime Bridge HTTP {response.status_code}")
            raise RuntimeBridgeError(_runtime_error_summary(error))
        if not body.get("ok"):
            raise RuntimeBridgeError(body.get("error", "Runtime command failed"))
        result = body.get("result")
        if not isinstance(result, dict):
            raise RuntimeBridgeError("Runtime Bridge result must be an object")
        return result


def _runtime_error_summary(value: Any) -> str:
    lines = [line.strip() for line in str(value).splitlines() if line.strip()]
    return lines[-1][:1000] if lines else "Runtime command failed"
