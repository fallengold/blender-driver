from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path

import pytest


REPOSITORY = Path(__file__).parents[1]
RUN_CONTAINER = REPOSITORY / "scripts/run-container"


@pytest.fixture
def captured_docker(tmp_path: Path) -> tuple[dict[str, str], Path]:
    binary = tmp_path / "bin/docker"
    readiness = tmp_path / "bin/uv"
    capture = tmp_path / "docker-arguments"
    binary.parent.mkdir()
    binary.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "command=$1\n"
        "shift\n"
        "case \"${command}\" in\n"
        "  run)\n"
        "    printf 'run\\0' > \"${DOCKER_ARGUMENT_CAPTURE}\"\n"
        "    printf '%s\\0' \"$@\" >> \"${DOCKER_ARGUMENT_CAPTURE}\"\n"
        "    if [[ \"${DOCKER_FAKE_MODE:-healthy}\" == run_failure ]]; then\n"
        "      printf 'fake port conflict\\n' >&2\n"
        "      exit 125\n"
        "    fi\n"
        "    if [[ \" $* \" == *' --detach '* ]]; then\n"
        "      cidfile=''\n"
        "      previous=''\n"
        "      for argument in \"$@\"; do\n"
        "        if [[ \"${previous}\" == --cidfile ]]; then cidfile=${argument}; fi\n"
        "        previous=${argument}\n"
        "      done\n"
        "      printf 'fake-container-id\\n' > \"${cidfile}\"\n"
        "      if [[ \"${DOCKER_FAKE_MODE:-healthy}\" == run_blocked ]]; then\n"
        "        printf 'ready\\n' > \"${DOCKER_CID_READY_CAPTURE}\"\n"
        "        while :; do :; done\n"
        "      fi\n"
        "      if [[ \"${DOCKER_FAKE_MODE:-healthy}\" =~ ^(healthy|health_timeout)$ ]]; then\n"
        "        mkdir -p \"${DOCKER_FAKE_WORKSPACE}/trace\"\n"
        "        printf '{\"service_url\":\"http://127.0.0.1\"}\\n' > \"${DOCKER_FAKE_WORKSPACE}/trace/connection.json\"\n"
        "      fi\n"
        "      printf 'fake-container-id\\n'\n"
        "    fi\n"
        "    ;;\n"
        "  inspect)\n"
        "    [[ \"${DOCKER_FAKE_MODE:-healthy}\" != early_exit ]]\n"
        "    printf 'true\\n'\n"
        "    ;;\n"
        "  logs) printf 'fake container log\\n' ;;\n"
        "  stop) printf 'stopped\\n' > \"${DOCKER_STOP_CAPTURE}\" ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    binary.chmod(0o755)
    readiness.write_text(
        "#!/usr/bin/env bash\n"
        "[[ \"${DOCKER_FAKE_MODE:-healthy}\" == healthy ]]\n",
        encoding="utf-8",
    )
    readiness.chmod(0o755)
    blender = tmp_path / "blender/blender"
    blender.parent.mkdir()
    blender.write_text("#!/bin/sh\n", encoding="utf-8")
    blender.chmod(0o755)
    environment = os.environ.copy()
    environment["PATH"] = f"{binary.parent}:{environment['PATH']}"
    environment["DOCKER_ARGUMENT_CAPTURE"] = str(capture)
    environment["DOCKER_STOP_CAPTURE"] = str(tmp_path / "docker-stop")
    environment["DOCKER_CID_READY_CAPTURE"] = str(tmp_path / "docker-cid-ready")
    environment["BLENDER_DIR"] = str(blender.parent)
    return environment, capture


def run_container(
    tmp_path: Path,
    captured_docker: tuple[dict[str, str], Path],
    *,
    gpus: str | None = None,
    detach: str | None = None,
) -> list[str]:
    environment, capture = captured_docker
    workspace = tmp_path / "workspace"
    environment["DOCKER_FAKE_WORKSPACE"] = str(workspace)
    if gpus is not None:
        environment["BLENDER_DRIVER_GPUS"] = gpus
    else:
        environment.pop("BLENDER_DRIVER_GPUS", None)
    if detach is not None:
        environment["BLENDER_DRIVER_DETACH"] = detach
    else:
        environment.pop("BLENDER_DRIVER_DETACH", None)
    subprocess.run(
        [RUN_CONTAINER, workspace],
        cwd=REPOSITORY,
        env=environment,
        check=True,
    )
    return [
        argument.decode()
        for argument in capture.read_bytes().split(b"\0")
        if argument
    ]


