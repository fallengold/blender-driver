"""Opt-in native Blender regression; no model service is needed."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess

import pytest


@pytest.mark.skipif(
    os.environ.get("BLENDER_INTEGRATION") != "1",
    reason="set BLENDER_INTEGRATION=1 to run native Blender resource recovery",
)
def test_parent_relative_resources_survive_recovery_and_checkpoint_cleanup(tmp_path):
    executable = os.environ.get("BLENDER_EXECUTABLE", "blender")
    helper = Path(__file__).parent / "blender" / "parent_relative_recovery.py"
    source = Path(__file__).parents[1] / "src" / "blender_driver" / "blender_runtime.py"
    for phase in ("produce", "reopen"):
        result = subprocess.run(
            [executable, "--background", "--factory-startup", "--python-exit-code", "1",
             "--python", str(helper), "--", phase, str(tmp_path), str(source)],
            capture_output=True, text=True, timeout=180,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"RESOURCE_RECOVERY_OK {phase}" in result.stdout
