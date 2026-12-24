from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from blender_driver.service import EnvironmentService
from blender_driver.state import EnvironmentState
from blender_driver.supervisor import (
    EnvironmentLease,
    EnvironmentSupervisor,
    RunConfig,
    SupervisorError,
    _terminate_process_group,
    active_environment,
    request_stop,
)


_RunConfig = RunConfig


def RunConfig(*args, **kwargs):  # type: ignore[misc]
    kwargs.setdefault("blender", Path("/test/blender"))
    return _RunConfig(*args, **kwargs)


def test_environment_lease_refuses_second_owner(tmp_path: Path) -> None:
    first = EnvironmentLease(tmp_path)
    second = EnvironmentLease(tmp_path)
    first.acquire()
    try:
        with pytest.raises(SupervisorError, match="already managed"):
            second.acquire()
    finally:
        first.release()


def test_child_environment_drops_host_pollution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DISPLAY", ":7")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-7")
    monkeypatch.setenv("PYTHONPATH", "/opt/ros/python")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/ros/lib")
    monkeypatch.setenv("ROS_DISTRO", "humble")
    monkeypatch.setenv("HTTP_PROXY", "socks://127.0.0.1:7897")
    supervisor = EnvironmentSupervisor(
        RunConfig(
            workspace=tmp_path / "workspace",
            state_dir=tmp_path / "state",
            environment_id="env-test",
            checkpoint_root=tmp_path / "checkpoints",
        )
    )
    supervisor.runtime_root.mkdir(parents=True)
    environment = supervisor._child_environment(12345)
    assert environment["DISPLAY"] == ":7"
    assert environment["WAYLAND_DISPLAY"] == ""
    assert environment["XDG_SESSION_TYPE"] == "x11"
    for name in ("PYTHONPATH", "LD_LIBRARY_PATH", "ROS_DISTRO", "HTTP_PROXY"):
        assert name not in environment
    assert environment["BLENDER_DRIVER_CODE_ERROR_RECOVERY"] == "document"
    assert environment["BLENDER_DRIVER_RENDER_POLICY"] == "any"
    assert environment["BLENDER_DRIVER_CHECKPOINT_DIR"] == str(supervisor.checkpoint_dir)
    assert supervisor.checkpoint_dir.stat().st_mode & 0o777 == 0o700


