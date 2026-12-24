from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]


def load_diagnostic() -> ModuleType:
    path = ROOT / "scripts/diagnose_cycles_device.py"
    spec = importlib.util.spec_from_file_location("diagnose_cycles_device", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_blender_arguments_returns_only_arguments_after_separator() -> None:
    diagnostic = load_diagnostic()
    assert diagnostic.blender_arguments(["blender", "-b"]) == []
    assert diagnostic.blender_arguments(["blender", "-b", "--", "--backend", "OPTIX"]) == [
        "--backend",
        "OPTIX",
    ]


def test_parse_args_validates_bounded_workload() -> None:
    diagnostic = load_diagnostic()
    args = diagnostic.parse_args([])
    assert (args.backend, args.samples, args.resolution) == ("CUDA", 64, 256)

    with pytest.raises(SystemExit, match="2"):
        diagnostic.parse_args(["--samples", "0"])
    with pytest.raises(SystemExit, match="2"):
        diagnostic.parse_args(["--resolution", "4096"])


def test_device_record_and_emit_are_machine_readable(tmp_path: Path, capsys) -> None:
    diagnostic = load_diagnostic()
    device = SimpleNamespace(id="CUDA_0", name="H100", type="CUDA", use=True)
    assert diagnostic.device_record(device) == {
        "id": "CUDA_0",
        "name": "H100",
        "type": "CUDA",
        "use": True,
    }

    report_path = tmp_path / "report.json"
    diagnostic.emit({"status": "rendered", "backend": "CUDA"}, report_path)
    line = capsys.readouterr().out.strip()
    assert line.startswith(diagnostic.REPORT_PREFIX)
    assert json.loads(line.removeprefix(diagnostic.REPORT_PREFIX)) == {
        "backend": "CUDA",
        "status": "rendered",
    }
    assert json.loads(report_path.read_text(encoding="utf-8")) == {
        "backend": "CUDA",
        "status": "rendered",
    }
