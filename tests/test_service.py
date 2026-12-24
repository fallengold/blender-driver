from __future__ import annotations

import asyncio
import io
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from blender_driver.audit import AuditStream
from blender_driver.bridge import RuntimeBridgeError, RuntimeUnavailable
from blender_driver.service import (
    AnimationRenderBusy,
    EnvironmentService,
)
from blender_driver.state import (
    EnvironmentLifecycle,
    EnvironmentState,
)
from blender_driver.workspace import Workspace


class FakeBridge:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], str]] = []
        self.failure: Exception | None = None
        self.result_override: dict[str, Any] | None = None

    async def command(
        self, method: str, params: dict[str, Any] | None = None, *, request_id: str
    ) -> dict[str, Any]:
        params = params or {}
        self.calls.append((method, params, request_id))
        if self.failure:
            raise self.failure
        if self.result_override is not None:
            return self.result_override
        if method in {"render", "render_animation_frame", "capture_screenshot"}:
            Path(params["filepath"]).write_bytes(b"fake-png")
        if method == "render":
            return {
                "render_id": "render-1",
                "scene_revision": 2,
                "frame": 42,
                "fps": 24.0,
                "resolution": [10, 8],
            }
        if method == "render_animation_frame":
            return {
                "success": True,
                "scene_revision": 2,
                "frame": params["frame"],
                "fps": 24.0,
                "resolution": [10, 8],
                "camera_id": params["camera_id"],
            }
        if method == "begin_animation_render":
            return {
                "scene_revision": 2,
                "original_frame": 42,
                "fps": 24.0,
                "resolution": [10, 8],
            }
        if method == "end_animation_render":
            return {"restored": True, "frame": 42, "scene_revision": 2}
        return {"scene_revision": 2, "method": method}


def image_bytes(
    color: tuple[int, int, int] = (20, 80, 140),
    *,
    accent: tuple[int, int, int] | None = (21, 80, 140),
) -> bytes:
    output = io.BytesIO()
    image = Image.new("RGB", (200, 100), color)
    if accent is not None:
        image.putpixel((199, 99), accent)
    image.save(output, format="PNG")
    return output.getvalue()


class FakeApplicationCapture:
    def __init__(self) -> None:
        self.data = image_bytes()
        self.failure: Exception | None = None

    def screenshot(self):
        if self.failure:
            raise self.failure
        return self.data, object()


@pytest.fixture
def service(tmp_path: Path) -> tuple[EnvironmentService, FakeBridge]:
    workspace = Workspace.create(tmp_path / "workspace")
    lifecycle = EnvironmentLifecycle("env-1")
    lifecycle.mark_ready()
    audit = AuditStream(
        workspace.resolve("trace/audit.jsonl"), environment_id="env-1"
    )
    bridge = FakeBridge()
    return (
        EnvironmentService(
            lifecycle=lifecycle,
            workspace=workspace,
            audit=audit,
            bridge=bridge,
            application_capture=FakeApplicationCapture(),
        ),
        bridge,
    )