def test_none_recovery_does_not_create_or_expose_checkpoint_directory(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace-none"
    supervisor = EnvironmentSupervisor(
        RunConfig(
            workspace=workspace,
            state_dir=tmp_path / "state-none",
            environment_id="env-none",
            code_error_recovery="none",
            checkpoint_root=workspace / "unused-checkpoints",
        )
    )
    supervisor.runtime_root.mkdir(parents=True)

    environment = supervisor._child_environment(12346)

    assert environment["BLENDER_DRIVER_CODE_ERROR_RECOVERY"] == "none"
    assert "BLENDER_DRIVER_CHECKPOINT_DIR" not in environment
    assert supervisor.checkpoint_dir.exists() is False


def test_document_recovery_reaps_only_its_environment_checkpoint(
    tmp_path: Path,
) -> None:
    checkpoint_root = tmp_path / "checkpoints"
    supervisor = EnvironmentSupervisor(
        RunConfig(
            workspace=tmp_path / "workspace-reap",
            state_dir=tmp_path / "state-reap",
            environment_id="env-reap",
            checkpoint_root=checkpoint_root,
        )
    )
    stale = supervisor.checkpoint_dir
    stale.mkdir(parents=True)
    (stale / "execute-0.blend").write_bytes(b"BLENDER-stale")
    other_scope = checkpoint_root / "env-other"
    other_scope.mkdir()
    (other_scope / "must-remain").write_text("other state", encoding="utf-8")
    supervisor.runtime_root.mkdir(parents=True)

    supervisor._child_environment(12347)

    assert stale.is_dir()
    assert not (stale / "execute-0.blend").exists()
    assert supervisor.checkpoint_dir.is_dir()
    assert (other_scope / "must-remain").is_file()


def test_supervisor_rejects_invalid_recovery_policy_and_workspace_checkpoint(
    tmp_path: Path,
) -> None:
    with pytest.raises(SupervisorError, match="unsupported code error recovery"):
        EnvironmentSupervisor(
            RunConfig(
                workspace=tmp_path / "workspace-invalid",
                state_dir=tmp_path / "state-invalid",
                environment_id="env-invalid",
                code_error_recovery="invalid",
            )
        )

    workspace = tmp_path / "workspace-overlap"
    with pytest.raises(SupervisorError, match="outside the Workspace"):
        EnvironmentSupervisor(
            RunConfig(
                workspace=workspace,
                state_dir=tmp_path / "state-overlap",
                environment_id="env-overlap",
                checkpoint_root=workspace / "private",
            )
        )


def test_advertised_url_is_independent_from_bind_address(tmp_path: Path) -> None:
    supervisor = EnvironmentSupervisor(
        RunConfig(
            workspace=tmp_path / "workspace",
            state_dir=tmp_path / "state",
            host="0.0.0.0",
            port=8000,
            advertise_base_url="https://sandbox.example.test/env-1/",
            environment_id="env-test",
        )
    )

    assert supervisor._advertised_base_url(8000) == "https://sandbox.example.test/env-1"


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_supervisor_signal_handler_requests_async_shutdown(
    tmp_path: Path, signum: signal.Signals
) -> None:
    supervisor = EnvironmentSupervisor(
        RunConfig(
            workspace=tmp_path / "workspace",
            state_dir=tmp_path / "state",
            environment_id="env-test",
        )
    )
    supervisor._signal_event = asyncio.Event()

    supervisor._handle_signal(signum, None)

    assert supervisor._received_signal == signum
    assert supervisor._signal_event.is_set()


@pytest.mark.parametrize(
    "environment_id",
    [".", "..", "../escape", "nested/env", "nested\\env", " bad", "a" * 129],
)
def test_supervisor_rejects_unsafe_explicit_environment_id(
    tmp_path: Path, environment_id: str
) -> None:
    with pytest.raises(SupervisorError, match="environment_id"):
        EnvironmentSupervisor(
            RunConfig(
                workspace=tmp_path / "workspace",
                state_dir=tmp_path / "state",
                environment_id=environment_id,
            )
        )


def test_supervisor_runtime_root_stays_under_environment_state_dir(tmp_path: Path) -> None:
    supervisor = EnvironmentSupervisor(
        RunConfig(
            workspace=tmp_path / "workspace",
            state_dir=tmp_path / "state",
            environment_id="env.safe-1",
        )
    )

    assert supervisor.runtime_root.resolve().is_relative_to(
        (tmp_path / "state/environments").resolve()
    )


class FakeProcess:
    def __init__(self, pid: int, returncode: int | None = None) -> None:
        self.pid = pid
        self.returncode = returncode
        self.wait_calls: list[float | None] = []

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls.append(timeout)
        self.returncode = 0
        return 0


def test_terminate_process_group_uses_sigterm(monkeypatch: pytest.MonkeyPatch) -> None:
    process = FakeProcess(123)
    signals: list[tuple[int, signal.Signals]] = []
    monkeypatch.setattr(
        "blender_driver.supervisor.os.killpg", lambda pid, sig: signals.append((pid, sig))
    )

    _terminate_process_group(process)  # type: ignore[arg-type]

    assert signals == [(123, signal.SIGTERM)]
    assert process.wait_calls == [5.0]


def test_terminate_process_group_escalates_to_sigkill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = FakeProcess(124)
    signals: list[tuple[int, signal.Signals]] = []

    def wait(timeout: float | None = None) -> int:
        process.wait_calls.append(timeout)
        if len(process.wait_calls) == 1:
            raise subprocess.TimeoutExpired("blender", timeout)
        process.returncode = -signal.SIGKILL
        return process.returncode

    process.wait = wait  # type: ignore[method-assign]
    monkeypatch.setattr(
        "blender_driver.supervisor.os.killpg", lambda pid, sig: signals.append((pid, sig))
    )

    _terminate_process_group(process)  # type: ignore[arg-type]

    assert signals == [(124, signal.SIGTERM), (124, signal.SIGKILL)]
    assert process.wait_calls == [5.0, 5.0]


def test_terminate_process_group_cleans_descendants_after_leader_exit_and_ignores_missing_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exited = FakeProcess(125, returncode=0)
    exited_signals: list[tuple[int, signal.Signals]] = []
    monkeypatch.setattr(
        "blender_driver.supervisor.os.killpg",
        lambda pid, sig: exited_signals.append((pid, sig)),
    )
    _terminate_process_group(exited)  # type: ignore[arg-type]

    assert exited_signals == [(125, signal.SIGTERM), (125, signal.SIGKILL)]

    running = FakeProcess(126)
    monkeypatch.setattr(
        "blender_driver.supervisor.os.killpg",
        lambda pid, sig: (_ for _ in ()).throw(ProcessLookupError()),
    )
    _terminate_process_group(running)  # type: ignore[arg-type]

    assert exited.wait_calls == []
    assert running.wait_calls == []


def test_cleanup_releases_every_resource_even_when_process_and_audit_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor = EnvironmentSupervisor(
        RunConfig(
            workspace=tmp_path / "workspace",
            state_dir=tmp_path / "state",
            environment_id="env-cleanup",
        )
    )
    supervisor.lifecycle.mark_ready()
    supervisor.runtime_root.mkdir(parents=True)
    supervisor._runtime_created = True
    crash_report = supervisor.runtime_root / "tmp/execute-0.crash.txt"
    crash_report.parent.mkdir()
    crash_report.write_bytes(b"blender crash report")
    supervisor._active_path.parent.mkdir(parents=True, exist_ok=True)
    supervisor._active_path.write_text("{}")
    supervisor.checkpoint_dir.mkdir(parents=True)
    (supervisor.checkpoint_dir / "execute-0.blend").write_bytes(b"BLENDER")
    external_cache = tmp_path / "external-cache"
    external_cache.mkdir()
    external_marker = external_cache / "retained.bin"
    external_marker.write_bytes(b"retained")
    (supervisor.checkpoint_dir / "cache").symlink_to(
        external_cache, target_is_directory=True
    )
    supervisor._checkpoint_created = True
    supervisor.blender_process = FakeProcess(201)  # type: ignore[assignment]
    supervisor.xvfb_process = FakeProcess(202)  # type: ignore[assignment]
    blender_log = SimpleNamespace(closed=False, close=lambda: setattr(blender_log, "closed", True))
    xvfb_log = SimpleNamespace(closed=False, close=lambda: setattr(xvfb_log, "closed", True))
    supervisor._blender_log = blender_log  # type: ignore[assignment]
    supervisor._xvfb_log = xvfb_log  # type: ignore[assignment]
    released: list[bool] = []
    supervisor.lease = SimpleNamespace(release=lambda: released.append(True))  # type: ignore[assignment]
    terminated: list[int] = []

    def terminate(process: FakeProcess) -> None:
        terminated.append(process.pid)
        if process.pid == 201:
            raise RuntimeError("cannot signal blender")

    monkeypatch.setattr("blender_driver.supervisor._terminate_process_group", terminate)
    monkeypatch.setattr(
        supervisor.audit,
        "write",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("audit disk full")),
    )

    supervisor._cleanup()

    assert terminated == [201, 202]
    assert blender_log.closed and xvfb_log.closed
    assert not supervisor._active_path.exists()
    assert not supervisor.runtime_root.exists()
    assert (
        supervisor.workspace.resolve("trace/process/execute-0.crash.txt").read_bytes()
        == b"blender crash report"
    )
    assert not supervisor.checkpoint_dir.exists()
    assert external_marker.read_bytes() == b"retained"
    assert released == [True]
    assert supervisor.lifecycle.state.value == "stopped"