def test_container_defaults_to_cpu_without_gpu_runtime_argument(
    tmp_path: Path, captured_docker: tuple[dict[str, str], Path]
) -> None:
    arguments = run_container(tmp_path, captured_docker)

    assert arguments[0] == "run"
    assert "--gpus" not in arguments


def test_container_defaults_to_document_recovery_on_dedicated_tmpfs(
    tmp_path: Path, captured_docker: tuple[dict[str, str], Path]
) -> None:
    arguments = run_container(tmp_path, captured_docker)

    assert "/run/blender-driver-checkpoints:rw,noexec,nosuid,nodev,size=1g,mode=1777" in arguments
    policy = arguments.index("--code-error-recovery")
    root = arguments.index("--checkpoint-root")
    assert arguments[policy + 1] == "document"
    assert arguments[root + 1] == "/run/blender-driver-checkpoints"


def test_container_can_disable_document_recovery_and_checkpoint_mount(
    tmp_path: Path, captured_docker: tuple[dict[str, str], Path]
) -> None:
    environment, _capture = captured_docker
    environment["BLENDER_DRIVER_CODE_ERROR_RECOVERY"] = "none"

    arguments = run_container(tmp_path, captured_docker)

    assert arguments[arguments.index("--code-error-recovery") + 1] == "none"
    assert "--checkpoint-root" not in arguments
    assert not any("blender-driver-checkpoints" in argument for argument in arguments)


def test_container_forwards_checkpoint_tmpfs_capacity(
    tmp_path: Path, captured_docker: tuple[dict[str, str], Path]
) -> None:
    environment, _capture = captured_docker
    environment["BLENDER_DRIVER_CHECKPOINT_TMPFS_SIZE"] = "3g"

    arguments = run_container(tmp_path, captured_docker)

    assert "/run/blender-driver-checkpoints:rw,noexec,nosuid,nodev,size=3g,mode=1777" in arguments


