from __future__ import annotations

import argparse
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Iterable

from PIL import Image, ImageStat


DIAGNOSTIC_PREFIX = "BLENDER_CYCLES_DIAGNOSTIC="
PATH_TRACING = re.compile(r"Path tracing on:\s*(.+\((?:CUDA|OptiX)\))")


def parse_diagnostic(log: str) -> dict[str, Any]:
    records = [
        json.loads(line.removeprefix(DIAGNOSTIC_PREFIX))
        for line in log.splitlines()
        if line.startswith(DIAGNOSTIC_PREFIX)
    ]
    if not records:
        raise ValueError("Cycles diagnostic did not emit a machine-readable record")
    return records[-1]


def parse_path_tracing_device(log: str) -> str:
    matches = PATH_TRACING.findall(log)
    if not matches:
        raise ValueError("Cycles debug log did not identify the path-tracing device")
    return matches[-1].strip()


def inspect_image(path: Path) -> dict[str, Any]:
    with Image.open(path) as image:
        image.load()
        rgb = image.convert("RGB")
        extrema = rgb.getextrema()
        deviation = ImageStat.Stat(rgb).stddev
        return {
            "width": image.width,
            "height": image.height,
            "mode": image.mode,
            "nonuniform": any(low != high for low, high in extrema),
            "channel_stddev": [round(value, 6) for value in deviation],
            "bytes": path.stat().st_size,
        }


def _gpu_record() -> dict[str, str]:
    result = subprocess.run(
        [
            "nvidia-smi",
            "--query-gpu=index,uuid,name,driver_version,memory.total",
            "--format=csv,noheader,nounits",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    rows = [row.strip() for row in result.stdout.splitlines() if row.strip()]
    if len(rows) != 1:
        raise RuntimeError(f"preflight requires exactly one visible GPU, got {len(rows)}")
    index, uuid, name, driver, memory_mib = [item.strip() for item in rows[0].split(",", 4)]
    return {
        "index": index,
        "uuid": uuid,
        "name": name,
        "driver_version": driver,
        "memory_total_mib": memory_mib,
    }


def run(args: argparse.Namespace) -> dict[str, Any]:
    workspace = args.workspace.resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    image_path = workspace / "cuda.png"
    diagnostic_path = workspace / "cuda-diagnostic.json"
    log_path = workspace / "cuda-debug.log"
    manifest_path = workspace / "preflight.json"
    diagnostic_script = Path(__file__).with_name("diagnose_cycles_device.py").resolve()
    command = [
        args.xvfb_run,
        "-a",
        str(args.blender.resolve()),
        "--factory-startup",
        "-b",
        "--debug-cycles",
        "--python-exit-code",
        "23",
        "--python",
        str(diagnostic_script),
        "--",
        "--backend",
        "CUDA",
        "--samples",
        str(args.samples),
        "--resolution",
        str(args.resolution),
        "--output",
        str(image_path),
        "--report",
        str(diagnostic_path),
    ]
    completed = subprocess.run(command, capture_output=True, text=True, timeout=args.timeout)
    log = completed.stdout + completed.stderr
    log_path.write_text(log, encoding="utf-8")

    report: dict[str, Any] = {
        "schema": "blender-driver-cycles-preflight/v1",
        "status": "failed",
        "backend": "CUDA",
        "command_exit_code": completed.returncode,
        "gpu": _gpu_record(),
        "samples": args.samples,
        "resolution": [args.resolution, args.resolution],
        "log": {"path": log_path.name, "bytes": log_path.stat().st_size},
    }
    try:
        diagnostic = parse_diagnostic(log)
        path_tracing_device = parse_path_tracing_device(log)
        selected = [device for device in diagnostic.get("devices", []) if device.get("use")]
        cpu_disabled = not any(
            device.get("type") == "CPU" and device.get("use")
            for device in diagnostic.get("devices", [])
        )
        valid = (
            completed.returncode == 0
            and diagnostic.get("status") == "rendered"
            and diagnostic.get("backend") == "CUDA"
            and diagnostic.get("scene_device") == "GPU"
            and cpu_disabled
            and len(selected) == 1
            and selected[0].get("type") == "CUDA"
            and path_tracing_device.endswith("(CUDA)")
            and image_path.is_file()
        )
        image = inspect_image(image_path) if image_path.is_file() else None
        valid = bool(valid and image and image["nonuniform"])
        report.update(
            {
                "status": "passed" if valid else "failed",
                "blender": diagnostic.get("blender"),
                "scene_device": diagnostic.get("scene_device"),
                "selected_devices": selected,
                "cpu_disabled": cpu_disabled,
                "path_tracing_device": path_tracing_device,
                "diagnostic": {
                    "path": diagnostic_path.name,
                    "bytes": diagnostic_path.stat().st_size,
                }
                if diagnostic_path.is_file()
                else None,
                "image": image,
            }
        )
    except (OSError, ValueError, json.JSONDecodeError) as error:
        report["error"] = f"{type(error).__name__}: {error}"
    manifest_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if report["status"] != "passed":
        raise RuntimeError(f"Cycles CUDA preflight failed; inspect {manifest_path}")
    return report


def _arguments(argv: Iterable[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run and verify Xvfb Cycles CUDA preflight")
    parser.add_argument("--blender", type=Path, default=Path("/opt/blender/blender"))
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--xvfb-run", default="xvfb-run")
    parser.add_argument("--samples", type=int, default=256)
    parser.add_argument("--resolution", type=int, default=512)
    parser.add_argument("--timeout", type=int, default=180)
    args = parser.parse_args(argv)
    if args.samples < 1 or not 64 <= args.resolution <= 2048 or args.timeout < 1:
        parser.error("samples/timeout must be positive and resolution must be 64..2048")
    return args


def main(argv: Iterable[str] | None = None) -> int:
    run(_arguments(argv))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