def test_crash_report_is_preserved_before_runtime_cleanup(tmp_path: Path) -> None:
    supervisor = EnvironmentSupervisor(
        RunConfig(
            workspace=tmp_path / "workspace-crash",
            state_dir=tmp_path / "state-crash",
            environment_id="env-crash",
        )
    )
    source = supervisor.runtime_root / "tmp/execute-0.crash.txt"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"segmentation fault details")

    supervisor._preserve_crash_reports()

    destination = supervisor.workspace.resolve("trace/process/execute-0.crash.txt")
    assert destination.read_bytes() == b"segmentation fault details"
    assert destination.stat().st_mode & 0o777 == 0o600
    records = [json.loads(line) for line in supervisor.audit.path.read_text().splitlines()]
    assert records[-1]["event"] == "process.crash_report_preserved"
    assert records[-1]["source"] == "tmp/execute-0.crash.txt"
    assert records[-1]["path"] == "trace/process/execute-0.crash.txt"
    assert records[-1]["bytes"] == len(b"segmentation fault details")


def test_connection_files_are_private_and_active_environment_is_tolerant(tmp_path: Path) -> None:
    supervisor = EnvironmentSupervisor(
        RunConfig(
            workspace=tmp_path / "workspace",
            state_dir=tmp_path / "state",
            environment_id="env-connection",
        )
    )
    supervisor.lifecycle.mark_ready()
    supervisor.blender_process = FakeProcess(301)  # type: ignore[assignment]
    supervisor.lease.acquire()
    try:
        supervisor._display = ":90"
        supervisor._write_connection(18000)

        active = active_environment(tmp_path / "state")
        assert active is not None
        assert active["service_url"] == "http://127.0.0.1:18000"
        assert "desktop_url" not in active
        assert "health_url" not in active
        assert active["blender_pid"] == 301
        assert active["desktop_input_backend"] == "x11_xtest"
        assert active["code_error_recovery"] == "document"
        assert supervisor._active_path.stat().st_mode & 0o777 == 0o600
        assert (
            supervisor.workspace.resolve("trace/connection.json").stat().st_mode & 0o777
            == 0o600
        )
        assert not list(supervisor._active_path.parent.glob(".active.json.*.tmp"))
        assert not list(
            supervisor.workspace.resolve("trace").glob(".connection.json.*.tmp")
        )

        supervisor._active_path.write_text("not-json")
        assert active_environment(tmp_path / "state") is None
    finally:
        supervisor.lease.release()


def test_active_environment_removes_manifest_after_lease_owner_exits(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    lease = EnvironmentLease(state_dir)
    lease.acquire()
    (state_dir / "active.json").write_text(
        json.dumps({"supervisor_pid": os.getpid(), "state": "running"})
    )
    lease.release()

    assert active_environment(state_dir) is None
    assert not (state_dir / "active.json").exists()


def test_request_stop_uses_service_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    lease = EnvironmentLease(state_dir)
    lease.acquire()
    (state_dir / "active.json").write_text(
        json.dumps(
            {
                "service_url": "http://127.0.0.1:18000",
                "supervisor_pid": os.getpid(),
            }
        )
    )
    calls: list[dict[str, object]] = []

    class Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, str]:
            return {"state": "stopping"}

    def post(url: str, **kwargs):
        calls.append({"url": url, **kwargs})
        return Response()

    monkeypatch.setattr("blender_driver.supervisor.httpx.post", post)

    try:
        assert request_stop(state_dir, "test-complete") == {"state": "stopping"}
        assert calls[0]["url"] == "http://127.0.0.1:18000/stop"
        assert calls[0]["json"] == {"reason": "test-complete"}
        assert calls[0]["trust_env"] is False
    finally:
        lease.release()


