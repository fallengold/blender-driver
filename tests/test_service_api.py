from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from starlette.testclient import TestClient

from blender_driver.app import create_app
from blender_driver.audit import AuditStream
from blender_driver.desktop import DesktopFrame
from blender_driver.service import EnvironmentService, ImageObservation
from blender_driver.state import EnvironmentLifecycle
from blender_driver.workspace import Workspace


class Bridge:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def command(
        self, method: str, params: dict[str, Any] | None = None, *, request_id: str
    ) -> dict[str, Any]:
        self.calls.append((method, params or {}))
        if method == "execute_code":
            return {
                "executed": True,
                "scene_revision": 4,
                "recovery": {"policy": "document"},
            }
        return {"method": method, "scene_revision": 4}


class Capture:
    def screenshot(self) -> tuple[bytes, object]:
        return b"image", object()


def test_role_neutral_service_exposes_health_and_scene_without_bearer(tmp_path: Path) -> None:
    workspace = Workspace.create(tmp_path / "workspace")
    lifecycle = EnvironmentLifecycle("env-api")
    lifecycle.mark_ready()
    service = EnvironmentService(
        lifecycle=lifecycle,
        workspace=workspace,
        audit=AuditStream(
            workspace.resolve("trace/audit.jsonl"),
            environment_id="env-api",
        ),
        bridge=Bridge(),
        application_capture=Capture(),
    )

    with TestClient(create_app(service)) as client:
        assert client.get("/health").json()["state"] == "running"
        response = client.get("/scene")

    assert response.status_code == 200
    assert response.json() == {"method": "get_scene_info", "scene_revision": 4}


def test_execute_exposes_explicit_restore_behavior(tmp_path: Path) -> None:
    workspace = Workspace.create(tmp_path / "workspace")
    lifecycle = EnvironmentLifecycle("env-api")
    lifecycle.mark_ready()
    bridge = Bridge()
    service = EnvironmentService(
        lifecycle=lifecycle,
        workspace=workspace,
        audit=AuditStream(
            workspace.resolve("trace/audit.jsonl"),
            environment_id="env-api",
        ),
        bridge=bridge,
        application_capture=Capture(),
    )

    with TestClient(create_app(service)) as client:
        response = client.post(
            "/execute",
            json={"code": "print('inspect')", "restore_after_execution": True},
        )

    assert response.status_code == 200
    assert bridge.calls[-1][0] == "execute_code"
    assert bridge.calls[-1][1]["restore_after_execution"] is True


def test_stop_is_idempotent_and_requires_no_bearer_token(tmp_path: Path) -> None:
    workspace = Workspace.create(tmp_path / "workspace")
    lifecycle = EnvironmentLifecycle("env-api")
    lifecycle.mark_ready()
    service = EnvironmentService(
        lifecycle=lifecycle,
        workspace=workspace,
        audit=AuditStream(
            workspace.resolve("trace/audit.jsonl"),
            environment_id="env-api",
        ),
        bridge=Bridge(),
        application_capture=Capture(),
    )

    with TestClient(create_app(service)) as client:
        first = client.post("/stop", json={"reason": "done"})
        second = client.post("/stop", json={"reason": "done"})

    assert first.json()["state"] == "stopping"
    assert second.json()["state"] == "stopping"


def test_image_response_exposes_only_json_metadata_header() -> None:
    lifecycle = EnvironmentLifecycle("env-image")
    lifecycle.mark_ready()

    async def render(**_kwargs: object) -> ImageObservation:
        return ImageObservation(
            metadata={
                "artifact_path": "trace/artifacts/render.png",
                "scene_revision": 4,
                "render_id": "render-1",
                "frame": 1,
                "fps": 24,
                "width": 640,
                "height": 480,
            },
            data=b"png",
        )

    service = SimpleNamespace(lifecycle=lifecycle, render=render)
    with TestClient(create_app(service)) as client:  # type: ignore[arg-type]
        response = client.post("/render", json={"camera_id": "Camera"})

    assert json.loads(response.headers["X-Blender-Metadata"])["render_id"] == "render-1"
    assert not {
        "x-artifact-path",
        "x-scene-revision",
        "x-blender-render-id",
        "x-blender-frame",
        "x-blender-fps",
        "x-blender-width",
        "x-blender-height",
    }.intersection(response.headers)


def test_desktop_screenshot_exposes_only_coordinate_frame_headers() -> None:
    lifecycle = EnvironmentLifecycle("env-desktop-image")
    lifecycle.mark_ready()

    async def screenshot(**_kwargs: object) -> object:
        return SimpleNamespace(
            data=b"png",
            frame=DesktopFrame(window_id=7, width=800, height=600, root_x=0, root_y=0),
            artifact_path="trace/artifacts/desktop.png",
        )

    desktop = SimpleNamespace(screenshot=screenshot)
    service = SimpleNamespace(lifecycle=lifecycle)
    with TestClient(create_app(service, desktop)) as client:  # type: ignore[arg-type]
        response = client.get("/desktop/screenshot")

    assert response.headers["X-Frame-Width"] == "800"
    assert response.headers["X-Frame-Height"] == "600"
    assert response.headers["X-Frame-Scale"] == "1"
    assert response.headers["X-Coordinate-Origin"] == "top-left"
    assert response.headers["X-Window-Id"] == "7"
    assert "x-artifact-path" not in response.headers
