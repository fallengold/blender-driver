from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shutil
import threading
import uuid
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, Literal, Protocol

from PIL import Image

from .audit import AuditStream
from .bridge import RuntimeBridgeError, RuntimeUnavailable
from .state import EnvironmentLifecycle
from .workspace import Workspace, WorkspaceViolation


MAX_ANIMATION_FRAMES = 10_000
MAX_ANIMATION_FRAME_BYTES = 512 * 1024 * 1024
MAX_ANIMATION_PIXELS = 8192 * 8192
MAX_ANIMATION_OUTPUT_BYTES = 64 * 1024 * 1024 * 1024
ANIMATION_DISK_HEADROOM_BYTES = 512 * 1024 * 1024
ACTIVE_ANIMATION_STATES = frozenset({"queued", "running", "finalizing"})
SAFE_NAMESPACE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


class Bridge(Protocol):
    async def command(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        request_id: str,
    ) -> dict[str, Any]: ...


class ApplicationCapture(Protocol):
    def screenshot(self) -> tuple[bytes, Any]: ...


@dataclass(frozen=True)
class ImageObservation:
    metadata: dict[str, Any]
    data: bytes
    format: str = "png"


class AnimationRenderBusy(RuntimeError):
    pass


class AnimationRestoreError(RuntimeBridgeError):
    pass


@dataclass
class _AnimationRenderJob:
    job_id: str
    camera_id: str
    mode: str
    start_frame: int
    end_frame: int
    output_path: str
    manifest_path: str
    inventory_path: str
    state: str = "queued"
    scene_revision: int | None = None
    fps: float | None = None
    current_frame: int | None = None
    completed_frames: int = 0
    cancel_requested: bool = False
    error: str | None = None
    resolution: list[int] | None = None
    frame_pixel_limit: int | None = None
    estimated_output_bytes: int | None = None
    output_bytes: int = 0

    def snapshot(self) -> dict[str, Any]:
        total = self.end_frame - self.start_frame + 1
        return {
            "job_id": self.job_id,
            "state": self.state,
            "camera_id": self.camera_id,
            "mode": self.mode,
            "start_frame": self.start_frame,
            "end_frame": self.end_frame,
            "current_frame": self.current_frame,
            "completed_frames": self.completed_frames,
            "total_frames": total,
            "progress": self.completed_frames / total,
            "scene_revision": self.scene_revision,
            "fps": self.fps,
            "cancel_requested": self.cancel_requested,
            "output_path": self.output_path,
            "manifest_path": self.manifest_path,
            "inventory_path": self.inventory_path,
            "resolution": self.resolution,
            "frame_pixel_limit": self.frame_pixel_limit,
            "estimated_output_bytes": self.estimated_output_bytes,
            "output_bytes": self.output_bytes,
            "error": self.error,
        }


