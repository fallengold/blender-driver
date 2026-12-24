from __future__ import annotations

from pathlib import Path

import pytest

from blender_driver import cli


def test_run_cli_uses_managed_xtest_desktop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = []

    class FakeSupervisor:
        def __init__(self, config) -> None:
            captured.append(config)

        async def run(self) -> int:
            return 0

    monkeypatch.setattr(cli, "EnvironmentSupervisor", FakeSupervisor)

    with pytest.raises(SystemExit) as exit_info:
        cli.main(
            [
                "run",
                "--workspace",
                str(tmp_path / "workspace"),
                "--blender",
                str(tmp_path / "blender"),
                "--render-policy",
                "cycles_only",
            ]
        )

    assert exit_info.value.code == 0
    assert captured[0].blender == tmp_path / "blender"
    assert captured[0].render_policy == "cycles_only"
    assert captured[0].code_error_recovery == "document"
    assert captured[0].command_timeout_seconds == 900
    assert captured[0].checkpoint_root is None
    assert captured[0].desktop_input is True


def test_run_cli_can_disable_desktop_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = []

    class FakeSupervisor:
        def __init__(self, config) -> None:
            captured.append(config)

        async def run(self) -> int:
            return 0

    monkeypatch.setattr(cli, "EnvironmentSupervisor", FakeSupervisor)

    with pytest.raises(SystemExit) as exit_info:
        cli.main(
            [
                "run",
                "--workspace",
                str(tmp_path / "workspace"),
                "--blender",
                str(tmp_path / "blender"),
                "--no-desktop-input",
            ]
        )

    assert exit_info.value.code == 0
    assert captured[0].desktop_input is False


def test_run_cli_maps_explicit_code_recovery_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = []

    class FakeSupervisor:
        def __init__(self, config) -> None:
            captured.append(config)

        async def run(self) -> int:
            return 0

    monkeypatch.setattr(cli, "EnvironmentSupervisor", FakeSupervisor)

    with pytest.raises(SystemExit) as exit_info:
        cli.main(
            [
                "run",
                "--workspace",
                str(tmp_path / "workspace"),
                "--blender",
                str(tmp_path / "blender"),
                "--code-error-recovery",
                "none",
                "--checkpoint-root",
                str(tmp_path / "checkpoints"),
                "--command-timeout-seconds",
                "7200",
                "--owner-fd",
                "37",
            ]
        )

    assert exit_info.value.code == 0
    assert captured[0].code_error_recovery == "none"
    assert captured[0].command_timeout_seconds == 7200
    assert captured[0].owner_fd == 37
    assert captured[0].checkpoint_root == tmp_path / "checkpoints"


def test_run_cli_requires_blender_path(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["run", "--workspace", str(tmp_path / "workspace")])

    assert exit_info.value.code == 2
