from __future__ import annotations

import asyncio
import fcntl
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Any, BinaryIO

import httpx
import uvicorn

from .app import create_app
from .audit import AuditStream
from .bridge import RuntimeBridgeClient, RuntimeUnavailable
from .desktop import DesktopService, X11DesktopController, XTestInputBackend
from .service import EnvironmentService
from .state import EnvironmentLifecycle, EnvironmentState
from .workspace import Workspace


DEFAULT_CHECKPOINT_ROOT = Path("/dev/shm/blender-driver-checkpoints")
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
XTEST_STARTUP_TIMEOUT_SECONDS = 15.0
MANAGED_SIGNALS = tuple(
    signum
    for signum in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", None))
    if signum is not None
)


class SupervisorError(RuntimeError):
    pass


class _OwnerExited(Exception):
    pass


@dataclass(frozen=True)
class _ServeFailure:
    reason: str
    failure_kind: str
    process: str | None = None


@dataclass(frozen=True)
class RunConfig:
    workspace: Path
    blender: Path
    host: str = "127.0.0.1"
    port: int = 0
    advertise_base_url: str = ""
    width: int = 1280
    height: int = 800
    render_policy: str = "any"
    environment_id: str = ""
    state_dir: Path | None = None
    code_error_recovery: str = "document"
    command_timeout_seconds: int = 900
    owner_fd: int | None = None
    checkpoint_root: Path | None = None
    desktop_input: bool = True


class EnvironmentLease:
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.path = state_dir / "environment.lock"
        self.stream: BinaryIO | None = None

    def acquire(self) -> None:
        self.stream = self.path.open("a+b")
        try:
            fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            self.stream.close()
            self.stream = None
            raise SupervisorError("another Environment is already managed") from error
        self.stream.seek(0)
        self.stream.truncate()
        self.stream.write(f"{os.getpid()}\n".encode())
        self.stream.flush()

    def release(self) -> None:
        if self.stream is None:
            return
        fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
        self.stream.close()
        self.stream = None