def test_request_stop_rejects_missing_active_environment(tmp_path: Path) -> None:
    with pytest.raises(SupervisorError, match="no active"):
        request_stop(tmp_path / "missing")


def test_start_blender_uses_factory_state_and_isolated_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blender = tmp_path / "blender"
    blender.write_bytes(b"binary")
    blender.chmod(0o755)
    supervisor = EnvironmentSupervisor(
        RunConfig(
            workspace=tmp_path / "workspace",
            state_dir=tmp_path / "state",
            blender=blender,
            environment_id="env-start",
            checkpoint_root=tmp_path / "checkpoints",
        )
    )
    supervisor.runtime_root.mkdir(parents=True)
    supervisor._display = ":90"
    popen_calls: list[tuple[list[str], dict[str, object]]] = []

    def popen(command: list[str], **kwargs):
        popen_calls.append((command, kwargs))
        return FakeProcess(401)

    monkeypatch.setattr("blender_driver.supervisor.subprocess.Popen", popen)

    supervisor._start_blender(9123)

    command, kwargs = popen_calls[0]
    assert command[0] == str(blender)
    assert "--factory-startup" in command
    assert command[command.index("--gpu-backend") + 1] == "opengl"
    assert "--enable-event-simulate" not in command
    assert "--python" in command
    assert not any(argument.endswith(".blend") for argument in command)
    assert kwargs["cwd"] == supervisor.workspace.root
    assert kwargs["start_new_session"] is True
    environment = kwargs["env"]
    assert environment["BLENDER_DRIVER_BRIDGE_PORT"] == "9123"
    assert environment["BLENDER_DRIVER_WORKSPACE"] == str(supervisor.workspace.root)
    assert environment["BLENDER_DRIVER_CODE_ERROR_RECOVERY"] == "document"
    assert environment["BLENDER_DRIVER_CHECKPOINT_DIR"] == str(supervisor.checkpoint_dir)
    assert "PYTHONPATH" not in environment
    assert supervisor._blender_log is not None
    supervisor._blender_log.close()


@pytest.mark.asyncio
async def test_xtest_startup_retries_until_managed_window_is_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor = EnvironmentSupervisor(
        RunConfig(
            workspace=tmp_path / "workspace",
            state_dir=tmp_path / "state",
            environment_id="env-xtest-retry",
        )
    )
    supervisor.blender_process = FakeProcess(403)  # type: ignore[assignment]
    attempts = 0

    class DelayedController:
        def dismiss_startup_ui_xtest(self) -> None:
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise RuntimeError("window not mapped")

        def verify_interactive_viewport_xtest(self) -> bool:
            return True

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("blender_driver.supervisor.asyncio.sleep", no_sleep)

    await supervisor._prepare_xtest_desktop(DelayedController())  # type: ignore[arg-type]

    assert attempts == 3


@pytest.mark.asyncio
async def test_xtest_startup_retries_when_viewport_probe_does_not_change_pixels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor = EnvironmentSupervisor(
        RunConfig(
            workspace=tmp_path / "workspace",
            state_dir=tmp_path / "state",
            environment_id="env-xtest-probe",
        )
    )
    supervisor.blender_process = FakeProcess(406)  # type: ignore[assignment]
    probes = iter([False, True])
    controller = SimpleNamespace(
        dismiss_startup_ui_xtest=lambda: None,
        verify_interactive_viewport_xtest=lambda: next(probes),
    )

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("blender_driver.supervisor.asyncio.sleep", no_sleep)

    await supervisor._prepare_xtest_desktop(controller)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_xtest_startup_fails_immediately_if_blender_exits(tmp_path: Path) -> None:
    supervisor = EnvironmentSupervisor(
        RunConfig(
            workspace=tmp_path / "workspace",
            state_dir=tmp_path / "state",
            environment_id="env-xtest-exit",
        )
    )
    supervisor.blender_process = FakeProcess(404, returncode=7)  # type: ignore[assignment]

    with pytest.raises(SupervisorError, match="status 7"):
        await supervisor._prepare_xtest_desktop(SimpleNamespace())  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_xtest_startup_has_a_bounded_retry_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor = EnvironmentSupervisor(
        RunConfig(
            workspace=tmp_path / "workspace",
            state_dir=tmp_path / "state",
            environment_id="env-xtest-timeout",
        )
    )
    supervisor.blender_process = FakeProcess(405)  # type: ignore[assignment]
    controller = SimpleNamespace(
        dismiss_startup_ui_xtest=lambda: (_ for _ in ()).throw(RuntimeError("XTEST unavailable"))
    )
    monkeypatch.setattr("blender_driver.supervisor.XTEST_STARTUP_TIMEOUT_SECONDS", 0.01)

    with pytest.raises(SupervisorError, match="XTEST unavailable"):
        await supervisor._prepare_xtest_desktop(controller)  # type: ignore[arg-type]


