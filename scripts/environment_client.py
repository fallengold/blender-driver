#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import urllib.request
from pathlib import Path
from typing import Any


def load_connection(path: Path) -> dict[str, Any]:
    document = json.loads(path.read_text(encoding="utf-8"))
    if document.get("schema") != "blender-driver-connection/v2":
        raise ValueError("unsupported Blender Driver connection manifest")
    return document


def request_json(
    base_url: str, method: str, path: str, body: dict[str, Any] | None = None
) -> dict[str, Any]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/{path.lstrip('/')}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    with urllib.request.urlopen(request, timeout=900) as response:
        document = json.load(response)
    if not isinstance(document, dict):
        raise ValueError("service response must be an object")
    return document


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Development client for one Blender service")
    parser.add_argument("connection", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("health")
    commands.add_parser("scene")
    execute = commands.add_parser("execute")
    source = execute.add_mutually_exclusive_group(required=True)
    source.add_argument("--code")
    source.add_argument("--file-path")
    execute.add_argument("--restore", action="store_true")
    action = commands.add_parser("desktop-action")
    action.add_argument("actions", help="JSON array of XTEST actions")
    commands.add_parser("stop")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    connection = load_connection(args.connection)
    service_url = str(connection["service_url"])
    if args.command == "health":
        result = request_json(service_url, "GET", "health")
    elif args.command == "scene":
        result = request_json(service_url, "GET", "scene")
    elif args.command == "execute":
        result = request_json(
            service_url,
            "POST",
            "execute",
            {
                "code": args.code,
                "file_path": args.file_path,
                "restore_after_execution": args.restore,
            },
        )
    elif args.command == "desktop-action":
        actions = json.loads(args.actions)
        if not isinstance(actions, list):
            raise ValueError("actions must be a JSON array")
        result = request_json(service_url, "POST", "desktop/action", {"actions": actions})
    else:
        result = request_json(service_url, "POST", "stop", {"reason": "client_requested"})
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