class EnvironmentSupervisor:
    def __init__(self, config: RunConfig) -> None:
        environment_id = config.environment_id or f"env_{uuid.uuid4().hex}"
        _validate_id("environment_id", environment_id)
        if config.code_error_recovery not in {"document", "none"}:
            raise SupervisorError(
                f"unsupported code error recovery policy: {config.code_error_recovery}"
            )
        if config.render_policy not in {"any", "cycles_only"}:
            raise SupervisorError(f"unsupported render policy: {config.render_policy}")
        if config.command_timeout_seconds < 60:
            raise SupervisorError("command timeout must be at least 60 seconds")
        self.config = config
        self.state_dir = config.state_dir or Path(f"/tmp/blender-driver-{os.getuid()}")
        self.runtime_root = self.state_dir / "environments" / environment_id
        self.workspace = Workspace.create(config.workspace)
        self.checkpoint_root = (config.checkpoint_root or DEFAULT_CHECKPOINT_ROOT).resolve()
        self.checkpoint_scope = self.checkpoint_root
        self.checkpoint_dir = self.checkpoint_root / environment_id
        if self.config.code_error_recovery == "document" and self.checkpoint_dir.is_relative_to(
            self.workspace.root.resolve()
        ):
            raise SupervisorError("checkpoint root must be outside the Workspace")
        self.lifecycle = EnvironmentLifecycle(environment_id)
        self.audit = AuditStream(
            self.workspace.resolve("trace/audit.jsonl"),
            environment_id=environment_id,
        )
        self.lease = EnvironmentLease(self.state_dir)
        self.blender_process: subprocess.Popen[bytes] | None = None
        self.xvfb_process: subprocess.Popen[bytes] | None = None
        self._blender_log: BinaryIO | None = None
        self._xvfb_log: BinaryIO | None = None
        self._active_path = self.state_dir / "active.json"
        self._display = os.environ.get("DISPLAY", "")
        self._runtime_created = False
        self._checkpoint_created = False
        self._signal_event: asyncio.Event | None = None
        self._received_signal: int | None = None
        self._previous_signal_handlers: dict[int, Any] = {}
        self._owner_fd = config.owner_fd
        self._owner_task: asyncio.Task[None] | None = None
        self._owner_exit_recorded = False

    async def run(self) -> int:
        self._signal_event = asyncio.Event()
        self._start_owner_watch()
        self._install_signal_handlers()
        try:
            self.lease.acquire()
            self.runtime_root.mkdir(parents=True, exist_ok=False)
            self._runtime_created = True
            bridge_port = _free_port()
            endpoint_port = self.config.port or _free_port()
            self._display = self._start_xvfb()

            self._start_blender(bridge_port)
            bridge = RuntimeBridgeClient(
                f"http://127.0.0.1:{bridge_port}",
                command_timeout=float(self.config.command_timeout_seconds),
            )
            await self._await_startup_or_owner(self._wait_for_runtime(bridge))
            controller = X11DesktopController(
                self._display,
                self.blender_process.pid,
                normalize_windows=True,
            )
            if self.config.desktop_input:
                await self._await_startup_or_owner(self._prepare_xtest_desktop(controller))
            self.lifecycle.mark_ready()
            self.audit.write(
                "environment.ready",
                display_mode="xvfb",
                endpoint=self._advertised_base_url(endpoint_port),
                blender_pid=self.blender_process.pid if self.blender_process else None,
                xvfb_pid=self.xvfb_process.pid if self.xvfb_process else None,
                desktop_input_backend=self._desktop_input_backend,
                code_error_recovery=self.config.code_error_recovery,
            )
            service = EnvironmentService(
                lifecycle=self.lifecycle,
                workspace=self.workspace,
                audit=self.audit,
                bridge=bridge,
                application_capture=controller,
            )
            desktop = (
                DesktopService(
                    lifecycle=self.lifecycle,
                    workspace=self.workspace,
                    audit=self.audit,
                    controller=controller,
                    bridge=bridge,
                    input_backend=XTestInputBackend(controller, bridge),
                    termination_requested=service.termination_requested,
                    command_lock=service.command_lock,
                )
                if self.config.desktop_input
                else None
            )
            self._write_connection(endpoint_port)
            print(self._connection_summary(endpoint_port), flush=True)
            return await self._serve(service, desktop, endpoint_port)
        except _OwnerExited:
            return 0
        except Exception as error:
            self.lifecycle.fail(str(error))
            self._audit_safely("environment.failed", failure_kind="startup", error=str(error))
            raise
        finally:
            try:
                self._cleanup()
            finally:
                try:
                    await self._stop_owner_watch()
                finally:
                    self._restore_signal_handlers()

    async def _serve(
        self, service: EnvironmentService, desktop: DesktopService | None, port: int
    ) -> int:
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(service, desktop),
                host=self.config.host,
                port=port,
                log_level="info",
                access_log=False,
                timeout_graceful_shutdown=5,
            )
        )
        serve_task = asyncio.create_task(_serve_endpoint(server), name="service-endpoint")
        terminate_task = asyncio.create_task(
            service.termination_requested.wait(), name="environment-termination"
        )
        blender_task = asyncio.create_task(
            asyncio.to_thread(self._wait_blender), name="blender-process"
        )
        signal_task = asyncio.create_task(self._signal_event.wait(), name="supervisor-signal")
        xvfb_task = (
            asyncio.create_task(asyncio.to_thread(self._wait_xvfb), name="xvfb-process")
            if self.xvfb_process is not None
            else None
        )
        owner_task = self._owner_task
        tasks = {serve_task, terminate_task, blender_task, signal_task}
        if xvfb_task is not None:
            tasks.add(xvfb_task)
        if owner_task is not None:
            tasks.add(owner_task)
        observed: set[asyncio.Task[Any]] = set()

        def collect_completed_failures() -> list[_ServeFailure]:
            failures: list[_ServeFailure] = []
            for task, label in (
                (serve_task, "Endpoint"),
                (xvfb_task, "Xvfb"),
                (blender_task, "Blender"),
            ):
                if task is None or task in observed or not task.done():
                    continue
                observed.add(task)
                if task.cancelled():
                    continue
                try:
                    outcome = task.result()
                except BaseException as error:
                    if isinstance(error, asyncio.CancelledError):
                        continue
                    failures.append(
                        _ServeFailure(
                            reason=f"{label} monitor failed: {_describe_exception(error)}",
                            failure_kind=("endpoint" if task is serve_task else "runtime_process"),
                            process=None if task is serve_task else label.lower(),
                        )
                    )
                    continue
                if task is serve_task:
                    if outcome is not None:
                        failures.append(
                            _ServeFailure(
                                reason=(
                                    f"Endpoint exited unexpectedly: {_describe_exception(outcome)}"
                                ),
                                failure_kind="endpoint",
                            )
                        )
                else:
                    failures.append(
                        _ServeFailure(
                            reason=f"{label} exited unexpectedly with status {outcome}",
                            failure_kind="runtime_process",
                            process=label.lower(),
                        )
                    )
            return failures

        def record_failures(failures: list[_ServeFailure]) -> None:
            if not failures:
                return
            failure_was_recorded = self.lifecycle.state is EnvironmentState.FAILED
            if not failure_was_recorded:
                self.lifecycle.fail(failures[0].reason)
            service.termination_requested.set()
            for index, failure in enumerate(failures):
                fields: dict[str, Any] = {
                    "failure_kind": failure.failure_kind,
                    "error": failure.reason,
                    "primary_failure": not failure_was_recorded and index == 0,
                }
                if failure.process is not None:
                    fields["process"] = failure.process
                self._audit_safely("environment.failed", **fields)

        try:
            done, _ = await asyncio.wait(
                tasks,
                return_when=asyncio.FIRST_COMPLETED,
            )
            # Include tasks completed by the same event-loop turn, regardless of
            # which task caused FIRST_COMPLETED to return.
            await asyncio.sleep(0)
            done = {task for task in tasks if task.done()}
            failures = collect_completed_failures()
            if failures:
                record_failures(failures)
            elif signal_task in done:
                signal_name = signal.Signals(self._received_signal or signal.SIGTERM).name
                self.lifecycle.request_termination()
                service.termination_requested.set()
                self._audit_safely(
                    "environment.termination_requested",
                    reason=f"signal_{signal_name.lower()}",
                )
            elif terminate_task in done or service.termination_requested.is_set():
                pass
            elif owner_task is not None and owner_task in done:
                self._record_owner_exit()
                service.termination_requested.set()
            elif serve_task in done:
                self.lifecycle.request_termination()
                service.termination_requested.set()
                self._audit_safely("environment.termination_requested", reason="endpoint_stopped")
        finally:
            server.should_exit = True
            try:
                await service.shutdown()
                if not serve_task.done():
                    await serve_task
                record_failures(collect_completed_failures())
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        return 1 if self.lifecycle.state is EnvironmentState.FAILED else 0

    def _start_owner_watch(self) -> None:
        if self._owner_fd is None or self._owner_task is not None:
            return
        self._owner_task = asyncio.create_task(
            self._wait_for_owner_exit(self._owner_fd),
            name="environment-owner",
        )

    async def _stop_owner_watch(self) -> None:
        if self._owner_task is not None:
            if not self._owner_task.done():
                self._owner_task.cancel()
            await asyncio.gather(self._owner_task, return_exceptions=True)
            self._owner_task = None
        if self._owner_fd is not None:
            owner_fd = self._owner_fd
            self._owner_fd = None
            try:
                os.close(owner_fd)
            except OSError:
                pass

    async def _wait_for_owner_exit(self, owner_fd: int) -> None:
        loop = asyncio.get_running_loop()
        owner_exited = loop.create_future()

        def read_owner_pipe() -> None:
            try:
                data = os.read(owner_fd, 4096)
            except BlockingIOError:
                return
            if not data and not owner_exited.done():
                owner_exited.set_result(None)

        loop.add_reader(owner_fd, read_owner_pipe)
        try:
            await owner_exited
        finally:
            loop.remove_reader(owner_fd)

    async def _await_startup_or_owner(self, awaitable: Any) -> Any:
        if self._owner_task is None:
            return await awaitable
        startup_task = asyncio.create_task(awaitable)
        done, _ = await asyncio.wait(
            {startup_task, self._owner_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if startup_task in done:
            return startup_task.result()
        if self._owner_task in done:
            if not startup_task.done():
                startup_task.cancel()
            await asyncio.gather(startup_task, return_exceptions=True)
            self._record_owner_exit()
            raise _OwnerExited
        raise AssertionError("startup wait returned without a completed task")

    def _record_owner_exit(self) -> None:
        if self._owner_exit_recorded:
            return
        self._owner_exit_recorded = True
        self.lifecycle.request_termination()
        self._audit_safely("environment.termination_requested", reason="owner_exited")

    def _start_blender(self, bridge_port: int) -> None:
        blender = self.config.blender.expanduser().resolve()
        if not blender.is_file() or not os.access(blender, os.X_OK):
            raise SupervisorError(f"Blender executable is unavailable: {blender}")
        runtime_script = Path(__file__).with_name("blender_runtime.py").resolve()
        environment = self._child_environment(bridge_port)
        log_path = self.workspace.resolve("trace/process/blender.log")
        self._blender_log = log_path.open("ab", buffering=0)
        command = [
            str(blender),
            "--factory-startup",
            "--gpu-backend",
            "opengl",
        ]
        command.extend(
            [
                "--window-geometry",
                "0",
                "0",
                str(self.config.width),
                str(self.config.height),
                "-noaudio",
                "--python",
                str(runtime_script),
            ]
        )
        self.blender_process = subprocess.Popen(
            command,
            env=environment,
            cwd=self.workspace.root,
            stdin=subprocess.DEVNULL,
            stdout=self._blender_log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self.audit.write(
            "process.started",
            process="blender",
            pid=self.blender_process.pid,
            executable=str(blender),
            factory_startup=True,
            graphics_backend="opengl",
            desktop_input_backend=self._desktop_input_backend,
            code_error_recovery=self.config.code_error_recovery,
        )

    def _start_xvfb(self) -> str:
        executable = shutil.which("Xvfb")
        if executable is None:
            raise SupervisorError("Xvfb is not installed")
        log_path = self.workspace.resolve("trace/process/xvfb.log")
        self._xvfb_log = log_path.open("ab", buffering=0)
        read_fd, write_fd = os.pipe()
        try:
            self.xvfb_process = subprocess.Popen(
                [
                    executable,
                    "-displayfd",
                    str(write_fd),
                    "-screen",
                    "0",
                    f"{self.config.width}x{self.config.height}x24",
                    "-nolisten",
                    "tcp",
                    "-noreset",
                ],
                stdin=subprocess.DEVNULL,
                stdout=self._xvfb_log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                pass_fds=(write_fd,),
            )
        finally:
            os.close(write_fd)

        response = bytearray()
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if self.xvfb_process.poll() is not None:
                    raise SupervisorError(
                        f"Xvfb exited with status {self.xvfb_process.returncode}"
                    )
                readable, _, _ = select.select([read_fd], [], [], 0.05)
                if not readable:
                    continue
                chunk = os.read(read_fd, 32)
                if not chunk:
                    continue
                response.extend(chunk)
                if b"\n" not in response:
                    continue
                number = int(response.partition(b"\n")[0])
                display = f":{number}"
                self.audit.write(
                    "process.started",
                    process="xvfb",
                    pid=self.xvfb_process.pid,
                    display=display,
                )
                return display
            raise SupervisorError("Xvfb did not become ready")
        finally:
            os.close(read_fd)

    def _child_environment(self, bridge_port: int) -> dict[str, str]:
        home = self.runtime_root / "home"
        temp = self.runtime_root / "tmp"
        config = self.runtime_root / "config"
        cache = self.runtime_root / "cache"
        for path in (home, temp, config, cache):
            path.mkdir(parents=True, exist_ok=True)
        if self.config.code_error_recovery == "document" and not self._checkpoint_created:
            self.checkpoint_scope.mkdir(parents=True, exist_ok=True)
            self.checkpoint_scope.chmod(0o700)
            if self.checkpoint_dir.exists():
                shutil.rmtree(self.checkpoint_dir)
            self.checkpoint_dir.mkdir(exist_ok=False)
            self.checkpoint_dir.chmod(0o700)
            self._checkpoint_created = True
        environment = {
            "HOME": str(home),
            "USER": os.environ.get("USER", str(os.getuid())),
            "LOGNAME": os.environ.get("LOGNAME", os.environ.get("USER", str(os.getuid()))),
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "DISPLAY": self._display,
            "XDG_CONFIG_HOME": str(config),
            "XDG_CACHE_HOME": str(cache),
            "TMPDIR": str(temp),
            "PYTHONNOUSERSITE": "1",
            "BLENDER_DRIVER_BRIDGE_PORT": str(bridge_port),
            "BLENDER_DRIVER_WORKSPACE": str(self.workspace.root),
            "BLENDER_DRIVER_CODE_ERROR_RECOVERY": self.config.code_error_recovery,
            "BLENDER_DRIVER_RENDER_POLICY": self.config.render_policy,
            "BLENDER_DRIVER_COMMAND_WAIT_SECONDS": str(
                self.config.command_timeout_seconds - 5
            ),
        }
        if self.config.code_error_recovery == "document":
            environment["BLENDER_DRIVER_CHECKPOINT_DIR"] = str(self.checkpoint_dir)
        environment["XDG_SESSION_TYPE"] = "x11"
        environment["WAYLAND_DISPLAY"] = ""
        return environment

    async def _wait_for_runtime(self, bridge: RuntimeBridgeClient) -> None:
        deadline = time.monotonic() + 30.0
        last_error = "not ready"
        while time.monotonic() < deadline:
            if self._signal_event is not None and self._signal_event.is_set():
                signal_name = signal.Signals(self._received_signal or signal.SIGTERM).name
                raise SupervisorError(f"startup interrupted by {signal_name}")
            if self.blender_process and self.blender_process.poll() is not None:
                raise SupervisorError(
                    f"Blender exited during startup with status {self.blender_process.returncode}"
                )
            try:
                health = await bridge.health()
                if health.get("status") == "ok":
                    return
            except RuntimeUnavailable as error:
                last_error = str(error)
            await asyncio.sleep(0.1)
        raise SupervisorError(f"Blender Runtime Bridge did not become ready: {last_error}")

    async def _prepare_xtest_desktop(self, controller: X11DesktopController) -> None:
        deadline = time.monotonic() + XTEST_STARTUP_TIMEOUT_SECONDS
        last_error = "managed Blender window is not ready"
        while time.monotonic() < deadline:
            if self.blender_process and self.blender_process.poll() is not None:
                raise SupervisorError(
                    "Blender exited while preparing XTEST Desktop input with status "
                    f"{self.blender_process.returncode}"
                )
            try:
                await asyncio.to_thread(controller.dismiss_startup_ui_xtest)
                await asyncio.sleep(0.15)
                interactive = await asyncio.to_thread(controller.verify_interactive_viewport_xtest)
            except Exception as error:
                last_error = str(error)
                await asyncio.sleep(0.05)
                continue
            if interactive:
                return
            last_error = "Blender viewport did not respond to the XTEST readiness probe"
            await asyncio.sleep(0.05)
        raise SupervisorError(f"XTEST Desktop input did not become ready: {last_error}")

    def _install_signal_handlers(self) -> None:
        for signum in MANAGED_SIGNALS:
            self._previous_signal_handlers[signum] = signal.signal(signum, self._handle_signal)

    def _restore_signal_handlers(self) -> None:
        for signum, handler in self._previous_signal_handlers.items():
            signal.signal(signum, handler)
        self._previous_signal_handlers.clear()

    def _handle_signal(self, signum: int, _frame: FrameType | None) -> None:
        self._received_signal = signum
        if self._signal_event is not None:
            self._signal_event.set()

    def _wait_blender(self) -> int:
        if self.blender_process is None:
            return -1
        return self.blender_process.wait()

    def _wait_xvfb(self) -> int:
        if self.xvfb_process is None:
            return -1
        return self.xvfb_process.wait()

    def _write_connection(self, port: int) -> None:
        base_url = self._advertised_base_url(port)
        document = {
            "schema": "blender-driver-connection/v2",
            **self.lifecycle.snapshot(),
            "service_url": base_url,
            "workspace": str(self.workspace.root),
            "supervisor_pid": os.getpid(),
            "blender_pid": self.blender_process.pid if self.blender_process else None,
            "xvfb_pid": self.xvfb_process.pid if self.xvfb_process else None,
            "display": self._display,
            "desktop_input_backend": self._desktop_input_backend,
            "code_error_recovery": self.config.code_error_recovery,
        }
        payload = json.dumps(document, indent=2) + "\n"
        for path in (self.workspace.resolve("trace/connection.json"), self._active_path):
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
            descriptor = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)

    def _connection_summary(self, port: int) -> str:
        return json.dumps(
            {
                "environment_id": self.lifecycle.environment_id,
                "state": self.lifecycle.state.value,
                "service_url": self._advertised_base_url(port),
                "connection_file": str(self.workspace.resolve("trace/connection.json")),
                "display": self._display,
                "desktop_input_backend": self._desktop_input_backend,
                "code_error_recovery": self.config.code_error_recovery,
            },
            separators=(",", ":"),
        )

    def _advertised_base_url(self, port: int) -> str:
        if self.config.advertise_base_url:
            return self.config.advertise_base_url.rstrip("/")
        return f"http://{self.config.host}:{port}"

    @property
    def _desktop_input_backend(self) -> str | None:
        return "x11_xtest" if self.config.desktop_input else None

    def _cleanup(self) -> None:
        try:
            self._preserve_crash_reports()
            for name, process in (
                ("blender", self.blender_process),
                ("xvfb", self.xvfb_process),
            ):
                if process is None:
                    continue
                try:
                    _terminate_process_group(process)
                except Exception as error:
                    self._audit_safely(
                        "process.cleanup_failed",
                        process=name,
                        pid=process.pid,
                        error=str(error),
                    )
                finally:
                    self._audit_safely(
                        "process.exited",
                        process=name,
                        pid=process.pid,
                        returncode=process.poll(),
                    )
            if self.lifecycle.state is EnvironmentState.RUNNING:
                self.lifecycle.request_termination()
            if self.lifecycle.state is EnvironmentState.STOPPING:
                self.lifecycle.mark_terminated()
            self._audit_safely("environment.stopped", final_state=self.lifecycle.state.value)
        finally:
            for stream in (self._blender_log, self._xvfb_log):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            try:
                self._active_path.unlink(missing_ok=True)
            except OSError:
                pass
            if self._runtime_created:
                shutil.rmtree(self.runtime_root, ignore_errors=True)
            if self._checkpoint_created:
                try:
                    if self.checkpoint_dir.exists():
                        shutil.rmtree(self.checkpoint_dir)
                except OSError as error:
                    self._audit_safely(
                        "checkpoint.cleanup_failed",
                        checkpoint_scope=self.checkpoint_scope.name,
                        error=str(error),
                    )
            self.lease.release()

    def _preserve_crash_reports(self) -> None:
        if not self.runtime_root.is_dir():
            return
        destination_root = self.workspace.resolve("trace/process")
        destination_root.mkdir(parents=True, exist_ok=True)
        for source in sorted(self.runtime_root.rglob("*.crash.txt")):
            if not source.is_file() or source.is_symlink():
                continue
            destination = destination_root / source.name
            suffix = 2
            while destination.exists():
                destination = destination_root / f"{source.stem}.{suffix}{source.suffix}"
                suffix += 1
            temporary = destination.with_name(f".{destination.name}.tmp")
            try:
                size = 0
                with source.open("rb") as reader, temporary.open("xb") as writer:
                    while chunk := reader.read(1024 * 1024):
                        writer.write(chunk)
                        size += len(chunk)
                    writer.flush()
                    os.fsync(writer.fileno())
                temporary.chmod(0o600)
                temporary.replace(destination)
                self._audit_safely(
                    "process.crash_report_preserved",
                    source=str(source.relative_to(self.runtime_root)),
                    path=str(destination.relative_to(self.workspace.root)),
                    bytes=size,
                )
            except OSError as error:
                temporary.unlink(missing_ok=True)
                self._audit_safely(
                    "process.crash_report_preservation_failed",
                    source=str(source),
                    error=str(error),
                )

    def _audit_safely(self, event: str, **fields: Any) -> None:
        try:
            self.audit.write(event, **fields)
        except Exception as error:
            print(f"Blender Driver audit write failed for {event}: {error}", file=sys.stderr)


async def _serve_endpoint(server: uvicorn.Server) -> BaseException | None:
    try:
        await server.serve()
    except asyncio.CancelledError:
        raise
    except BaseException as error:
        return error
    return None


def _describe_exception(error: BaseException) -> str:
    message = str(error)
    return f"{type(error).__name__}: {message}" if message else type(error).__name__


def active_environment(state_dir: Path | None = None) -> dict[str, Any] | None:
    root = state_dir or Path(f"/tmp/blender-driver-{os.getuid()}")
    path = root / "active.json"
    try:
        active = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None

    try:
        lock = (root / "environment.lock").open("a+b")
    except OSError:
        return None
    acquired = False
    try:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            lock.seek(0)
            try:
                owner_pid = int(lock.readline().strip())
            except ValueError:
                return None
            return active if active.get("supervisor_pid") == owner_pid else None

        path.unlink(missing_ok=True)
        return None
    except OSError:
        return None
    finally:
        if acquired:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        lock.close()


def _validate_id(name: str, value: str) -> None:
    if not SAFE_ID.fullmatch(value) or value in {".", ".."}:
        raise SupervisorError(
            f"{name} must be 1-128 characters using letters, digits, '.', '_' or '-'"
        )


def request_stop(state_dir: Path | None = None, reason: str = "cli_requested") -> dict[str, Any]:
    active = active_environment(state_dir)
    if active is None:
        raise SupervisorError("no active Environment")
    response = httpx.post(
        f"{active['service_url']}/stop",
        json={"reason": reason},
        timeout=5.0,
        trust_env=False,
    )
    response.raise_for_status()
    return response.json()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as stream:
        stream.bind(("127.0.0.1", 0))
        return int(stream.getsockname()[1])


def _terminate_process_group(process: subprocess.Popen[bytes]) -> None:
    leader_exited = process.poll() is not None
    try:
        os.killpg(process.pid, signal.SIGTERM)
        if leader_exited:
            # The leader can exit while descendants remain in its process group.
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5.0)
    except ProcessLookupError:
        pass
