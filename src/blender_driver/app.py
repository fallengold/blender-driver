from __future__ import annotations

import uuid
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp

from .bridge import RuntimeBridgeError
from .desktop import ACTION_BATCH_ADAPTER, DesktopService, StaleDesktopFrame
from .service import AnimationRenderBusy, EnvironmentService, ImageObservation
from .state import InvalidTransition
from .workspace import WorkspaceViolation


class ExecuteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    code: str | None = None
    file_path: str | None = None
    restore_after_execution: bool = False
    namespace_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$",
    )


class RenderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    camera_id: str = Field(min_length=1)
    mode: Literal["engine", "viewport"] = "engine"
    destroy_after_preview: bool = False
    format: Literal["png", "jpeg"] = "png"


class AnimationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    operation: Literal["start", "status", "cancel"]
    camera_id: str | None = None
    start_frame: int | None = None
    end_frame: int | None = None
    mode: Literal["engine", "viewport"] = "engine"
    job_id: str | None = None


class ProbeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    render_id: str = Field(min_length=1)
    x: float
    y: float


class StopRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    reason: str = Field(default="requested", min_length=1, max_length=256)


def create_app(service: EnvironmentService, desktop: DesktopService | None = None) -> ASGIApp:
    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", **service.lifecycle.snapshot()})

    async def scene(request: Request) -> JSONResponse:
        try:
            result = await service.get_scene_info(request_id=_request_id(request))
            return JSONResponse(result)
        except Exception as error:
            return _known_error(error)

    async def execute(request: Request) -> JSONResponse:
        try:
            body = ExecuteRequest.model_validate(await request.json())
            result = await service.execute_blender_code(
                code=body.code,
                file_path=body.file_path,
                restore_after_execution=body.restore_after_execution,
                namespace_id=body.namespace_id,
                request_id=_request_id(request),
            )
            return JSONResponse(result)
        except Exception as error:
            return _known_error(error)

    async def render(request: Request) -> Response:
        try:
            body = RenderRequest.model_validate(await request.json())
            observation = await service.render(
                camera_id=body.camera_id,
                mode=body.mode,
                destroy_after_preview=body.destroy_after_preview,
                format=body.format,
                request_id=_request_id(request),
            )
            return _image_response(observation)
        except Exception as error:
            return _known_error(error)

    async def render_animation(request: Request) -> JSONResponse:
        try:
            body = AnimationRequest.model_validate(await request.json())
            result = await service.render_animation(
                operation=body.operation,
                camera_id=body.camera_id,
                start_frame=body.start_frame,
                end_frame=body.end_frame,
                mode=body.mode,
                job_id=body.job_id,
                request_id=_request_id(request),
            )
            return JSONResponse(result)
        except Exception as error:
            return _known_error(error)

    async def probe(request: Request) -> JSONResponse:
        try:
            body = ProbeRequest.model_validate(await request.json())
            result = await service.probe(
                render_id=body.render_id,
                x=body.x,
                y=body.y,
                request_id=_request_id(request),
            )
            return JSONResponse(result)
        except Exception as error:
            return _known_error(error)

    async def application_screenshot(request: Request) -> Response:
        try:
            max_size = int(request.query_params.get("max_size", "1600"))
            observation = await service.capture_screenshot(
                max_size=max_size, request_id=_request_id(request)
            )
            return _image_response(observation)
        except Exception as error:
            return _known_error(error)

    async def stop(request: Request) -> JSONResponse:
        try:
            body = StopRequest.model_validate(await _optional_json(request))
            return JSONResponse(service.stop(reason=body.reason))
        except Exception as error:
            return _known_error(error)

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/scene", scene, methods=["GET"]),
        Route("/execute", execute, methods=["POST"]),
        Route("/render", render, methods=["POST"]),
        Route("/render-animation", render_animation, methods=["POST"]),
        Route("/probe", probe, methods=["POST"]),
        Route("/application-screenshot", application_screenshot, methods=["GET"]),
        Route("/stop", stop, methods=["POST"]),
    ]

    if desktop is not None:
        async def desktop_capabilities(_: Request) -> JSONResponse:
            try:
                return JSONResponse(desktop.capabilities())
            except Exception as error:
                return _known_error(error)

        async def desktop_screenshot(request: Request) -> Response:
            try:
                observation = await desktop.screenshot(request_id=_request_id(request))
                return Response(
                    observation.data,
                    media_type="image/png",
                    headers={
                        "X-Frame-Width": str(observation.frame.width),
                        "X-Frame-Height": str(observation.frame.height),
                        "X-Frame-Scale": "1",
                        "X-Coordinate-Origin": "top-left",
                        "X-Window-Id": str(observation.frame.window_id),
                    },
                )
            except Exception as error:
                return _known_error(error)

        async def desktop_action(request: Request) -> JSONResponse:
            try:
                document = await request.json()
                actions = document.get("actions") if isinstance(document, dict) else None
                batch = ACTION_BATCH_ADAPTER.validate_python({"actions": actions})
                return JSONResponse(
                    await desktop.action(batch, request_id=_request_id(request))
                )
            except Exception as error:
                return _known_error(error)

        routes.extend(
            [
                Route("/desktop/capabilities", desktop_capabilities, methods=["GET"]),
                Route("/desktop/screenshot", desktop_screenshot, methods=["GET"]),
                Route("/desktop/action", desktop_action, methods=["POST"]),
            ]
        )

    return Starlette(routes=routes)


def _image_response(observation: ImageObservation) -> Response:
    return Response(
        observation.data,
        media_type=f"image/{observation.format}",
        headers={
            "X-Blender-Metadata": json.dumps(
                observation.metadata, ensure_ascii=True, separators=(",", ":")
            )
        },
    )


def _known_error(error: Exception) -> JSONResponse:
    if isinstance(error, (ValidationError, ValueError, WorkspaceViolation)):
        return JSONResponse({"error": str(error)}, status_code=400)
    if isinstance(error, (InvalidTransition, AnimationRenderBusy, StaleDesktopFrame)):
        return JSONResponse({"error": str(error)}, status_code=409)
    if isinstance(error, RuntimeBridgeError):
        return JSONResponse({"error": str(error)}, status_code=502)
    raise error


def _request_id(request: Request) -> str:
    return request.headers.get("X-Request-ID") or f"req_{uuid.uuid4().hex}"


async def _optional_json(request: Request) -> dict[str, Any]:
    if not await request.body():
        return {}
    document = await request.json()
    if not isinstance(document, dict):
        raise ValueError("request body must be an object")
    return document
