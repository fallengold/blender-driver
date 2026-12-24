from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any


REPORT_PREFIX = "BLENDER_CYCLES_DIAGNOSTIC="


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Select one Cycles backend and render a small device diagnostic"
    )
    parser.add_argument("--backend", choices=("CUDA", "OPTIX"), default="CUDA")
    parser.add_argument("--samples", type=int, default=64)
    parser.add_argument("--resolution", type=int, default=256)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)
    if args.samples < 1:
        parser.error("--samples must be positive")
    if not 64 <= args.resolution <= 2048:
        parser.error("--resolution must be between 64 and 2048")
    return args


def blender_arguments(argv: list[str]) -> list[str]:
    return argv[argv.index("--") + 1 :] if "--" in argv else []


def device_record(device: Any) -> dict[str, Any]:
    return {
        "id": device.id,
        "name": device.name,
        "type": device.type,
        "use": bool(device.use),
    }


def emit(report: dict[str, Any], path: Path | None = None) -> None:
    payload = json.dumps(report, sort_keys=True)
    print(f"{REPORT_PREFIX}{payload}", flush=True)
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def run(args: argparse.Namespace) -> dict[str, Any]:
    import bpy

    preferences = bpy.context.preferences.addons["cycles"].preferences
    preferences.compute_device_type = args.backend
    preferences.refresh_devices()

    for device in preferences.devices:
        device.use = device.type == args.backend
    devices = [device_record(device) for device in preferences.devices]
    selected = [device for device in devices if device["use"]]
    if not selected:
        raise RuntimeError(f"Cycles did not enumerate a {args.backend} device: {devices}")
    if any(device["type"] == "CPU" and device["use"] for device in devices):
        raise RuntimeError("CPU hybrid rendering remained enabled")

    scene = bpy.context.scene
    scene.render.engine = "CYCLES"
    scene.cycles.device = "GPU"
    scene.cycles.samples = args.samples
    scene.cycles.use_denoising = False
    scene.render.resolution_x = args.resolution
    scene.render.resolution_y = args.resolution
    scene.render.resolution_percentage = 100

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        scene.render.filepath = str(args.output.resolve())
        scene.render.image_settings.file_format = "PNG"

    report: dict[str, Any] = {
        "status": "selected",
        "blender": bpy.app.version_string,
        "backend": args.backend,
        "scene_device": scene.cycles.device,
        "devices": devices,
        "environment": {
            key: os.environ.get(key)
            for key in (
                "CUDA_VISIBLE_DEVICES",
                "NVIDIA_VISIBLE_DEVICES",
                "NVIDIA_DRIVER_CAPABILITIES",
                "CUDA_FORCE_PTX_JIT",
                "DISPLAY",
            )
        },
        "samples": args.samples,
        "resolution": [args.resolution, args.resolution],
    }
    emit(report)

    started = time.monotonic()
    bpy.ops.render.render(write_still=args.output is not None)
    report.update(
        {
            "status": "rendered",
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "output": str(args.output.resolve()) if args.output is not None else None,
        }
    )
    emit(report, args.report)
    return report


def main() -> None:
    args = parse_args(blender_arguments(sys.argv))
    try:
        run(args)
    except Exception as error:
        emit(
            {
                "status": "failed",
                "backend": args.backend,
                "error_type": type(error).__name__,
                "error": str(error),
            },
            args.report,
        )
        raise


if __name__ == "__main__":
    main()
