#!/usr/bin/env python3
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def is_ready(manifest_path: Path, expected_service_url: str) -> bool:
    manifest = _read_json(manifest_path)
    if manifest is None:
        return False
    if manifest.get("schema") != "blender-driver-connection/v2":
        return False
    if manifest.get("service_url") != expected_service_url:
        return False
    if manifest.get("state") != "running":
        return False

    health_url = f"{expected_service_url.rstrip('/')}/health"
    try:
        with urllib.request.urlopen(health_url, timeout=1) as response:
            health = json.load(response)
    except (
        OSError,
        UnicodeError,
        ValueError,
        urllib.error.HTTPError,
        urllib.error.URLError,
    ):
        return False

    return bool(
        isinstance(health, dict)
        and health.get("status") == "ok"
        and health.get("state") == "running"
        and health.get("environment_id") == manifest.get("environment_id")
    )


def main() -> int:
    if len(sys.argv) != 3:
        print(
            "usage: check_container_readiness.py MANIFEST EXPECTED_SERVICE_URL",
            file=sys.stderr,
        )
        return 2
    return 0 if is_ready(Path(sys.argv[1]), sys.argv[2]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