@pytest.mark.asyncio
async def test_execute_file_is_transmitted_and_audited(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, bridge = service
    script = subject.workspace.resolve("work/model.py")
    script.write_text("print('hello')\n", encoding="utf-8")

    result = await subject.execute_blender_code(
        file_path="work/model.py",
        namespace_id="modeling",
        request_id="req-1",
    )

    assert result["scene_revision"] == 2
    method, params, request_id = bridge.calls[0]
    assert (method, request_id) == ("execute_code", "req-1")
    assert params["code"] == "print('hello')\n"
    assert params["filename"] == str(script)
    assert params["namespace_id"] == "modeling"
    trace_files = list(subject.workspace.resolve("trace/code").glob("*.py"))
    assert len(trace_files) == 1
    trace_copy = trace_files[0]
    assert trace_copy.read_text(encoding="utf-8") == "print('hello')\n"
    assert params["filename"] != str(trace_copy)
    audit = subject.workspace.resolve("trace/audit.jsonl").read_text(encoding="utf-8")
    assert '"source_path":"work/model.py"' in audit
    assert '"namespace_id":"modeling"' in audit
    assert "print('hello')" not in audit


@pytest.mark.asyncio
async def test_producer_read_only_declaration_cannot_bypass_transaction(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, bridge = service
    bridge.result_override = {
        "executed": True,
        "scene_revision": 1,
        "scene_effect": "restored",
        "recovery": {
            "policy": "document",
            "checkpoint_bytes": 1024,
            "save_ms": 2.0,
            "restore_ms": 3.0,
            "cleanup_pending": False,
            "active_file_is_checkpoint": True,
        },
    }

    result = await subject.execute_blender_code(
        code="print('inspection')",
        restore_after_execution=True,
        request_id="req-producer-inspection",
    )

    _method, params, _request_id = bridge.calls[0]
    assert params["mutates_scene"] is True
    assert params["restore_after_execution"] is True
    assert result["scene_revision"] == 1
    assert result["scene_effect"] == "restored"
    started = json.loads(subject.workspace.resolve("trace/audit.jsonl").read_text().splitlines()[0])
    assert started["effective_mutates_scene"] is True
    assert started["restore_after_execution"] is True


@pytest.mark.asyncio
async def test_producer_restored_execution_rejects_persistent_namespace(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, bridge = service

    with pytest.raises(ValueError, match="Restored execution does not support namespace_id"):
        await subject.execute_blender_code(
            code="print('inspection')",
            restore_after_execution=True,
            namespace_id="inspection",
        )

    assert bridge.calls == []


@pytest.mark.asyncio
async def test_execute_recovery_result_is_audited(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, bridge = service
    bridge.result_override = {
        "executed": False,
        "exception_type": "ValueError",
        "scene_revision": 4,
        "scene_effect": "rolled_back",
        "recovery": {
            "policy": "document",
            "checkpoint_bytes": 1024,
            "save_ms": 2.5,
            "restore_ms": 3.5,
            "cleanup_pending": False,
            "active_file_is_checkpoint": True,
            "namespaces_reset": 2,
        },
        "namespace": {
            "id": "modeling",
            "revision": 0,
            "generation": 1,
            "effect": "reset",
        },
    }

    await subject.execute_blender_code(code="raise ValueError()")

    record = json.loads(subject.workspace.resolve("trace/audit.jsonl").read_text().splitlines()[-1])
    assert record["event"] == "tool.failed"
    assert record["failure_kind"] == "executed_code"
    assert record["scene_effect"] == "rolled_back"
    assert record["recovery_policy"] == "document"
    assert record["checkpoint_bytes"] == 1024
    assert record["checkpoint_save_ms"] == 2.5
    assert record["checkpoint_restore_ms"] == 3.5
    assert record["checkpoint_cleanup_pending"] is False
    assert record["active_file_is_checkpoint"] is True
    assert record["namespaces_reset"] == 2
    assert record["namespace_id"] == "modeling"
    assert record["namespace_revision"] == 0
    assert record["namespace_generation"] == 1
    assert record["namespace_effect"] == "reset"


@pytest.mark.asyncio
async def test_successful_execute_recovery_result_is_audited(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, bridge = service
    bridge.result_override = {
        "executed": True,
        "scene_revision": 5,
        "scene_effect": "committed",
        "recovery": {
            "policy": "document",
            "checkpoint_bytes": 2048,
            "save_ms": 4.5,
            "restore_ms": None,
            "cleanup_pending": False,
            "active_file_is_checkpoint": False,
        },
        "namespace": {
            "id": "modeling",
            "revision": 3,
            "generation": 1,
            "effect": "committed",
        },
    }

    await subject.execute_blender_code(
        code="bpy.ops.mesh.primitive_cube_add()",
        namespace_id="modeling",
    )

    record = json.loads(subject.workspace.resolve("trace/audit.jsonl").read_text().splitlines()[-1])
    assert record["event"] == "tool.completed"
    assert record["scene_effect"] == "committed"
    assert record["recovery_policy"] == "document"
    assert record["checkpoint_bytes"] == 2048
    assert record["checkpoint_save_ms"] == 4.5
    assert record["checkpoint_restore_ms"] is None
    assert record["checkpoint_cleanup_pending"] is False
    assert record["active_file_is_checkpoint"] is False
    assert record["namespace_id"] == "modeling"
    assert record["namespace_revision"] == 3
    assert record["namespace_generation"] == 1
    assert record["namespace_effect"] == "committed"


@pytest.mark.asyncio
async def test_execute_calls_are_serialized_for_one_namespace(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, bridge = service
    active = 0
    max_active = 0
    revision = 0

    async def serialized_command(
        method: str, params: dict[str, Any] | None = None, *, request_id: str
    ) -> dict[str, Any]:
        nonlocal active, max_active, revision
        assert method == "execute_code"
        assert params and params["namespace_id"] == "modeling"
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.01)
        revision += 1
        active -= 1
        return {
            "executed": True,
            "scene_revision": revision,
            "scene_effect": "none",
            "namespace": {
                "id": "modeling",
                "revision": revision,
                "generation": 0,
                "effect": "committed",
            },
        }

    bridge.command = serialized_command  # type: ignore[method-assign]
    first, second = await asyncio.gather(
        subject.execute_blender_code(
            code="print('first')",
            namespace_id="modeling",
        ),
        subject.execute_blender_code(
            code="print('second')",
            namespace_id="modeling",
        ),
    )

    assert max_active == 1
    assert [first["namespace"]["revision"], second["namespace"]["revision"]] == [1, 2]


@pytest.mark.asyncio
async def test_execute_requires_exactly_one_source(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, _ = service
    with pytest.raises(ValueError, match="exactly one"):
        await subject.execute_blender_code()
    with pytest.raises(ValueError, match="exactly one"):
        await subject.execute_blender_code(
            code="pass", file_path="work/model.py"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("namespace_id", ["", "bad/id", "a" * 65, 7])
async def test_execute_rejects_invalid_namespace_id_before_bridge_call(
    service: tuple[EnvironmentService, FakeBridge], namespace_id: object
) -> None:
    subject, bridge = service

    with pytest.raises(ValueError, match="namespace_id must match"):
        await subject.execute_blender_code(
            code="pass",
            namespace_id=namespace_id,  # type: ignore[arg-type]
        )

    assert bridge.calls == []


@pytest.mark.asyncio
async def test_render_returns_persisted_artifact(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, _ = service
    observation = await subject.render(camera_id="Camera")
    assert observation.data == b"fake-png"
    assert observation.metadata["render_id"] == "render-1"
    assert observation.metadata["frame"] == 42

    records = [json.loads(line) for line in subject.audit.path.read_text().splitlines()]
    completed = next(record for record in records if record["event"] == "tool.completed")
    assert completed["frame"] == 42
    assert completed["fps"] == 24.0


@pytest.mark.asyncio
@pytest.mark.parametrize("format", ["png", "jpeg"])
async def test_render_encoding_and_http_response(service, format: str) -> None:
    from starlette.testclient import TestClient

    from blender_driver.app import create_app

    subject, bridge = service

    async def render_image(method, params, *, request_id):
        assert method == "render"
        assert params["format"] == format
        assert Path(params["filepath"]).suffix == (".jpg" if format == "jpeg" else ".png")
        Image.new("RGB", (32, 24), "red").save(params["filepath"], format=format.upper())
        return {"format": format, "render_id": "render-encoded"}

    bridge.command = render_image
    with TestClient(create_app(subject)) as client:
        body = {"camera_id": "Camera"}
        if format == "jpeg":
            body["format"] = format
        response = client.post("/render", json=body)
    assert response.status_code == 200
    assert response.headers["content-type"] == f"image/{format}"
    metadata = json.loads(response.headers["X-Blender-Metadata"])
    assert metadata["format"] == format
    persisted = subject.workspace.resolve(metadata["artifact_path"]).read_bytes()
    assert response.content == persisted
    with Image.open(io.BytesIO(response.content)) as image:
        assert image.format == format.upper()
        assert image.size == (32, 24)


@pytest.mark.asyncio
async def test_render_rejects_invalid_format(service) -> None:
    from starlette.testclient import TestClient

    from blender_driver.app import create_app

    subject, bridge = service
    with TestClient(create_app(subject)) as client:
        response = client.post("/render", json={"camera_id": "Camera", "format": "webp"})
    assert response.status_code == 400
    with pytest.raises(ValueError, match="format must be"):
        await subject.render(camera_id="Camera", format="webp")
    assert not bridge.calls


@pytest.mark.asyncio
async def test_render_animation_completes_frame_sequence_and_manifest(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, bridge = service

    started = await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=4,
        end_frame=6,
        request_id="req-animation",
    )
    assert started["state"] == "queued"
    assert started["total_frames"] == 3
    await subject._animation_task  # type: ignore[misc]

    status = await subject.render_animation(
        operation="status",
        job_id=started["job_id"],
    )
    assert status["state"] == "completed"
    assert status["completed_frames"] == 3
    assert status["progress"] == 1.0
    assert status["scene_revision"] == 2
    assert status["fps"] == 24.0
    inventory = [
        json.loads(line)
        for line in subject.workspace.resolve(status["inventory_path"]).read_text().splitlines()
    ]
    assert [frame["timeline_frame"] for frame in inventory] == [4, 5, 6]
    assert [frame["sequence_index"] for frame in inventory] == [1, 2, 3]
    for frame in inventory:
        artifact = subject.workspace.resolve(frame["path"])
        assert artifact.read_bytes() == b"fake-png"
    animation_calls = [call for call in bridge.calls if call[0] == "render_animation_frame"]
    assert [call[1]["frame"] for call in animation_calls] == [4, 5, 6]
    assert all(call[1]["format"] == "png" for call in animation_calls)
    records = [json.loads(line) for line in subject.audit.path.read_text().splitlines()]
    terminal = next(record for record in records if record["event"] == "animation_render.completed")
    assert terminal["output_bytes"] == len(b"fake-png") * 3


@pytest.mark.asyncio
async def test_render_animation_cancel_is_cooperative_at_frame_boundary(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, _ = service
    entered = asyncio.Event()
    release = asyncio.Event()

    class BlockingBridge(FakeBridge):
        async def command(
            self, method: str, params: dict[str, Any] | None = None, *, request_id: str
        ) -> dict[str, Any]:
            if method == "render_animation_frame":
                entered.set()
                await release.wait()
            return await super().command(method, params, request_id=request_id)

    subject.bridge = BlockingBridge()
    started = await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=1,
        end_frame=3,
    )
    await entered.wait()

    cancelled = await subject.render_animation(
        operation="cancel",
        job_id=started["job_id"],
    )
    assert cancelled["state"] == "running"
    assert cancelled["cancel_requested"] is True
    release.set()
    await subject._animation_task  # type: ignore[misc]

    status = await subject.render_animation(operation="status")
    assert status["state"] == "cancelled"
    assert status["completed_frames"] == 1
    assert status["current_frame"] is None
    assert subject.lifecycle.state is EnvironmentState.RUNNING


@pytest.mark.asyncio
async def test_render_animation_rejects_invalid_requests_and_parallel_job(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, bridge = service
    invalid = [
        {"operation": "bad"},
        {"operation": "start", "camera_id": "Camera", "start_frame": 1},
        {
            "operation": "start",
            "camera_id": "Camera",
            "start_frame": 2,
            "end_frame": 1,
        },
        {
            "operation": "start",
            "camera_id": "Camera",
            "start_frame": 1,
            "end_frame": 10_001,
        },
    ]
    for arguments in invalid:
        with pytest.raises(ValueError):
            await subject.render_animation(**arguments)  # type: ignore[arg-type]
    assert bridge.calls == []

    await subject.command_lock.acquire()
    started = await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=1,
        end_frame=2,
    )
    await asyncio.sleep(0)
    with pytest.raises(AnimationRenderBusy, match="already active"):
        await subject.render_animation(
            operation="start",
            camera_id="Camera",
            start_frame=1,
            end_frame=2,
        )
    with pytest.raises(AnimationRenderBusy, match="use render_animation status or cancel"):
        await subject.get_scene_info()
    with pytest.raises(ValueError, match="unknown animation render job"):
        await subject.render_animation(
            operation="status", job_id="animation_missing"
        )
    await subject.render_animation(operation="cancel", job_id=started["job_id"])
    subject.command_lock.release()
    await subject._animation_task  # type: ignore[misc]


@pytest.mark.asyncio
async def test_render_animation_cancel_requires_job_id(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, _ = service
    await subject.command_lock.acquire()
    started = await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=1,
        end_frame=2,
    )

    with pytest.raises(ValueError, match="job_id is required"):
        await subject.render_animation(operation="cancel")

    await subject.render_animation(operation="cancel", job_id=started["job_id"])
    subject.command_lock.release()
    await subject._animation_task  # type: ignore[misc]


@pytest.mark.asyncio
async def test_animation_budget_rejects_oversized_resolution_before_first_frame(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, _ = service

    class OversizedBridge(FakeBridge):
        async def command(
            self, method: str, params: dict[str, Any] | None = None, *, request_id: str
        ) -> dict[str, Any]:
            result = await super().command(method, params, request_id=request_id)
            if method == "begin_animation_render":
                result["resolution"] = [8193, 8192]
            return result

    bridge = OversizedBridge()
    subject.bridge = bridge
    await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=1,
        end_frame=2,
    )
    await subject._animation_task  # type: ignore[misc]

    status = await subject.render_animation(operation="status")
    assert status["state"] == "failed"
    assert "pixel limit" in status["error"]
    assert not any(call[0] == "render_animation_frame" for call in bridge.calls)
    assert any(call[0] == "end_animation_render" for call in bridge.calls)
    assert subject.lifecycle.state is EnvironmentState.RUNNING


@pytest.mark.asyncio
async def test_animation_rejects_frame_evaluated_resolution_above_pixel_limit(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, _ = service

    class DynamicResolutionBridge(FakeBridge):
        async def command(
            self, method: str, params: dict[str, Any] | None = None, *, request_id: str
        ) -> dict[str, Any]:
            result = await super().command(method, params, request_id=request_id)
            if method == "render_animation_frame":
                result["resolution"] = [9000, 9000]
            return result

    bridge = DynamicResolutionBridge()
    subject.bridge = bridge
    await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=1,
        end_frame=2,
    )
    await subject._animation_task  # type: ignore[misc]

    status = await subject.render_animation(operation="status")
    assert status["state"] == "failed"
    assert "pixel limit" in status["error"]
    assert status["completed_frames"] == 0
    assert subject.workspace.resolve(status["inventory_path"]).read_bytes() == b""
    assert not list(subject.workspace.resolve(f"{status['output_path']}/frames").iterdir())
    assert [call[0] for call in bridge.calls].count("end_animation_render") == 1
    assert subject.lifecycle.state is EnvironmentState.RUNNING


@pytest.mark.asyncio
async def test_animation_dynamic_resolution_cannot_exceed_total_estimate(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, _ = service

    class MaximumResolutionBridge(FakeBridge):
        async def command(
            self, method: str, params: dict[str, Any] | None = None, *, request_id: str
        ) -> dict[str, Any]:
            result = await super().command(method, params, request_id=request_id)
            if method == "render_animation_frame":
                result["resolution"] = [8192, 8192]
            return result

    bridge = MaximumResolutionBridge()
    subject.bridge = bridge
    await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=1,
        end_frame=257,
    )
    await subject._animation_task  # type: ignore[misc]

    status = await subject.render_animation(operation="status")
    assert status["state"] == "failed"
    assert status["frame_pixel_limit"] < 8192 * 8192
    assert "pixel limit" in status["error"]
    frame_calls = [call for call in bridge.calls if call[0] == "render_animation_frame"]
    assert len(frame_calls) == 1
    assert frame_calls[0][1]["max_pixels"] == status["frame_pixel_limit"]
    assert status["completed_frames"] == 0


@pytest.mark.asyncio
async def test_terminate_before_animation_worker_starts_cancels_job(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, bridge = service
    await subject.command_lock.acquire()
    await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=1,
        end_frame=2,
    )
    subject.stop(reason="test")
    subject.command_lock.release()
    await subject._animation_task  # type: ignore[misc]

    assert subject._animation_job is not None
    assert subject._animation_job.state == "cancelled"
    assert not any(call[0] == "begin_animation_render" for call in bridge.calls)


@pytest.mark.asyncio
async def test_animation_command_error_fails_job_but_keeps_environment(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, _ = service

    class FailingFrameBridge(FakeBridge):
        async def command(
            self, method: str, params: dict[str, Any] | None = None, *, request_id: str
        ) -> dict[str, Any]:
            if method == "render_animation_frame":
                raise RuntimeBridgeError("camera vanished")
            return await super().command(method, params, request_id=request_id)

    subject.bridge = FailingFrameBridge()
    await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=1,
        end_frame=2,
    )
    await subject._animation_task  # type: ignore[misc]

    status = await subject.render_animation(operation="status")
    assert status["state"] == "failed"
    assert status["error"] == "camera vanished"
    assert status["current_frame"] is None
    assert subject.lifecycle.state is EnvironmentState.RUNNING
    await subject.get_scene_info()


@pytest.mark.asyncio
async def test_empty_animation_frame_fails_job_but_keeps_environment(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, _ = service

    class EmptyFrameBridge(FakeBridge):
        async def command(
            self, method: str, params: dict[str, Any] | None = None, *, request_id: str
        ) -> dict[str, Any]:
            result = await super().command(method, params, request_id=request_id)
            if method == "render_animation_frame":
                assert params is not None
                Path(params["filepath"]).write_bytes(b"")
            return result

    subject.bridge = EmptyFrameBridge()
    await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=1,
        end_frame=1,
    )
    await subject._animation_task  # type: ignore[misc]

    status = await subject.render_animation(operation="status")
    assert status["state"] == "failed"
    assert "empty animation frame" in status["error"]
    assert subject.lifecycle.state is EnvironmentState.RUNNING


@pytest.mark.asyncio
async def test_initial_animation_manifest_failure_does_not_publish_job(
    service: tuple[EnvironmentService, FakeBridge], monkeypatch: pytest.MonkeyPatch
) -> None:
    subject, bridge = service

    def fail_manifest(job: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(subject, "_write_animation_manifest", fail_manifest)
    with pytest.raises(OSError, match="disk full"):
        await subject.render_animation(
            operation="start",
            camera_id="Camera",
            start_frame=1,
            end_frame=1,
        )

    assert subject._animation_job is None
    assert subject._animation_task is None
    assert bridge.calls == []
    animation_root = subject.workspace.resolve("output/animation")
    assert not animation_root.exists() or not list(animation_root.iterdir())


@pytest.mark.asyncio
async def test_terminal_animation_manifest_failure_fails_environment_without_task_leak(
    service: tuple[EnvironmentService, FakeBridge], monkeypatch: pytest.MonkeyPatch
) -> None:
    subject, _ = service
    original = subject._write_animation_manifest
    failed_once = False

    def fail_terminal(job: object, *, state_override: str | None = None) -> None:
        nonlocal failed_once
        if state_override == "completed" and not failed_once:
            failed_once = True
            raise OSError("disk full at terminal manifest")
        original(job, state_override=state_override)  # type: ignore[arg-type]

    monkeypatch.setattr(subject, "_write_animation_manifest", fail_terminal)
    await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=1,
        end_frame=1,
    )
    await subject._animation_task  # type: ignore[misc]

    assert subject._animation_task is not None and subject._animation_task.exception() is None
    assert subject._animation_job is not None
    assert subject._animation_job.state == "failed"
    assert "terminal manifest" in (subject._animation_job.error or "")
    assert subject.lifecycle.state is EnvironmentState.FAILED
    assert subject.termination_requested.is_set()
    manifest_path = subject.workspace.resolve(subject._animation_job.manifest_path)
    manifest = json.loads(manifest_path.read_text())
    assert manifest["state"] == "failed"


@pytest.mark.asyncio
async def test_terminal_animation_audit_failure_fails_environment_and_manifest(
    service: tuple[EnvironmentService, FakeBridge], monkeypatch: pytest.MonkeyPatch
) -> None:
    subject, _ = service
    original = subject.audit.write

    def fail_terminal(event: str, **fields: Any) -> str:
        if event == "animation_render.completed":
            raise OSError("audit sink unavailable")
        return original(event, **fields)

    monkeypatch.setattr(subject.audit, "write", fail_terminal)
    await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=1,
        end_frame=1,
    )
    await subject._animation_task  # type: ignore[misc]

    assert subject._animation_job is not None
    assert subject._animation_job.state == "failed"
    assert "audit sink unavailable" in (subject._animation_job.error or "")
    manifest = json.loads(
        subject.workspace.resolve(subject._animation_job.manifest_path).read_text()
    )
    assert manifest["state"] == "failed"
    assert subject.lifecycle.state is EnvironmentState.FAILED


@pytest.mark.asyncio
async def test_animation_stays_active_until_terminal_persistence_finishes(
    service: tuple[EnvironmentService, FakeBridge], monkeypatch: pytest.MonkeyPatch
) -> None:
    subject, _ = service
    original = subject._write_animation_manifest
    entered = threading.Event()
    release = threading.Event()

    def block_terminal(job: object, *, state_override: str | None = None) -> None:
        if state_override == "completed":
            entered.set()
            assert release.wait(timeout=5)
        original(job, state_override=state_override)  # type: ignore[arg-type]

    monkeypatch.setattr(subject, "_write_animation_manifest", block_terminal)
    started = await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=1,
        end_frame=1,
    )
    assert await asyncio.to_thread(entered.wait, 5)

    status = await subject.render_animation(
        operation="status", job_id=started["job_id"]
    )
    assert status["state"] == "finalizing"
    with pytest.raises(AnimationRenderBusy, match="already active"):
        await subject.render_animation(
            operation="start",
            camera_id="Camera",
            start_frame=1,
            end_frame=1,
        )
    release.set()
    assert subject._animation_task is not None
    await subject._animation_task
    assert subject._animation_job is not None
    assert subject._animation_job.state == "completed"


@pytest.mark.asyncio
async def test_animation_shutdown_cannot_cancel_terminal_persistence(
    service: tuple[EnvironmentService, FakeBridge], monkeypatch: pytest.MonkeyPatch
) -> None:
    subject, _ = service
    original = subject._write_animation_manifest
    entered = threading.Event()
    release = threading.Event()

    def block_terminal(job: object, *, state_override: str | None = None) -> None:
        if state_override == "completed":
            entered.set()
            assert release.wait(timeout=5)
        original(job, state_override=state_override)  # type: ignore[arg-type]

    monkeypatch.setattr(subject, "_write_animation_manifest", block_terminal)
    await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=1,
        end_frame=1,
    )
    assert await asyncio.to_thread(entered.wait, 5)

    cancelled_caller = asyncio.create_task(subject.shutdown())
    shutdown = asyncio.create_task(subject.shutdown())
    await asyncio.sleep(0)
    cancelled_caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled_caller
    assert not shutdown.done()
    release.set()
    await shutdown

    assert subject._animation_task is not None and subject._animation_task.done()
    assert subject._animation_job is not None
    assert subject._animation_job.state == "completed"
    records = [json.loads(line) for line in subject.audit.path.read_text().splitlines()]
    assert sum(record["event"] == "animation_render.completed" for record in records) == 1


@pytest.mark.asyncio
async def test_animation_shutdown_cannot_cancel_timeline_restoration(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, _ = service
    entered = asyncio.Event()
    release = asyncio.Event()

    class BlockingRestoreBridge(FakeBridge):
        async def command(
            self, method: str, params: dict[str, Any] | None = None, *, request_id: str
        ) -> dict[str, Any]:
            if method == "end_animation_render":
                entered.set()
                await release.wait()
            return await super().command(method, params, request_id=request_id)

    bridge = BlockingRestoreBridge()
    subject.bridge = bridge
    await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=1,
        end_frame=1,
    )
    await entered.wait()

    first_shutdown = asyncio.create_task(subject.shutdown())
    second_shutdown = asyncio.create_task(subject.shutdown())
    await asyncio.sleep(0)
    assert not first_shutdown.done()
    assert not second_shutdown.done()
    release.set()
    await asyncio.gather(first_shutdown, second_shutdown)

    assert subject._animation_job is not None
    assert subject._animation_job.state == "completed"
    assert [call[0] for call in bridge.calls].count("end_animation_render") == 1


@pytest.mark.asyncio
async def test_animation_restore_error_after_shutdown_remains_integrity_failure(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, _ = service
    entered = asyncio.Event()
    release = asyncio.Event()

    class FailingRestoreBridge(FakeBridge):
        async def command(
            self, method: str, params: dict[str, Any] | None = None, *, request_id: str
        ) -> dict[str, Any]:
            if method == "end_animation_render":
                self.calls.append((method, params or {}, request_id))
                entered.set()
                await release.wait()
                raise RuntimeBridgeError("restore failed after shutdown")
            return await super().command(method, params, request_id=request_id)

    subject.bridge = FailingRestoreBridge()
    await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=1,
        end_frame=1,
    )
    await entered.wait()

    shutdown = asyncio.create_task(subject.shutdown())
    await asyncio.sleep(0)
    release.set()
    await shutdown

    assert subject.lifecycle.state is EnvironmentState.FAILED
    assert subject.termination_requested.is_set()
    assert subject._animation_job is not None
    assert subject._animation_job.state == "failed"
    records = [json.loads(line) for line in subject.audit.path.read_text().splitlines()]
    failure = next(record for record in records if record["event"] == "environment.failed")
    assert failure["failure_kind"] == "runtime_integrity"
    terminal = [record for record in records if record["event"].startswith("animation_render.")]
    assert terminal[-1]["event"] == "animation_render.failed"
    assert terminal[-1]["animation_state"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["exception", "negative_ack", "unavailable"])
async def test_animation_restore_failure_is_terminal_environment_failure(
    service: tuple[EnvironmentService, FakeBridge], failure_mode: str
) -> None:
    subject, _ = service

    class RestoreFailureBridge(FakeBridge):
        async def command(
            self, method: str, params: dict[str, Any] | None = None, *, request_id: str
        ) -> dict[str, Any]:
            if method == "end_animation_render":
                self.calls.append((method, params or {}, request_id))
                if failure_mode == "exception":
                    raise RuntimeBridgeError("restore command failed")
                if failure_mode == "unavailable":
                    raise RuntimeUnavailable("Blender exited during restore")
                return {"restored": False, "scene_revision": 2}
            return await super().command(method, params, request_id=request_id)

    bridge = RestoreFailureBridge()
    subject.bridge = bridge
    await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=1,
        end_frame=1,
    )
    await subject._animation_task  # type: ignore[misc]

    assert subject.lifecycle.state is EnvironmentState.FAILED
    assert subject.termination_requested.is_set()
    assert subject._animation_job is not None
    assert subject._animation_job.state == "failed"
    if failure_mode == "unavailable":
        assert "Blender exited during restore" in (subject._animation_job.error or "")
    else:
        assert "timeline restoration failed" in (subject._animation_job.error or "")
    records = [json.loads(line) for line in subject.audit.path.read_text().splitlines()]
    failure = next(record for record in records if record["event"] == "environment.failed")
    expected_kind = "runtime" if failure_mode == "unavailable" else "runtime_integrity"
    assert failure["failure_kind"] == expected_kind
    assert any(record["event"] == "animation_render.failed" for record in records)


@pytest.mark.asyncio
async def test_owner_termination_restores_started_animation_sequence(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, _ = service
    entered = asyncio.Event()
    release = asyncio.Event()

    class BlockingBridge(FakeBridge):
        async def command(
            self, method: str, params: dict[str, Any] | None = None, *, request_id: str
        ) -> dict[str, Any]:
            if method == "render_animation_frame":
                entered.set()
                await release.wait()
            return await super().command(method, params, request_id=request_id)

    bridge = BlockingBridge()
    subject.bridge = bridge
    await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=1,
        end_frame=2,
    )
    await entered.wait()
    subject.stop(reason="test")
    release.set()
    assert subject._animation_task is not None
    await subject._animation_task

    assert subject._animation_job is not None
    assert subject._animation_job.state == "cancelled"
    assert [call[0] for call in bridge.calls].count("end_animation_render") == 1


@pytest.mark.asyncio
async def test_animation_runtime_loss_is_terminal(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, _ = service

    class UnavailableFrameBridge(FakeBridge):
        async def command(
            self, method: str, params: dict[str, Any] | None = None, *, request_id: str
        ) -> dict[str, Any]:
            if method == "render_animation_frame":
                raise RuntimeUnavailable("Blender exited")
            return await super().command(method, params, request_id=request_id)

    bridge = UnavailableFrameBridge()
    subject.bridge = bridge
    await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=1,
        end_frame=2,
    )
    await subject._animation_task  # type: ignore[misc]

    assert subject.lifecycle.state is EnvironmentState.FAILED
    assert subject.termination_requested.is_set()
    assert subject._animation_job is not None
    assert subject._animation_job.state == "failed"
    assert not any(call[0] == "end_animation_render" for call in bridge.calls)


@pytest.mark.asyncio
async def test_animation_shutdown_cancels_background_task(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, _ = service
    entered = asyncio.Event()

    class NeverCompletesBridge(FakeBridge):
        async def command(
            self, method: str, params: dict[str, Any] | None = None, *, request_id: str
        ) -> dict[str, Any]:
            if method == "render_animation_frame":
                entered.set()
                await asyncio.Event().wait()
            return await super().command(method, params, request_id=request_id)

    subject.bridge = NeverCompletesBridge()
    await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=1,
        end_frame=2,
    )
    await entered.wait()
    await subject.shutdown()

    assert subject._animation_task is not None
    assert subject._animation_task.done()
    assert subject._animation_job is not None
    assert subject._animation_job.state == "cancelled"


@pytest.mark.asyncio
async def test_animation_shutdown_consumes_completed_task(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, _ = service
    await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=1,
        end_frame=1,
    )
    task = subject._animation_task
    assert task is not None
    await task

    await subject.shutdown()

    assert task.done()
    assert task.exception() is None


@pytest.mark.asyncio
async def test_animation_manifest_writes_are_serialized_across_threads(
    service: tuple[EnvironmentService, FakeBridge], monkeypatch: pytest.MonkeyPatch
) -> None:
    subject, _ = service
    await subject.render_animation(
        operation="start",
        camera_id="Camera",
        start_frame=1,
        end_frame=1,
    )
    assert subject._animation_task is not None
    await subject._animation_task
    assert subject._animation_job is not None

    original_write_text = Path.write_text
    counter_lock = threading.Lock()
    active_writers = 0
    maximum_writers = 0

    def tracked_write_text(path: Path, *args, **kwargs):
        nonlocal active_writers, maximum_writers
        with counter_lock:
            active_writers += 1
            maximum_writers = max(maximum_writers, active_writers)
        try:
            time.sleep(0.01)
            return original_write_text(path, *args, **kwargs)
        finally:
            with counter_lock:
                active_writers -= 1

    monkeypatch.setattr(Path, "write_text", tracked_write_text)
    await asyncio.gather(
        *(
            asyncio.to_thread(subject._write_animation_manifest, subject._animation_job)
            for _ in range(8)
        )
    )

    assert maximum_writers == 1
    manifest = json.loads(
        subject.workspace.resolve(subject._animation_job.manifest_path).read_text()
    )
    assert manifest["state"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("camera_id", ["", "   "])
async def test_render_rejects_empty_camera_id(
    service: tuple[EnvironmentService, FakeBridge], camera_id: str
) -> None:
    subject, bridge = service

    with pytest.raises(ValueError, match="camera_id"):
        await subject.render(camera_id=camera_id)

    assert bridge.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("coordinate", [-0.01, 1.01, float("nan"), float("inf")])
async def test_probe_rejects_non_finite_and_out_of_range_coordinates(
    service: tuple[EnvironmentService, FakeBridge], coordinate: float
) -> None:
    subject, bridge = service

    with pytest.raises(ValueError, match="inclusive range"):
        await subject.probe(render_id="render-1", x=coordinate, y=0.5)

    assert bridge.calls == []


@pytest.mark.asyncio
async def test_missing_runtime_image_is_audited_as_artifact_failure(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, bridge = service
    bridge.result_override = {"render_id": "missing", "scene_revision": 2}

    with pytest.raises(RuntimeBridgeError, match="did not produce"):
        await subject.render(camera_id="Camera")

    records = [
        json.loads(line)
        for line in subject.workspace.resolve("trace/audit.jsonl").read_text().splitlines()
    ]
    assert records[-1]["event"] == "artifact.failed"
    assert records[-1]["failure_kind"] == "missing_runtime_artifact"


@pytest.mark.asyncio
async def test_capture_screenshot_uses_managed_window_pixels_and_scales(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, bridge = service

    observation = await subject.capture_screenshot(max_size=100)

    assert observation.data.startswith(b"\x89PNG\r\n\x1a\n")
    assert observation.metadata["width"] == 100
    assert observation.metadata["height"] == 50
    assert observation.metadata["scene_revision"] == 2
    assert bridge.calls[0][0] == "get_revision"
    with Image.open(io.BytesIO(observation.data)) as image:
        assert image.getpixel((0, 0)) == (20, 80, 140)


@pytest.mark.asyncio
@pytest.mark.parametrize("color", [(0, 0, 0), (80, 80, 80)])
async def test_capture_screenshot_rejects_uniform_pixels_and_audits_failure(
    service: tuple[EnvironmentService, FakeBridge],
    color: tuple[int, int, int],
) -> None:
    subject, _ = service
    subject.application_capture.data = image_bytes(color, accent=None)  # type: ignore[attr-defined]

    with pytest.raises(RuntimeBridgeError, match="fully uniform"):
        await subject.capture_screenshot()

    record = json.loads(subject.workspace.resolve("trace/audit.jsonl").read_text().splitlines()[-1])
    assert record["event"] == "tool.failed"
    assert record["failure_kind"] == "application_capture"


@pytest.mark.asyncio
async def test_capture_screenshot_preserves_runtime_command_error(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, bridge = service
    bridge.failure = RuntimeBridgeError("revision unavailable")

    with pytest.raises(RuntimeBridgeError, match="revision unavailable"):
        await subject.capture_screenshot()

    record = json.loads(subject.workspace.resolve("trace/audit.jsonl").read_text().splitlines()[-1])
    assert record["failure_kind"] == "command"


@pytest.mark.asyncio
async def test_command_failure_is_recoverable(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, bridge = service
    bridge.failure = RuntimeBridgeError("bad bpy call")
    with pytest.raises(RuntimeBridgeError):
        await subject.get_scene_info()
    assert subject.lifecycle.state is EnvironmentState.RUNNING


@pytest.mark.asyncio
async def test_executed_code_failure_returns_traceback_and_is_audited(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, bridge = service
    bridge.result_override = {
        "executed": False,
        "stdout": "before\n",
        "stderr": "Traceback (most recent call last):\nValueError: bad model\n",
        "exception_type": "ValueError",
        "scene_revision": 3,
    }

    result = await subject.execute_blender_code(code="raise ValueError")

    assert result["executed"] is False
    assert "ValueError: bad model" in result["stderr"]
    assert subject.lifecycle.state is EnvironmentState.RUNNING
    records = [
        json.loads(line)
        for line in subject.workspace.resolve("trace/audit.jsonl").read_text().splitlines()
    ]
    assert records[-1]["event"] == "tool.failed"
    assert records[-1]["failure_kind"] == "executed_code"
    assert records[-1]["exception_type"] == "ValueError"
    assert "bad model" not in json.dumps(records[-1])


@pytest.mark.asyncio
async def test_runtime_failure_is_terminal(
    service: tuple[EnvironmentService, FakeBridge],
) -> None:
    subject, bridge = service
    bridge.failure = RuntimeUnavailable("Blender exited")
    with pytest.raises(RuntimeUnavailable):
        await subject.get_scene_info()
    assert subject.lifecycle.state is EnvironmentState.FAILED
    assert subject.termination_requested.is_set()


def test_stop_requests_cleanup_even_if_audit_fails(
    service: tuple[EnvironmentService, FakeBridge], monkeypatch: pytest.MonkeyPatch
) -> None:
    subject, _ = service
    monkeypatch.setattr(
        subject.audit,
        "write",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk full")),
    )

    with pytest.raises(OSError, match="disk full"):
        subject.stop()

    assert subject.lifecycle.state is EnvironmentState.STOPPING
    assert subject.termination_requested.is_set()


@pytest.mark.asyncio
async def test_runtime_failure_requests_cleanup_even_if_audit_fails(
    service: tuple[EnvironmentService, FakeBridge], monkeypatch: pytest.MonkeyPatch
) -> None:
    subject, bridge = service
    bridge.failure = RuntimeUnavailable("runtime gone")
    original_write = subject.audit.write

    def fail_terminal_audit(event: str, **fields: Any) -> None:
        if event == "environment.failed":
            raise OSError("disk full")
        original_write(event, **fields)

    monkeypatch.setattr(
        subject.audit,
        "write",
        fail_terminal_audit,
    )

    with pytest.raises(OSError, match="disk full"):
        await subject.get_scene_info()

    assert subject.lifecycle.state is EnvironmentState.FAILED
    assert subject.termination_requested.is_set()