def test_start_blender_rejects_missing_executable(tmp_path: Path) -> None:
    supervisor = EnvironmentSupervisor(
        RunConfig(
            workspace=tmp_path / "workspace",
            state_dir=tmp_path / "state",
            blender=tmp_path / "missing-blender",
            environment_id="env-missing",
        )
    )

    with pytest.raises(SupervisorError, match="executable is unavailable"):
        supervisor._start_blender(9123)


def test_start_xvfb_requires_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    supervisor = EnvironmentSupervisor(
        RunConfig(
            workspace=tmp_path / "workspace",
            state_dir=tmp_path / "state",
            environment_id="env-xvfb",
        )
    )
    monkeypatch.setattr("blender_driver.supervisor.shutil.which", lambda name: None)

    with pytest.raises(SupervisorError, match="not installed"):
        supervisor._start_xvfb()


def test_start_xvfb_uses_server_allocated_display_and_expected_geometry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor = EnvironmentSupervisor(
        RunConfig(
            workspace=tmp_path / "workspace",
            state_dir=tmp_path / "state",
            width=1440,
            height=900,
            environment_id="env-xvfb-ok",
        )
    )
    calls: list[list[str]] = []
    monkeypatch.setattr("blender_driver.supervisor.shutil.which", lambda name: "/usr/bin/Xvfb")

    def start_xvfb(command, **kwargs):
        calls.append(command)
        write_fd = kwargs["pass_fds"][0]
        os.write(write_fd, b"177\n")
        return FakeProcess(402)

    monkeypatch.setattr(
        "blender_driver.supervisor.subprocess.Popen",
        start_xvfb,
    )

    assert supervisor._start_xvfb() == ":177"
    assert calls[0] == [
        "/usr/bin/Xvfb",
        "-displayfd",
        calls[0][2],
        "-screen",
        "0",
        "1440x900x24",
        "-nolisten",
        "tcp",
        "-noreset",
    ]
    assert supervisor._xvfb_log is not None
    supervisor._xvfb_log.close()


def test_start_xvfb_reports_process_exit_before_display_allocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor = EnvironmentSupervisor(
        RunConfig(
            workspace=tmp_path / "workspace",
            state_dir=tmp_path / "state",
            environment_id="env-xvfb-race",
        )
    )
    monkeypatch.setattr("blender_driver.supervisor.shutil.which", lambda name: "/usr/bin/Xvfb")
    monkeypatch.setattr(
        "blender_driver.supervisor.subprocess.Popen",
        lambda command, **kwargs: FakeProcess(501, returncode=1),
    )

    with pytest.raises(SupervisorError, match="Xvfb exited with status 1"):
        supervisor._start_xvfb()
    assert supervisor._xvfb_log is not None
    supervisor._xvfb_log.close()


class ServeBridge:
    async def command(self, method: str, params=None, *, request_id: str):
        return {"scene_revision": 0}


class FakeUvicornServer:
    def __init__(
        self,
        *,
        stops_immediately: bool = False,
        error: BaseException | None = None,
    ) -> None:
        self.should_exit = False
        self.stops_immediately = stops_immediately
        self.error = error

    async def serve(self) -> None:
        if self.error is not None:
            raise self.error
        if self.stops_immediately:
            return
        while not self.should_exit:
            await asyncio.sleep(0)


def make_serving_subject(
    tmp_path: Path, *, owner_fd: int | None = None
) -> tuple[EnvironmentSupervisor, EnvironmentService]:
    supervisor = EnvironmentSupervisor(
        RunConfig(
            workspace=tmp_path / "workspace",
            state_dir=tmp_path / "state",
            environment_id="env-serve",
            owner_fd=owner_fd,
        )
    )
    supervisor.lifecycle.mark_ready()
    supervisor._signal_event = asyncio.Event()
    service = EnvironmentService(
        lifecycle=supervisor.lifecycle,
        workspace=supervisor.workspace,
        audit=supervisor.audit,
        bridge=ServeBridge(),
        application_capture=SimpleNamespace(screenshot=lambda: (b"png", object())),
    )
    return supervisor, service


@pytest.mark.asyncio
async def test_serve_requests_termination_when_owner_pipe_reaches_eof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read_fd, write_fd = os.pipe()
    supervisor, service = make_serving_subject(tmp_path, owner_fd=read_fd)
    server = FakeUvicornServer()
    monkeypatch.setattr("blender_driver.supervisor.uvicorn.Server", lambda config: server)
    monkeypatch.setattr(supervisor, "_wait_blender", lambda: time.sleep(0.05) or 0)
    supervisor._start_owner_watch()

    os.close(write_fd)
    try:
        assert await supervisor._serve(service, None, 18000) == 0  # type: ignore[arg-type]
    finally:
        await supervisor._stop_owner_watch()

    assert service.termination_requested.is_set()
    assert supervisor.lifecycle.state is EnvironmentState.STOPPING
    records = [json.loads(line) for line in supervisor.audit.path.read_text().splitlines()]
    assert records[-1]["event"] == "environment.termination_requested"
    assert records[-1]["reason"] == "owner_exited"


