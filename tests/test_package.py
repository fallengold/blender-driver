from blender_driver import __version__
import asyncio
import json
from types import SimpleNamespace

import pytest

from blender_driver.cli import build_parser, main


def test_package_version() -> None:
    assert __version__ == "0.1.0"


def test_cli_has_stable_program_name() -> None:
    assert build_parser().prog == "blender-driver"


def test_cli_without_command_prints_help(capsys: pytest.CaptureFixture[str]) -> None:
    main([])
    assert "usage: blender-driver" in capsys.readouterr().out


def test_cli_status_prints_active_environment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "blender_driver.cli.active_environment", lambda state_dir: {"state": "producing"}
    )

    main(["status", "--state-dir", "/tmp/state"])

    assert json.loads(capsys.readouterr().out) == {"state": "producing"}


def test_cli_stop_forwards_reason(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = []
    monkeypatch.setattr(
        "blender_driver.cli.request_stop",
        lambda state_dir, reason: calls.append((state_dir, reason)) or {"state": "terminating"},
    )

    main(["stop", "--state-dir", "/tmp/state", "--reason", "done"])

    assert calls[0][1] == "done"
    assert json.loads(capsys.readouterr().out) == {"state": "terminating"}


def test_cli_run_builds_config_and_returns_supervisor_exit(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configs = []

    class Supervisor:
        def __init__(self, config) -> None:
            configs.append(config)

        async def run(self) -> int:
            return 7

    monkeypatch.setattr("blender_driver.cli.EnvironmentSupervisor", Supervisor)

    with pytest.raises(SystemExit) as exit_info:
        main(
            [
                "run",
                "--workspace",
                str(tmp_path),
                "--blender",
                str(tmp_path / "blender"),
                "--port",
                "8123",
                "--environment-id",
                "env-cli",
            ]
        )

    assert exit_info.value.code == 7
    assert configs[0].workspace == tmp_path
    assert configs[0].blender == tmp_path / "blender"
    assert configs[0].port == 8123


def test_cli_run_maps_keyboard_interrupt_to_130(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(coro) -> int:
        coro.close()
        raise KeyboardInterrupt

    monkeypatch.setattr(asyncio, "run", interrupted)
    monkeypatch.setattr(
        "blender_driver.cli.EnvironmentSupervisor",
        lambda config: SimpleNamespace(run=lambda: asyncio.sleep(0)),
    )

    with pytest.raises(SystemExit) as exit_info:
        main(
            [
                "run",
                "--workspace",
                str(tmp_path),
                "--blender",
                str(tmp_path / "blender"),
            ]
        )

    assert exit_info.value.code == 130
