from __future__ import annotations

import json
from typing import Any, Callable

import httpx
import pytest

from blender_driver.bridge import RuntimeBridgeClient, RuntimeBridgeError, RuntimeUnavailable

REAL_ASYNC_CLIENT = httpx.AsyncClient


class AsyncClientFactory:
    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self.transport = httpx.MockTransport(handler)
        self.kwargs: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> httpx.AsyncClient:
        self.kwargs.append(kwargs)
        return REAL_ASYNC_CLIENT(transport=self.transport, timeout=kwargs.get("timeout"))


@pytest.mark.asyncio
async def test_health_uses_loopback_client_without_host_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "http://127.0.0.1:9123/health"
        return httpx.Response(200, json={"status": "ok"})

    factory = AsyncClientFactory(handler)
    monkeypatch.setattr("blender_driver.bridge.httpx.AsyncClient", factory)

    result = await RuntimeBridgeClient("http://127.0.0.1:9123").health()

    assert result == {"status": "ok"}
    assert factory.kwargs[0]["trust_env"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler",
    [
        lambda request: httpx.Response(503, json={"error": "down"}),
        lambda request: httpx.Response(200, content=b"not-json"),
        lambda request: (_ for _ in ()).throw(httpx.ConnectError("refused", request=request)),
    ],
)
async def test_health_failures_are_runtime_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
) -> None:
    monkeypatch.setattr(
        "blender_driver.bridge.httpx.AsyncClient", AsyncClientFactory(handler)
    )

    with pytest.raises(RuntimeUnavailable, match="health failed"):
        await RuntimeBridgeClient("http://127.0.0.1:9123").health()


@pytest.mark.asyncio
async def test_command_sends_structured_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "http://127.0.0.1:9123/command"
        assert "Authorization" not in request.headers
        assert json.loads(request.content) == {
            "id": "req-1",
            "method": "probe",
            "params": {"x": 0.5},
        }
        return httpx.Response(200, json={"ok": True, "result": {"hit": True}})

    factory = AsyncClientFactory(handler)
    monkeypatch.setattr("blender_driver.bridge.httpx.AsyncClient", factory)

    result = await RuntimeBridgeClient(
        "http://127.0.0.1:9123", command_timeout=17.0
    ).command("probe", {"x": 0.5}, request_id="req-1")

    assert result == {"hit": True}
    assert factory.kwargs[0]["trust_env"] is False
    assert factory.kwargs[0]["timeout"].read == 17.0
    assert factory.kwargs[0]["timeout"].connect == 5.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "error_type", "message"),
    [
        (
            lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("slow", request=request)),
            RuntimeUnavailable,
            "timed out: execute_code",
        ),
        (
            lambda request: (_ for _ in ()).throw(httpx.ConnectError("gone", request=request)),
            RuntimeUnavailable,
            "unavailable",
        ),
        (
            lambda request: httpx.Response(200, content=b"not-json"),
            RuntimeUnavailable,
            "invalid JSON",
        ),
        (
            lambda request: httpx.Response(500, json={"error": "runtime wedged"}),
            RuntimeUnavailable,
            "runtime wedged",
        ),
        (
            lambda request: httpx.Response(
                422,
                json={
                    "error": "Traceback (most recent call last):\n  internal frame\nValueError: bad bpy"
                },
            ),
            RuntimeBridgeError,
            "bad bpy",
        ),
        (
            lambda request: httpx.Response(200, json={"ok": False, "error": "rejected"}),
            RuntimeBridgeError,
            "rejected",
        ),
        (
            lambda request: httpx.Response(200, json={"ok": True, "result": []}),
            RuntimeBridgeError,
            "result must be an object",
        ),
    ],
)
async def test_command_error_classification(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
    error_type: type[Exception],
    message: str,
) -> None:
    monkeypatch.setattr(
        "blender_driver.bridge.httpx.AsyncClient", AsyncClientFactory(handler)
    )

    with pytest.raises(error_type, match=message):
        await RuntimeBridgeClient("http://127.0.0.1:9123").command(
            "execute_code", request_id="req-error"
        )