@pytest.mark.asyncio
async def test_normal_stop_does_not_report_owner_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read_fd, write_fd = os.pipe()
    supervisor, service = make_serving_subject(tmp_path, owner_fd=read_fd)
    server = FakeUvicornServer()
    monkeypatch.setattr("blender_driver.supervisor.uvicorn.Server", lambda config: server)
    monkeypatch.setattr(supervisor, "_wait_blender", lambda: time.sleep(0.05) or 0)
    supervisor._start_owner_watch()
    service.termination_requested.set()

    try:
        assert await supervisor._serve(service, None, 18000) == 0  # type: ignore[arg-type]
    finally:
        os.close(write_fd)
        await supervisor._stop_owner_watch()

    records = (
        [json.loads(line) for line in supervisor.audit.path.read_text().splitlines()]
        if supervisor.audit.path.exists()
        else []
    )
    assert not any(
        record["event"] == "environment.termination_requested"
        and record.get("reason") == "owner_exited"
        for record in records
    )


@pytest.mark.asyncio
async def test_owner_eof_before_startup_listener_still_cleans_runtime_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read_fd, write_fd = os.pipe()
    os.close(write_fd)
    supervisor = EnvironmentSupervisor(
        RunConfig(
            workspace=tmp_path / "workspace-owner-startup",
            state_dir=tmp_path / "state-owner-startup",
            environment_id="env-owner-startup",
            owner_fd=read_fd,
        )
    )
    blender = FakeProcess(801)
    xvfb = FakeProcess(802)
    terminated: list[int] = []

    def start_xvfb() -> str:
        supervisor.xvfb_process = xvfb  # type: ignore[assignment]
        return ":99"

    def start_blender(_port: int) -> None:
        supervisor.blender_process = blender  # type: ignore[assignment]

    async def wait_forever(_bridge) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(supervisor, "_install_signal_handlers", lambda: None)
    monkeypatch.setattr(supervisor, "_restore_signal_handlers", lambda: None)
    monkeypatch.setattr(supervisor, "_start_xvfb", start_xvfb)
    monkeypatch.setattr(supervisor, "_start_blender", start_blender)
    monkeypatch.setattr(supervisor, "_wait_for_runtime", wait_forever)
    monkeypatch.setattr(
        "blender_driver.supervisor._terminate_process_group",
        lambda process: terminated.append(process.pid),
    )

    assert await supervisor.run() == 0

    assert terminated == [801, 802]
    assert supervisor.lifecycle.state is EnvironmentState.STOPPED
    with pytest.raises(OSError):
        os.fstat(read_fd)
    records = [json.loads(line) for line in supervisor.audit.path.read_text().splitlines()]
    assert any(
        record["event"] == "environment.termination_requested"
        and record.get("reason") == "owner_exited"
        for record in records
    )


@pytest.mark.asyncio
async def test_supervisor_can_disable_desktop_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor = EnvironmentSupervisor(
        RunConfig(
            workspace=tmp_path / "workspace-no-desktop-readiness",
            state_dir=tmp_path / "state-no-desktop-readiness",
            environment_id="env-no-desktop-readiness",
            desktop_input=False,
        )
    )
    blender = FakeProcess(811)
    xvfb = FakeProcess(812)
    served: list[object | None] = []

    def start_xvfb() -> str:
        supervisor.xvfb_process = xvfb  # type: ignore[assignment]
        return ":99"

    def start_blender(_port: int) -> None:
        supervisor.blender_process = blender  # type: ignore[assignment]

    async def wait_for_runtime(_bridge) -> None:
        return None

    async def desktop_readiness_must_not_run(_controller) -> None:
        raise AssertionError("desktop readiness should be skipped")

    async def serve(_service, desktop, _port: int) -> int:
        served.append(desktop)
        return 0

    monkeypatch.setattr(supervisor, "_install_signal_handlers", lambda: None)
    monkeypatch.setattr(supervisor, "_restore_signal_handlers", lambda: None)
    monkeypatch.setattr(supervisor, "_start_xvfb", start_xvfb)
    monkeypatch.setattr(supervisor, "_start_blender", start_blender)
    monkeypatch.setattr(supervisor, "_wait_for_runtime", wait_for_runtime)
    monkeypatch.setattr(supervisor, "_prepare_xtest_desktop", desktop_readiness_must_not_run)
    monkeypatch.setattr(supervisor, "_serve", serve)
    monkeypatch.setattr(supervisor, "_cleanup", lambda: None)
    monkeypatch.setattr(
        "blender_driver.supervisor.X11DesktopController",
        lambda *_args, **_kwargs: SimpleNamespace(screenshot=lambda: (b"png", object())),
    )

    assert await supervisor.run() == 0
    assert served == [None]
    assert supervisor._desktop_input_backend is None


@pytest.mark.asyncio
async def test_standalone_supervisor_has_no_owner_watch(tmp_path: Path) -> None:
    supervisor, _ = make_serving_subject(tmp_path)

    supervisor._start_owner_watch()
    await supervisor._stop_owner_watch()

    assert supervisor._owner_task is None


