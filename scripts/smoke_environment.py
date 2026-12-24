#!/usr/bin/env python3
from __future__ import annotations

import argparse
from pathlib import Path

from environment_client import load_connection, request_json


def main() -> int:
    parser = argparse.ArgumentParser(description="Smoke an already-running Blender service")
    parser.add_argument("connection", type=Path)
    args = parser.parse_args()
    service_url = str(load_connection(args.connection)["service_url"])
    health = request_json(service_url, "GET", "health")
    if health.get("state") != "running":
        raise RuntimeError(f"service is not running: {health.get('state')!r}")
    request_json(service_url, "GET", "scene")
    restored = request_json(
        service_url,
        "POST",
        "execute",
        {
            "code": "print('blender-driver-smoke')",
            "restore_after_execution": True,
        },
    )
    if restored.get("scene_effect") != "restored":
        raise RuntimeError("document restore smoke did not report a restored scene")
    print("Blender Driver service smoke passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