class EnvironmentService:
    def __init__(
        self,
        *,
        lifecycle: EnvironmentLifecycle,
        workspace: Workspace,
        audit: AuditStream,
        bridge: Bridge,
        application_capture: ApplicationCapture,
    ) -> None:
        self.lifecycle = lifecycle
        self.workspace = workspace
        self.audit = audit
        self.bridge = bridge
        self.application_capture = application_capture
        self.termination_requested = asyncio.Event()
        self._commands = asyncio.Lock()
        self._admission = asyncio.Lock()
        self._animation_manifest_lock = threading.Lock()
        self._animation_job: _AnimationRenderJob | None = None
        self._animation_task: asyncio.Task[None] | None = None
        self._shutdown_task: asyncio.Task[None] | None = None

    @property
    def command_lock(self) -> asyncio.Lock:
        return self._commands

    async def execute_blender_code(
        self,
        *,
        code: str | None = None,
        file_path: str | None = None,
        restore_after_execution: bool = False,
        namespace_id: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        self.lifecycle.require_running(action="execute Blender code")
        if (code is None) == (file_path is None):
            raise ValueError("Provide exactly one of code or file_path")
        if restore_after_execution and namespace_id is not None:
            raise ValueError("Restored execution does not support namespace_id")
        if namespace_id is not None and (
            not isinstance(namespace_id, str) or not SAFE_NAMESPACE_ID.fullmatch(namespace_id)
        ):
            raise ValueError("namespace_id must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}")

        event_id = self._event_id()
        source_kind: str
        source_path: str
        if file_path is not None:
            source, resolved = self.workspace.read_script(file_path)
            source_bytes = source.encode("utf-8")
            source_kind = "workspace_file"
            source_path = str(resolved.relative_to(self.workspace.root))
        else:
            source = code or ""
            source_bytes = source.encode("utf-8")
            if len(source_bytes) > 1_048_576:
                raise ValueError("Inline code exceeds 1048576 bytes")
            source_kind = "inline"
            source_path = f"trace/code/{event_id}.py"

        self._write_code_artifact(event_id, source_bytes)

        params = {
            "code": source,
            "filename": str(self.workspace.resolve(source_path)),
            "mutates_scene": True,
            "namespace_id": namespace_id,
            "restore_after_execution": restore_after_execution,
        }
        audit_fields = {
            "source_kind": source_kind,
            "source_path": source_path,
            "source_bytes": len(source_bytes),
            "effective_mutates_scene": True,
            "restore_after_execution": restore_after_execution,
            "namespace_id": namespace_id,
        }
        return await self._command(
            "execute_blender_code",
            "execute_code",
            params,
            request_id=request_id,
            event_id=event_id,
            audit_fields=audit_fields,
        )

    async def get_scene_info(self, *, request_id: str | None = None) -> dict[str, Any]:
        return await self._command("get_scene_info", "get_scene_info", {}, request_id=request_id)

    async def render(
        self,
        *,
        camera_id: str,
        mode: str = "engine",
        destroy_after_preview: bool = False,
        format: Literal["png", "jpeg"] = "png",
        request_id: str | None = None,
    ) -> ImageObservation:
        if not camera_id.strip():
            raise ValueError("camera_id must not be empty")
        if mode not in {"engine", "viewport"}:
            raise ValueError("mode must be 'engine' or 'viewport'")
        if format not in {"png", "jpeg"}:
            raise ValueError("format must be 'png' or 'jpeg'")
        event_id = self._event_id()
        path = self.workspace.artifact_path(event_id, ".jpg" if format == "jpeg" else ".png")
        result = await self._command(
            "render",
            "render",
            {
                "camera_id": camera_id,
                "mode": mode,
                "destroy_after_preview": destroy_after_preview,
                "filepath": str(path),
                "format": format,
            },
            request_id=request_id,
            event_id=event_id,
            audit_fields={
                "camera_id": camera_id,
                "mode": mode,
                "format": format,
                "destroy_after_preview": destroy_after_preview,
            },
        )
        return self._image_observation(path, result, event_id=event_id, kind="render", format=format)

    async def render_animation(
        self,
        *,
        operation: str,
        camera_id: str | None = None,
        start_frame: int | None = None,
        end_frame: int | None = None,
        mode: str = "engine",
        job_id: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        self.lifecycle.require_running(action="render animation")
        if operation not in {"start", "status", "cancel"}:
            raise ValueError("operation must be 'start', 'status', or 'cancel'")
        request_id = self._request_id(request_id)
        event_id = self._event_id()
        self.audit.write(
            "tool.started",
            operation_id=event_id,
            request_id=request_id,
            tool="render_animation",
            animation_operation=operation,
            job_id=job_id,
        )

        try:
            if operation == "start":
                async with self._admission:
                    self.lifecycle.require_running(action="start animation render")
                    result = self._start_animation_render(
                        camera_id=camera_id,
                        start_frame=start_frame,
                        end_frame=end_frame,
                        mode=mode,
                        request_id=request_id,
                    )
            else:
                if operation == "cancel" and job_id is None:
                    raise ValueError("job_id is required for cancel")
                job = self._require_animation_job(job_id)
                if operation == "cancel" and job.state in {"queued", "running"}:
                    job.cancel_requested = True
                    await asyncio.to_thread(self._write_animation_manifest, job)
                result = job.snapshot()
        except Exception as error:
            self.audit.write(
                "tool.failed",
                operation_id=event_id,
                request_id=request_id,
                tool="render_animation",
                animation_operation=operation,
                failure_kind=_animation_failure_kind(error),
                error=str(error),
            )
            raise

        self.audit.write(
            "tool.completed",
            operation_id=event_id,
            request_id=request_id,
            tool="render_animation",
            animation_operation=operation,
            job_id=result["job_id"],
            animation_state=result["state"],
            completed_frames=result["completed_frames"],
            total_frames=result["total_frames"],
        )
        return result

    async def probe(
        self,
        *,
        render_id: str,
        x: float,
        y: float,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if (
            not math.isfinite(x)
            or not math.isfinite(y)
            or not 0.0 <= x <= 1.0
            or not 0.0 <= y <= 1.0
        ):
            raise ValueError("x and y must be in the inclusive range [0, 1]")
        return await self._command(
            "probe",
            "probe",
            {"render_id": render_id, "x": x, "y": y},
            request_id=request_id,
            audit_fields={"render_id": render_id, "x": x, "y": y},
        )

    async def capture_screenshot(
        self,
        *,
        max_size: int = 1600,
        request_id: str | None = None,
    ) -> ImageObservation:
        if not 64 <= max_size <= 4096:
            raise ValueError("max_size must be between 64 and 4096")
        self._reject_while_animation_rendering("capture_screenshot")
        self.lifecycle.require_running(action="capture application screenshot")
        request_id = self._request_id(request_id)
        event_id = self._event_id()
        self.audit.write(
            "tool.started",
            operation_id=event_id,
            request_id=request_id,
            tool="capture_screenshot",
            max_size=max_size,
        )
        try:
            async with self._commands:
                self.lifecycle.require_running(action="capture application screenshot")
                revision = await self.bridge.command("get_revision", {}, request_id=request_id)
                raw, _frame = await asyncio.to_thread(self.application_capture.screenshot)
                data, width, height = await asyncio.to_thread(
                    _prepare_application_screenshot, raw, max_size
                )
                path = self.workspace.artifact_path(event_id, ".png")
                path.write_bytes(data)
        except RuntimeUnavailable as error:
            self._fail_runtime(
                error, request_id=request_id, operation="capture_screenshot", event_id=event_id
            )
            raise
        except RuntimeBridgeError as error:
            self.audit.write(
                "tool.failed",
                operation_id=event_id,
                request_id=request_id,
                tool="capture_screenshot",
                failure_kind="command",
                error=str(error),
            )
            raise
        except Exception as error:
            self.audit.write(
                "tool.failed",
                operation_id=event_id,
                request_id=request_id,
                tool="capture_screenshot",
                failure_kind="application_capture",
                error=str(error),
            )
            raise RuntimeBridgeError(f"Application screenshot failed: {error}") from error
        result = {
            "success": True,
            "kind": "application_screenshot",
            "width": width,
            "height": height,
            "scene_revision": revision.get("scene_revision"),
        }
        self.audit.write(
            "tool.completed",
            operation_id=event_id,
            request_id=request_id,
            tool="capture_screenshot",
            scene_revision=result["scene_revision"],
        )
        return self._image_observation(
            path, result, event_id=event_id, kind="application_screenshot"
        )

    def stop(self, *, reason: str = "requested") -> dict[str, Any]:
        if self._animation_job is not None and self._animation_job.state in ACTIVE_ANIMATION_STATES:
            self._animation_job.cancel_requested = True
        self.lifecycle.request_termination()
        self.termination_requested.set()
        self.audit.write("environment.stop_requested", reason=reason)
        return self.lifecycle.snapshot()

    async def shutdown(self) -> None:
        if self._shutdown_task is None:
            self._shutdown_task = asyncio.create_task(
                self._shutdown_animation(), name="shutdown-animation"
            )
        await asyncio.shield(self._shutdown_task)

    async def _shutdown_animation(self) -> None:
        task = self._animation_task
        if task is None:
            return
        if not task.done():
            if self._animation_job is not None:
                self._animation_job.cancel_requested = True
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _command(
        self,
        tool: str,
        method: str,
        params: dict[str, Any],
        *,
        request_id: str | None,
        event_id: str | None = None,
        audit_fields: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._reject_while_animation_rendering(tool)
        self.lifecycle.require_running(action=tool)
        request_id = self._request_id(request_id)
        event_id = event_id or self._event_id()
        fields = audit_fields or {}
        self.audit.write(
            "tool.started",
            operation_id=event_id,
            request_id=request_id,
            tool=tool,
            **fields,
        )
        async with self._commands:
            self.lifecycle.require_running(action=tool)
            try:
                result = await self.bridge.command(method, params, request_id=request_id)
            except RuntimeUnavailable as error:
                self._fail_runtime(error, request_id=request_id, operation=tool, event_id=event_id)
                raise
            except RuntimeBridgeError as error:
                self.audit.write(
                    "tool.failed",
                    operation_id=event_id,
                    request_id=request_id,
                    tool=tool,
                    failure_kind="command",
                    error=str(error),
                )
                raise
        execution_fields: dict[str, Any] = {}
        if tool == "execute_blender_code":
            recovery = result.get("recovery") or {}
            namespace = result.get("namespace") or {}
            execution_fields = {
                "scene_effect": result.get("scene_effect"),
                "recovery_policy": recovery.get("policy"),
                "checkpoint_bytes": recovery.get("checkpoint_bytes"),
                "checkpoint_save_ms": recovery.get("save_ms"),
                "checkpoint_restore_ms": recovery.get("restore_ms"),
                "checkpoint_cleanup_pending": recovery.get("cleanup_pending"),
                "active_file_is_checkpoint": recovery.get("active_file_is_checkpoint"),
                "restore_after_execution": fields.get("restore_after_execution"),
                "namespaces_reset": recovery.get("namespaces_reset"),
                "namespace_id": namespace.get("id"),
                "namespace_revision": namespace.get("revision"),
                "namespace_generation": namespace.get("generation"),
                "namespace_effect": namespace.get("effect"),
            }
        code_failed = tool == "execute_blender_code" and result.get("executed") is False
        observation_fields = (
            {"frame": result.get("frame"), "fps": result.get("fps")} if tool == "render" else {}
        )
        failure_fields: dict[str, Any] = {}
        if code_failed:
            failure_fields = {
                "failure_kind": "executed_code",
                "exception_type": result.get("exception_type"),
            }
        self.audit.write(
            "tool.failed" if code_failed else "tool.completed",
            operation_id=event_id,
            request_id=request_id,
            tool=tool,
            scene_revision=result.get("scene_revision"),
            **observation_fields,
            **execution_fields,
            **failure_fields,
        )
        return result

    def _start_animation_render(
        self,
        *,
        camera_id: str | None,
        start_frame: int | None,
        end_frame: int | None,
        mode: str,
        request_id: str,
    ) -> dict[str, Any]:
        if camera_id is None or not camera_id.strip():
            raise ValueError("camera_id is required for start")
        if start_frame is None or end_frame is None:
            raise ValueError("start_frame and end_frame are required for start")
        if isinstance(start_frame, bool) or isinstance(end_frame, bool):
            raise ValueError("start_frame and end_frame must be integers")
        if end_frame < start_frame:
            raise ValueError("end_frame must be greater than or equal to start_frame")
        total = end_frame - start_frame + 1
        if total > MAX_ANIMATION_FRAMES:
            raise ValueError(f"animation render exceeds {MAX_ANIMATION_FRAMES} frames")
        if mode not in {"engine", "viewport"}:
            raise ValueError("mode must be 'engine' or 'viewport'")
        if self._animation_job is not None and self._animation_job.state in ACTIVE_ANIMATION_STATES:
            raise AnimationRenderBusy(
                f"animation render job is already active: {self._animation_job.job_id}"
            )

        job_id = f"animation_{uuid.uuid4().hex}"
        output_path = f"output/animation/{job_id}"
        manifest_path = f"{output_path}/manifest.json"
        inventory_path = f"{output_path}/frames.jsonl"
        output_directory = self.workspace.resolve(output_path)
        output_directory_created = False
        try:
            self.workspace.resolve(f"{output_path}/frames").mkdir(parents=True, exist_ok=False)
            output_directory_created = True
            job = _AnimationRenderJob(
                job_id=job_id,
                camera_id=camera_id,
                mode=mode,
                start_frame=start_frame,
                end_frame=end_frame,
                output_path=output_path,
                manifest_path=manifest_path,
                inventory_path=inventory_path,
            )
            self.workspace.resolve(inventory_path).write_bytes(b"")
            self._write_animation_manifest(job)
        except Exception:
            if output_directory_created:
                shutil.rmtree(output_directory, ignore_errors=True)
            raise
        self._animation_job = job
        self._animation_task = asyncio.create_task(
            self._run_animation_render(job, request_id=request_id),
            name=f"render-animation-{job_id}",
        )
        return job.snapshot()

    def _require_animation_job(self, job_id: str | None) -> _AnimationRenderJob:
        job = self._animation_job
        if job is None:
            raise ValueError("no animation render job exists in this Environment")
        if job_id is not None and job_id != job.job_id:
            raise ValueError(f"unknown animation render job: {job_id}")
        return job

    def _reject_while_animation_rendering(self, operation: str) -> None:
        job = self._animation_job
        if job is not None and job.state in ACTIVE_ANIMATION_STATES:
            raise AnimationRenderBusy(
                f"cannot call {operation} while animation render job {job.job_id} is active; "
                "use render_animation status or cancel"
            )

    async def _run_animation_render(
        self,
        job: _AnimationRenderJob,
        *,
        request_id: str,
    ) -> None:
        terminal_event = "animation_render.failed"
        terminal_state = "failed"
        runtime_started = False
        skip_restore = False
        try:
            async with self._commands:
                if job.cancel_requested:
                    terminal_state = "cancelled"
                    terminal_event = "animation_render.cancelled"
                    return
                self.lifecycle.require_running(action="render animation")
                context = await self.bridge.command(
                    "begin_animation_render",
                    {},
                    request_id=f"{request_id}:animation:begin",
                )
                runtime_started = True
                try:
                    job.scene_revision = int(context.get("scene_revision", 0))
                    job.fps = float(context["fps"])
                    (
                        job.resolution,
                        job.estimated_output_bytes,
                        job.frame_pixel_limit,
                    ) = await asyncio.to_thread(
                        _validate_animation_budget,
                        context,
                        job.end_frame - job.start_frame + 1,
                        self.workspace.resolve(job.output_path),
                    )
                    job.state = "running"
                    await asyncio.to_thread(self._write_animation_manifest, job)
                    self.audit.write(
                        "animation_render.started",
                        request_id=request_id,
                        job_id=job.job_id,
                        camera_id=job.camera_id,
                        mode=job.mode,
                        start_frame=job.start_frame,
                        end_frame=job.end_frame,
                        scene_revision=job.scene_revision,
                        resolution=job.resolution,
                        frame_pixel_limit=job.frame_pixel_limit,
                        estimated_output_bytes=job.estimated_output_bytes,
                    )

                    for index, frame in enumerate(
                        range(job.start_frame, job.end_frame + 1), start=1
                    ):
                        if job.cancel_requested or self.termination_requested.is_set():
                            terminal_state = "cancelled"
                            terminal_event = "animation_render.cancelled"
                            return
                        job.current_frame = frame
                        relative_path = f"{job.output_path}/frames/{index:06d}.png"
                        path = self.workspace.resolve(relative_path)
                        result = await self.bridge.command(
                            "render_animation_frame",
                            {
                                "camera_id": job.camera_id,
                                "frame": frame,
                                "mode": job.mode,
                                "filepath": str(path),
                                "format": "png",
                                "max_pixels": job.frame_pixel_limit,
                            },
                            request_id=f"{request_id}:animation:{index}",
                        )
                        observed_revision = int(result.get("scene_revision", -1))
                        if observed_revision != job.scene_revision:
                            raise RuntimeBridgeError(
                                "scene revision changed during animation render: "
                                f"expected {job.scene_revision}, received {observed_revision}"
                            )
                        try:
                            frame_resolution = _validate_animation_resolution(
                                result, max_pixels=job.frame_pixel_limit
                            )
                            frame_bytes = _bounded_file_size(
                                path,
                                max_bytes=MAX_ANIMATION_FRAME_BYTES,
                                kind="Animation frame",
                            )
                            if frame_bytes == 0:
                                raise RuntimeBridgeError(
                                    f"Runtime produced an empty animation frame: {relative_path}"
                                )
                            if job.output_bytes + frame_bytes > MAX_ANIMATION_OUTPUT_BYTES:
                                raise RuntimeBridgeError(
                                    "animation output exceeds the 64 GiB Environment limit"
                                )
                            record = {
                                "sequence_index": index,
                                "timeline_frame": frame,
                                "path": relative_path,
                                "bytes": frame_bytes,
                                "resolution": frame_resolution,
                            }
                            await asyncio.to_thread(
                                _append_animation_inventory,
                                self.workspace.resolve(job.inventory_path),
                                record,
                            )
                        except Exception:
                            path.unlink(missing_ok=True)
                            raise
                        job.output_bytes += frame_bytes
                        job.completed_frames = index
                        await asyncio.to_thread(self._write_animation_manifest, job)

                    terminal_state = "completed"
                    terminal_event = "animation_render.completed"
                except asyncio.CancelledError:
                    skip_restore = True
                    raise
                except RuntimeUnavailable:
                    skip_restore = True
                    raise
                finally:
                    if runtime_started and not skip_restore:
                        job.state = "finalizing"
                        job.current_frame = None
                        await self._restore_animation_timeline(job, request_id=request_id)
                        runtime_started = False
        except asyncio.CancelledError:
            terminal_state = "cancelled"
            job.error = "Environment shutdown interrupted the animation render"
            terminal_event = "animation_render.cancelled"
        except RuntimeUnavailable as error:
            terminal_state = "failed"
            terminal_event = "animation_render.failed"
            job.error = str(error)
            self._fail_runtime(error, request_id=request_id, operation="render_animation")
        except AnimationRestoreError as error:
            terminal_state = "failed"
            terminal_event = "animation_render.failed"
            job.error = str(error)
            self._fail_runtime(
                error,
                request_id=request_id,
                operation="render_animation",
                failure_kind="runtime_integrity",
            )
        except Exception as error:
            terminal_state = "failed"
            job.error = str(error)
        finally:
            job.state = "finalizing"
            job.current_frame = None
            finalization = asyncio.create_task(
                self._finalize_animation_render(
                    job,
                    request_id=request_id,
                    terminal_state=terminal_state,
                    terminal_event=terminal_event,
                ),
                name=f"finalize-{job.job_id}",
            )
            try:
                await asyncio.shield(finalization)
            except asyncio.CancelledError:
                await finalization

    async def _restore_animation_timeline(
        self, job: _AnimationRenderJob, *, request_id: str
    ) -> None:
        restoration_task = asyncio.create_task(
            self.bridge.command(
                "end_animation_render",
                {},
                request_id=f"{request_id}:animation:end",
            ),
            name=f"restore-{job.job_id}",
        )
        try:
            try:
                restoration = await asyncio.shield(restoration_task)
            except asyncio.CancelledError:
                restoration = await restoration_task
        except RuntimeUnavailable:
            raise
        except Exception as error:
            raise AnimationRestoreError(
                f"animation timeline restoration failed: {error}"
            ) from error
        if restoration.get("restored") is not True:
            raise AnimationRestoreError(
                "animation timeline restoration failed: Runtime did not confirm restore"
            )

    async def _finalize_animation_render(
        self,
        job: _AnimationRenderJob,
        *,
        request_id: str,
        terminal_state: str,
        terminal_event: str,
    ) -> None:
        try:
            _bounded_file_size(
                self.workspace.resolve(job.inventory_path),
                max_bytes=MAX_ANIMATION_FRAME_BYTES,
                kind="Animation frame inventory",
            )
            await asyncio.to_thread(
                self._write_animation_manifest, job, state_override=terminal_state
            )
        except Exception as error:
            terminal_state = "failed"
            job.error = _merge_error(job.error, f"animation finalization failed: {error}")
            terminal_event = "animation_render.failed"
            self.lifecycle.fail(job.error)
            self.termination_requested.set()
            await self._persist_failed_animation_manifest(job)

        try:
            self.audit.write(
                terminal_event,
                request_id=request_id,
                job_id=job.job_id,
                animation_state=terminal_state,
                completed_frames=job.completed_frames,
                total_frames=job.end_frame - job.start_frame + 1,
                output_bytes=job.output_bytes,
                scene_revision=job.scene_revision,
                error=job.error,
                manifest_path=job.manifest_path,
                inventory_path=job.inventory_path,
            )
        except Exception as error:
            terminal_state = "failed"
            job.error = _merge_error(job.error, f"animation audit failed: {error}")
            self.lifecycle.fail(job.error)
            self.termination_requested.set()
            await self._persist_failed_animation_manifest(job)
        finally:
            job.state = terminal_state

    async def _persist_failed_animation_manifest(self, job: _AnimationRenderJob) -> None:
        try:
            await asyncio.to_thread(self._write_animation_manifest, job, state_override="failed")
        except Exception:
            return

    def _write_animation_manifest(
        self, job: _AnimationRenderJob, *, state_override: str | None = None
    ) -> None:
        with self._animation_manifest_lock:
            path = self.workspace.resolve(job.manifest_path)
            temporary = path.with_suffix(".json.tmp")
            document = job.snapshot()
            if state_override is not None:
                document["state"] = state_override
            temporary.write_text(
                json.dumps(document, ensure_ascii=True, indent=2) + "\n", encoding="utf-8"
            )
            temporary.replace(path)

    def _image_observation(
        self, path: Path, result: dict[str, Any], *, event_id: str, kind: str, format: str = "png"
    ) -> ImageObservation:
        try:
            data = path.read_bytes()
        except OSError as error:
            self.audit.write(
                "artifact.failed",
                operation_id=event_id,
                artifact_kind=kind,
                path=str(path.relative_to(self.workspace.root)),
                failure_kind="missing_runtime_artifact",
                error=str(error),
            )
            raise RuntimeBridgeError(f"Runtime did not produce image artifact: {path}") from error
        metadata = {
            **result,
            "artifact_path": str(path.relative_to(self.workspace.root)),
            "artifact_bytes": len(data),
        }
        self.audit.write(
            "artifact.created",
            operation_id=event_id,
            artifact_kind=kind,
            path=metadata["artifact_path"],
            bytes=len(data),
        )
        return ImageObservation(metadata=metadata, data=data, format=format)

    def _write_code_artifact(self, event_id: str, data: bytes) -> Path:
        path = self.workspace.resolve(f"trace/code/{event_id}.py")
        path.write_bytes(data)
        return path

    def _fail_runtime(
        self,
        error: Exception,
        *,
        request_id: str,
        operation: str,
        event_id: str | None = None,
        failure_kind: str = "runtime",
    ) -> None:
        self.lifecycle.fail(str(error))
        try:
            self.audit.write(
                "environment.failed",
                operation_id=event_id,
                request_id=request_id,
                operation=operation,
                failure_kind=failure_kind,
                error=str(error),
            )
        finally:
            self.termination_requested.set()

    @staticmethod
    def _request_id(value: str | None) -> str:
        return value or f"req_{uuid.uuid4().hex}"

    @staticmethod
    def _event_id() -> str:
        return f"evt_{uuid.uuid4().hex}"


def _animation_failure_kind(error: Exception) -> str:
    if isinstance(error, AnimationRenderBusy):
        return "conflict"
    if isinstance(error, (OSError, WorkspaceViolation)):
        return "workspace"
    if isinstance(error, ValueError):
        return "validation"
    if isinstance(error, RuntimeBridgeError):
        return "command"
    return "internal"


def _validate_animation_budget(
    context: dict[str, Any], total_frames: int, output_path: Path
) -> tuple[list[int], int, int]:
    resolution = _validate_animation_resolution(context)
    width, height = resolution
    pixels = width * height
    estimated_bytes = pixels * 4 * total_frames
    if estimated_bytes > MAX_ANIMATION_OUTPUT_BYTES:
        raise ValueError("estimated animation output exceeds the 64 GiB Environment limit")
    free_bytes = shutil.disk_usage(output_path).free
    usable_bytes = max(0, free_bytes - ANIMATION_DISK_HEADROOM_BYTES)
    if estimated_bytes > usable_bytes:
        raise RuntimeBridgeError(
            "insufficient Workspace filesystem capacity for estimated animation output: "
            f"requires {estimated_bytes} bytes with {ANIMATION_DISK_HEADROOM_BYTES} bytes "
            f"headroom, found {free_bytes} bytes free"
        )
    frame_pixel_limit = min(
        MAX_ANIMATION_PIXELS,
        MAX_ANIMATION_OUTPUT_BYTES // (4 * total_frames),
        usable_bytes // (4 * total_frames),
    )
    return resolution, estimated_bytes, frame_pixel_limit


def _validate_animation_resolution(
    context: dict[str, Any], *, max_pixels: int | None = MAX_ANIMATION_PIXELS
) -> list[int]:
    resolution = context.get("resolution")
    if (
        not isinstance(resolution, list)
        or len(resolution) != 2
        or any(isinstance(value, bool) or not isinstance(value, int) for value in resolution)
    ):
        raise RuntimeBridgeError("Runtime returned an invalid animation resolution")
    width, height = resolution
    if width <= 0 or height <= 0:
        raise RuntimeBridgeError("Runtime returned a non-positive animation resolution")
    pixels = width * height
    pixel_limit = MAX_ANIMATION_PIXELS if max_pixels is None else max_pixels
    if pixels > pixel_limit:
        raise ValueError(
            f"animation resolution {width}x{height} exceeds the {pixel_limit} pixel limit"
        )
    return [width, height]


def _append_animation_inventory(path: Path, record: dict[str, Any]) -> None:
    encoded = json.dumps(record, ensure_ascii=True, separators=(",", ":")) + "\n"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())


def _merge_error(current: str | None, additional: str) -> str:
    return f"{current}; {additional}" if current else additional


def _bounded_file_size(path: Path, *, max_bytes: int, kind: str) -> int:
    try:
        size = path.stat().st_size
    except OSError as error:
        raise WorkspaceViolation(f"{kind} path is not a readable file") from error
    if not path.is_file():
        raise WorkspaceViolation(f"{kind} path is not a file")
    if size > max_bytes:
        raise WorkspaceViolation(f"{kind} exceeds {max_bytes} bytes")
    return size


def _prepare_application_screenshot(data: bytes, max_size: int) -> tuple[bytes, int, int]:
    with Image.open(BytesIO(data)) as source:
        image = source.convert("RGB")
    extrema = image.getextrema()
    if all(low == high for low, high in extrema):
        raise RuntimeError("managed Blender window screenshot is fully uniform")
    if max(image.size) > max_size:
        image.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
    output = BytesIO()
    image.save(output, format="PNG", optimize=False)
    return output.getvalue(), image.width, image.height