@pytest.mark.asyncio
async def test_serve_exits_cleanly_on_environment_termination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, service = make_serving_subject(tmp_path)
    server = FakeUvicornServer()
    monkeypatch.setattr("blender_driver.supervisor.uvicorn.Server", lambda config: server)
    monkeypatch.setattr(supervisor, "_wait_blender", lambda: time.sleep(0.05) or 0)
    service.termination_requested.set()

    assert await supervisor._serve(service, None, 18000) == 0  # type: ignore[arg-type]
    assert server.should_exit is True
    assert supervisor.lifecycle.state is EnvironmentState.RUNNING


@pytest.mark.parametrize(
    ("signum", "reason"),
    [(signal.SIGTERM, "signal_sigterm"), (signal.SIGHUP, "signal_sighup")],
)
@pytest.mark.asyncio
async def test_serve_records_signal_termination(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    signum: signal.Signals,
    reason: str,
) -> None:
    supervisor, service = make_serving_subject(tmp_path)
    server = FakeUvicornServer()
    monkeypatch.setattr("blender_driver.supervisor.uvicorn.Server", lambda config: server)
    monkeypatch.setattr(supervisor, "_wait_blender", lambda: time.sleep(0.05) or 0)
    supervisor._received_signal = signum
    supervisor._signal_event.set()

    assert await supervisor._serve(service, None, 18000) == 0  # type: ignore[arg-type]
    assert supervisor.lifecycle.state is EnvironmentState.STOPPING
    records = [json.loads(line) for line in supervisor.audit.path.read_text().splitlines()]
    assert records[-1]["reason"] == reason


@pytest.mark.asyncio
async def test_serve_marks_unexpected_blender_exit_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, service = make_serving_subject(tmp_path)
    server = FakeUvicornServer()
    monkeypatch.setattr("blender_driver.supervisor.uvicorn.Server", lambda config: server)
    monkeypatch.setattr(supervisor, "_wait_blender", lambda: 9)

    assert await supervisor._serve(service, None, 18000) == 1  # type: ignore[arg-type]
    assert supervisor.lifecycle.state is EnvironmentState.FAILED
    assert "status 9" in str(supervisor.lifecycle.failure)


@pytest.mark.asyncio
async def test_serve_handles_endpoint_stopping_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, service = make_serving_subject(tmp_path)
    server = FakeUvicornServer(stops_immediately=True)
    monkeypatch.setattr("blender_driver.supervisor.uvicorn.Server", lambda config: server)
    monkeypatch.setattr(supervisor, "_wait_blender", lambda: time.sleep(0.05) or 0)

    assert await supervisor._serve(service, None, 18000) == 0  # type: ignore[arg-type]
    assert supervisor.lifecycle.state is EnvironmentState.STOPPING
    records = [json.loads(line) for line in supervisor.audit.path.read_text().splitlines()]
    assert records[-1]["reason"] == "endpoint_stopped"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [RuntimeError("server crashed"), OSError("address already in use")],
    ids=["runtime", "bind-like"],
)
async def test_serve_marks_endpoint_exception_failed_and_consumes_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    supervisor, service = make_serving_subject(tmp_path)
    server = FakeUvicornServer(error=error)
    monkeypatch.setattr("blender_driver.supervisor.uvicorn.Server", lambda config: server)
    monkeypatch.setattr(supervisor, "_wait_blender", lambda: time.sleep(0.05) or 0)

    assert await supervisor._serve(service, None, 18000) == 1  # type: ignore[arg-type]

    assert supervisor.lifecycle.state is EnvironmentState.FAILED
    assert str(error) in str(supervisor.lifecycle.failure)
    assert service.termination_requested.is_set()
    records = [json.loads(line) for line in supervisor.audit.path.read_text().splitlines()]
    assert records[-1]["event"] == "environment.failed"
    assert records[-1]["failure_kind"] == "endpoint"
    assert str(error) in records[-1]["error"]
    assert not {
        "service-endpoint",
        "environment-termination",
        "blender-process",
        "supervisor-signal",
        "xvfb-process",
    }.intersection(task.get_name() for task in asyncio.all_tasks() if not task.done())


@pytest.mark.asyncio
async def test_serve_converts_endpoint_system_exit_to_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, service = make_serving_subject(tmp_path)
    server = FakeUvicornServer(error=SystemExit(1))
    monkeypatch.setattr("blender_driver.supervisor.uvicorn.Server", lambda config: server)
    monkeypatch.setattr(supervisor, "_wait_blender", lambda: time.sleep(0.05) or 0)

    assert await supervisor._serve(service, None, 18000) == 1  # type: ignore[arg-type]

    assert supervisor.lifecycle.state is EnvironmentState.FAILED
    assert supervisor.lifecycle.failure == "Endpoint exited unexpectedly: SystemExit: 1"
    records = [json.loads(line) for line in supervisor.audit.path.read_text().splitlines()]
    assert records[-1]["failure_kind"] == "endpoint"
    assert records[-1]["primary_failure"] is True


