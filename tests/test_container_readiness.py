from __future__ import annotations

import io
import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

SERVICE_URL = "http://127.0.0.1:18000"
HEALTH_URL = f"{SERVICE_URL}/health"


def load_readiness_module() -> ModuleType:
    path = Path(__file__).parents[1] / "scripts/check_container_readiness.py"
    specification = importlib.util.spec_from_file_location(
        "check_container_readiness", path
    )
    assert specification is not None and specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


check_container_readiness = load_readiness_module()


class JsonResponse(io.StringIO):
    def __enter__(self) -> JsonResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


def write_manifest(path: Path, **overrides: object) -> None:
    document = {
        "schema": "blender-driver-connection/v2",
        "environment_id": "env-ready",
        "state": "running",
        "service_url": SERVICE_URL,
        **overrides,
    }
    path.write_text(json.dumps(document), encoding="utf-8")


def mock_health(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> None:
    document = {
        "status": "ok",
        "environment_id": "env-ready",
        "state": "running",
        **overrides,
    }
    monkeypatch.setattr(
        check_container_readiness.urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: JsonResponse(json.dumps(document)),
    )


def test_readiness_requires_matching_manifest_and_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "connection.json"
    write_manifest(manifest)
    mock_health(monkeypatch)

    assert check_container_readiness.is_ready(manifest, SERVICE_URL)


@pytest.mark.parametrize(
    ("manifest_text", "expected_url"),
    [
        ("{", SERVICE_URL),
        ("[]", SERVICE_URL),
        (json.dumps({"schema": "wrong"}), SERVICE_URL),
    ],
)
def test_readiness_rejects_malformed_manifest(
    tmp_path: Path, manifest_text: str, expected_url: str
) -> None:
    manifest = tmp_path / "connection.json"
    manifest.write_text(manifest_text, encoding="utf-8")

    assert not check_container_readiness.is_ready(manifest, expected_url)


@pytest.mark.parametrize(
    "overrides",
    [
        {"service_url": "http://wrong"},
        {"state": "failed"},
    ],
)
def test_readiness_rejects_wrong_manifest_state_or_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, object],
) -> None:
    manifest = tmp_path / "connection.json"
    write_manifest(manifest, **overrides)
    mock_health(monkeypatch)

    assert not check_container_readiness.is_ready(manifest, SERVICE_URL)


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "failed"},
        {"state": "failed"},
        {"environment_id": "env-other"},
    ],
)
def test_readiness_rejects_wrong_health_identity_or_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, object],
) -> None:
    manifest = tmp_path / "connection.json"
    write_manifest(manifest)
    mock_health(monkeypatch, **overrides)

    assert not check_container_readiness.is_ready(manifest, SERVICE_URL)
