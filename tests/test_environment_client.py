from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


@pytest.fixture
def client_module():
    path = Path(__file__).parents[1] / "scripts/environment_client.py"
    spec = importlib.util.spec_from_file_location("environment_client", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_load_connection_accepts_role_neutral_manifest(client_module, tmp_path: Path) -> None:
    path = tmp_path / "connection.json"
    path.write_text(
        json.dumps(
            {
                "schema": "blender-driver-connection/v2",
                "service_url": "http://127.0.0.1:8000",
            }
        )
    )

    assert client_module.load_connection(path)["service_url"] == "http://127.0.0.1:8000"


def test_load_connection_rejects_obsolete_manifest(client_module, tmp_path: Path) -> None:
    path = tmp_path / "connection.json"
    path.write_text(json.dumps({"schema": "blender-driver-connection/v1"}))

    with pytest.raises(ValueError, match="unsupported"):
        client_module.load_connection(path)


def test_parser_exposes_only_role_neutral_service_commands(client_module) -> None:
    parser = client_module.build_parser()

    execute = parser.parse_args(["connection.json", "execute", "--code", "print(1)"])
    stop = parser.parse_args(["connection.json", "stop"])

    assert execute.command == "execute"
    assert stop.command == "stop"