@pytest.mark.asyncio
async def test_serve_converts_real_uvicorn_bind_failure_to_endpoint_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, service = make_serving_subject(tmp_path)
    monkeypatch.setattr(supervisor, "_wait_blender", lambda: time.sleep(1) or 0)

    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        port = occupied.getsockname()[1]
        assert await supervisor._serve(service, None, port) == 1  # type: ignore[arg-type]

    assert supervisor.lifecycle.state is EnvironmentState.FAILED
    assert supervisor.lifecycle.failure is not None
    assert supervisor.lifecycle.failure.startswith("Endpoint exited unexpectedly: SystemExit: ")
    assert not supervisor.lifecycle.failure.endswith(": 0")
    assert service.termination_requested.is_set()
    records = [json.loads(line) for line in supervisor.audit.path.read_text().splitlines()]
    assert records[-1]["event"] == "environment.failed"
    assert records[-1]["failure_kind"] == "endpoint"
    assert records[-1]["primary_failure"] is True


@pytest.mark.asyncio
async def test_serve_marks_managed_xvfb_first_exit_failed_and_cleans_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, service = make_serving_subject(tmp_path)
    supervisor.config = RunConfig(
        workspace=supervisor.config.workspace,
        state_dir=supervisor.config.state_dir,
        environment_id="env-serve",
    )
    supervisor.xvfb_process = FakeProcess(702, returncode=17)  # type: ignore[assignment]
    server = FakeUvicornServer()
    monkeypatch.setattr("blender_driver.supervisor.uvicorn.Server", lambda config: server)
    monkeypatch.setattr(supervisor, "_wait_blender", lambda: time.sleep(0.05) or 0)
    monkeypatch.setattr(supervisor, "_wait_xvfb", lambda: 17)

    assert await supervisor._serve(service, None, 18000) == 1  # type: ignore[arg-type]

    assert server.should_exit is True
    assert supervisor.lifecycle.state is EnvironmentState.FAILED
    assert supervisor.lifecycle.failure == "Xvfb exited unexpectedly with status 17"
    assert service.termination_requested.is_set()
    records = [json.loads(line) for line in supervisor.audit.path.read_text().splitlines()]
    assert records[-1]["event"] == "environment.failed"
    assert records[-1]["failure_kind"] == "runtime_process"
    assert records[-1]["process"] == "xvfb"
    assert not {
        "service-endpoint",
        "environment-termination",
        "blender-process",
        "supervisor-signal",
        "xvfb-process",
    }.intersection(task.get_name() for task in asyncio.all_tasks() if not task.done())


@pytest.mark.asyncio
async def test_serve_reduces_all_simultaneous_failures_before_termination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, service = make_serving_subject(tmp_path)
    supervisor.config = RunConfig(
        workspace=supervisor.config.workspace,
        state_dir=supervisor.config.state_dir,
        environment_id="env-serve",
    )
    supervisor.xvfb_process = FakeProcess(703, returncode=17)  # type: ignore[assignment]
    server = FakeUvicornServer(error=SystemExit(2))
    monkeypatch.setattr("blender_driver.supervisor.uvicorn.Server", lambda config: server)
    monkeypatch.setattr(supervisor, "_wait_blender", lambda: 9)
    monkeypatch.setattr(supervisor, "_wait_xvfb", lambda: 17)

    async def run_inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr("blender_driver.supervisor.asyncio.to_thread", run_inline)
    service.termination_requested.set()

    assert await supervisor._serve(service, None, 18000) == 1  # type: ignore[arg-type]

    assert supervisor.lifecycle.state is EnvironmentState.FAILED
    assert supervisor.lifecycle.failure == "Endpoint exited unexpectedly: SystemExit: 2"
    records = [json.loads(line) for line in supervisor.audit.path.read_text().splitlines()]
    failures = [record for record in records if record["event"] == "environment.failed"]
    assert [record["failure_kind"] for record in failures] == [
        "endpoint",
        "runtime_process",
        "runtime_process",
    ]
    assert [record.get("process") for record in failures] == [None, "xvfb", "blender"]
    assert [record["primary_failure"] for record in failures] == [True, False, False]
    assert not any(record["event"] == "environment.termination_requested" for record in records)


@pytest.mark.asyncio
async def test_serve_audit_failure_cannot_skip_shutdown_or_replace_runtime_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, service = make_serving_subject(tmp_path)
    server = FakeUvicornServer()
    monkeypatch.setattr("blender_driver.supervisor.uvicorn.Server", lambda config: server)
    monkeypatch.setattr(supervisor, "_wait_blender", lambda: 23)

    async def run_inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr("blender_driver.supervisor.asyncio.to_thread", run_inline)
    monkeypatch.setattr(
        supervisor.audit,
        "write",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("audit disk full")),
    )

    assert await supervisor._serve(service, None, 18000) == 1  # type: ignore[arg-type]

    assert server.should_exit is True
    assert supervisor.lifecycle.state is EnvironmentState.FAILED
    assert supervisor.lifecycle.failure == "Blender exited unexpectedly with status 23"
    assert service.termination_requested.is_set()
    assert not {
        "service-endpoint",
        "environment-termination",
        "blender-process",
        "supervisor-signal",
        "xvfb-process",
    }.intersection(task.get_name() for task in asyncio.all_tasks() if not task.done())