def test_container_rejects_invalid_code_recovery_policy(
    tmp_path: Path, captured_docker: tuple[dict[str, str], Path]
) -> None:
    environment, capture = captured_docker
    environment["BLENDER_DRIVER_CODE_ERROR_RECOVERY"] = "sometimes"

    result = subprocess.run(
        [RUN_CONTAINER, tmp_path / "workspace"],
        cwd=REPOSITORY,
        env=environment,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 2
    assert result.stderr == "BLENDER_DRIVER_CODE_ERROR_RECOVERY must be document or none\n"
    assert capture.exists() is False


@pytest.mark.parametrize(
    "arguments",
    [
        ["--code-error-recovery", "none"],
        ["--code-error-recovery=none"],
        ["--checkpoint-root", "/tmp/checkpoints"],
        ["--checkpoint-root=/tmp/checkpoints"],
    ],
)
def test_container_rejects_cli_overrides_of_mount_coupled_recovery_options(
    tmp_path: Path,
    captured_docker: tuple[dict[str, str], Path],
    arguments: list[str],
) -> None:
    environment, capture = captured_docker

    result = subprocess.run(
        [RUN_CONTAINER, tmp_path / "workspace", *arguments],
        cwd=REPOSITORY,
        env=environment,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 2
    assert "is managed by BLENDER_DRIVER_CODE_ERROR_RECOVERY" in result.stderr
    assert capture.exists() is False


@pytest.mark.parametrize("selection", ["all", "device=0", "device=0,1"])
def test_container_forwards_gpu_selection_as_one_docker_argument(
    tmp_path: Path,
    captured_docker: tuple[dict[str, str], Path],
    selection: str,
) -> None:
    arguments = run_container(tmp_path, captured_docker, gpus=selection)

    index = arguments.index("--gpus")
    assert arguments[index + 1] == selection
    assert arguments.count("--gpus") == 1


def test_container_can_detach_from_a_short_lived_orchestrator_shell(
    tmp_path: Path, captured_docker: tuple[dict[str, str], Path]
) -> None:
    arguments = run_container(tmp_path, captured_docker, detach="1")

    assert arguments[:2] == ["run", "--detach"]


def test_detached_container_rejects_stale_connection_manifest(
    tmp_path: Path, captured_docker: tuple[dict[str, str], Path]
) -> None:
    environment, capture = captured_docker
    workspace = tmp_path / "workspace"
    manifest = workspace / "trace/connection.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("{}\n", encoding="utf-8")
    environment["BLENDER_DRIVER_DETACH"] = "1"
    environment["DOCKER_FAKE_WORKSPACE"] = str(workspace)

    result = subprocess.run(
        [RUN_CONTAINER, workspace],
        cwd=REPOSITORY,
        env=environment,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 2
    assert "refusing detached launch with existing manifest" in result.stderr
    assert not capture.exists()


def test_detached_container_reports_early_exit_before_readiness(
    tmp_path: Path, captured_docker: tuple[dict[str, str], Path]
) -> None:
    environment, _ = captured_docker
    workspace = tmp_path / "workspace"
    environment.update(
        BLENDER_DRIVER_DETACH="1",
        DOCKER_FAKE_MODE="early_exit",
        DOCKER_FAKE_WORKSPACE=str(workspace),
    )

    result = subprocess.run(
        [RUN_CONTAINER, workspace],
        cwd=REPOSITORY,
        env=environment,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "exited before readiness" in result.stderr


def test_detached_container_propagates_docker_start_failure(
    tmp_path: Path, captured_docker: tuple[dict[str, str], Path]
) -> None:
    environment, _ = captured_docker
    workspace = tmp_path / "workspace"
    environment.update(
        BLENDER_DRIVER_DETACH="1",
        DOCKER_FAKE_MODE="run_failure",
        DOCKER_FAKE_WORKSPACE=str(workspace),
    )

    result = subprocess.run(
        [RUN_CONTAINER, workspace],
        cwd=REPOSITORY,
        env=environment,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "fake port conflict" in result.stderr
    assert "detached container failed to start" in result.stderr


def test_detached_container_stops_after_readiness_timeout(
    tmp_path: Path, captured_docker: tuple[dict[str, str], Path]
) -> None:
    environment, _ = captured_docker
    workspace = tmp_path / "workspace"
    stop_capture = Path(environment["DOCKER_STOP_CAPTURE"])
    environment.update(
        BLENDER_DRIVER_DETACH="1",
        BLENDER_DRIVER_START_TIMEOUT="1",
        DOCKER_FAKE_MODE="timeout",
        DOCKER_FAKE_WORKSPACE=str(workspace),
    )

    result = subprocess.run(
        [RUN_CONTAINER, workspace],
        cwd=REPOSITORY,
        env=environment,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "readiness timed out after 1s" in result.stderr
    assert stop_capture.read_text(encoding="utf-8") == "stopped\n"


def test_detached_container_requires_health_after_manifest(
    tmp_path: Path, captured_docker: tuple[dict[str, str], Path]
) -> None:
    environment, _ = captured_docker
    workspace = tmp_path / "workspace"
    stop_capture = Path(environment["DOCKER_STOP_CAPTURE"])
    environment.update(
        BLENDER_DRIVER_DETACH="1",
        BLENDER_DRIVER_START_TIMEOUT="1",
        DOCKER_FAKE_MODE="health_timeout",
        DOCKER_FAKE_WORKSPACE=str(workspace),
    )

    result = subprocess.run(
        [RUN_CONTAINER, workspace],
        cwd=REPOSITORY,
        env=environment,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert (workspace / "trace/connection.json").is_file()
    assert "readiness timed out after 1s" in result.stderr
    assert stop_capture.read_text(encoding="utf-8") == "stopped\n"


def test_detached_container_stops_when_launcher_is_terminated(
    tmp_path: Path, captured_docker: tuple[dict[str, str], Path]
) -> None:
    environment, _ = captured_docker
    workspace = tmp_path / "workspace"
    stop_capture = Path(environment["DOCKER_STOP_CAPTURE"])
    cid_ready = Path(environment["DOCKER_CID_READY_CAPTURE"])
    environment.update(
        BLENDER_DRIVER_DETACH="1",
        BLENDER_DRIVER_START_TIMEOUT="30",
        DOCKER_FAKE_MODE="run_blocked",
        DOCKER_FAKE_WORKSPACE=str(workspace),
    )

    process = subprocess.Popen(
        [RUN_CONTAINER, workspace],
        cwd=REPOSITORY,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    for _ in range(100):
        if cid_ready.exists():
            break
        time.sleep(0.01)
    else:
        process.kill()
        pytest.fail("fake Docker did not write the cidfile")

    process.send_signal(signal.SIGTERM)
    process.communicate(timeout=3)

    assert process.returncode == 143
    assert stop_capture.read_text(encoding="utf-8") == "stopped\n"


def test_detached_container_fails_fast_without_uv(
    tmp_path: Path, captured_docker: tuple[dict[str, str], Path]
) -> None:
    environment, capture = captured_docker
    workspace = tmp_path / "workspace"
    (tmp_path / "bin/uv").unlink()
    environment["BLENDER_DRIVER_DETACH"] = "1"
    environment["PATH"] = f"{tmp_path / 'bin'}:/usr/bin:/bin"

    result = subprocess.run(
        [RUN_CONTAINER, workspace],
        cwd=REPOSITORY,
        env=environment,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 2
    assert result.stderr == "detached launch requires uv on PATH\n"
    assert not capture.exists()


def test_container_rejects_invalid_start_timeout(
    tmp_path: Path, captured_docker: tuple[dict[str, str], Path]
) -> None:
    environment, _ = captured_docker
    environment["BLENDER_DRIVER_START_TIMEOUT"] = "0.5"

    result = subprocess.run(
        [RUN_CONTAINER, tmp_path / "workspace"],
        cwd=REPOSITORY,
        env=environment,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 2
    assert result.stderr == (
        "BLENDER_DRIVER_START_TIMEOUT must be a positive integer\n"
    )


def test_container_rejects_invalid_detach_value(
    tmp_path: Path, captured_docker: tuple[dict[str, str], Path]
) -> None:
    environment, _ = captured_docker
    environment["BLENDER_DRIVER_DETACH"] = "yes"

    result = subprocess.run(
        [RUN_CONTAINER, tmp_path / "workspace"],
        cwd=REPOSITORY,
        env=environment,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 2
    assert result.stderr == "BLENDER_DRIVER_DETACH must be 0 or 1\n"


def test_dockerfile_installs_nvidia_dispatch_manifests() -> None:
    dockerfile = (REPOSITORY / "Dockerfile").read_text(encoding="utf-8")

    assert "NVIDIA_DRIVER_CAPABILITIES=all" in dockerfile
    for filename in ("10_nvidia.json", "nvidia_icd.json", "nvidia_layers.json"):
        assert f"COPY docker/{filename} " in dockerfile
        assert (REPOSITORY / "docker" / filename).is_file()


BUILD_CONTAINER = REPOSITORY / "scripts/build-container"


@pytest.mark.parametrize(
    ("base_env", "uv_env", "expected_present", "expected_absent"),
    [
        (None, None, (), ("BASE_IMAGE=", "UV_IMAGE=")),
        ("custom/ubuntu:24.04", None, ("BASE_IMAGE=custom/ubuntu:24.04",), ("UV_IMAGE=",)),
        (None, "custom/uv:0.9.26", ("UV_IMAGE=custom/uv:0.9.26",), ("BASE_IMAGE=",)),
        (
            "custom/ubuntu:24.04",
            "custom/uv:0.9.26",
            ("BASE_IMAGE=custom/ubuntu:24.04", "UV_IMAGE=custom/uv:0.9.26"),
            (),
        ),
        ("", "", (), ("BASE_IMAGE=", "UV_IMAGE=")),
    ],
)
def test_build_container_forwards_only_nonempty_image_overrides(
    tmp_path: Path,
    base_env: str | None,
    uv_env: str | None,
    expected_present: tuple[str, ...],
    expected_absent: tuple[str, ...],
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    capture = tmp_path / "build-args"
    fake_docker = bin_dir / "docker"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "printf '%s\\0' \"$@\" > \"${DOCKER_BUILD_CAPTURE}\"\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["DOCKER_BUILD_CAPTURE"] = str(capture)
    env.pop("BLENDER_DRIVER_BASE_IMAGE", None)
    env.pop("BLENDER_DRIVER_UV_IMAGE", None)
    if base_env is not None:
        env["BLENDER_DRIVER_BASE_IMAGE"] = base_env
    if uv_env is not None:
        env["BLENDER_DRIVER_UV_IMAGE"] = uv_env

    subprocess.run([BUILD_CONTAINER], cwd=REPOSITORY, env=env, check=True)
    args = [item.decode() for item in capture.read_bytes().split(b"\0") if item]

    assert args[:2] == ["buildx", "build"]
    build_arg_values = [
        args[idx + 1] for idx, value in enumerate(args) if value == "--build-arg"
    ]
    for item in expected_present:
        assert item in build_arg_values, build_arg_values
    for prefix in expected_absent:
        assert not any(val.startswith(prefix) for val in build_arg_values), build_arg_values
