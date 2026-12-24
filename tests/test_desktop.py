from __future__ import annotations

import asyncio
import io
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image
from Xlib import X, error

from blender_driver.audit import AuditStream
from blender_driver.bridge import RuntimeUnavailable
from blender_driver.bridge import RuntimeBridgeError
from blender_driver.desktop import (
    ACTION_BATCH_ADAPTER,
    ClickAction,
    DesktopFrame,
    DesktopInputIntegrityError,
    DesktopService,
    KeyAction,
    ScrollAction,
    StaleDesktopFrame,
    TypeTextAction,
    X11DesktopController,
    XTestActionCancelled,
    XTestInputBackend,
    _X11WindowCapture,
    _screenshot_pixel_change_ratio,
)
from blender_driver.state import EnvironmentLifecycle, EnvironmentState
from blender_driver.workspace import Workspace


class FakeController:
    frame_value = DesktopFrame(window_id=7, width=800, height=600, root_x=10, root_y=20)
    failure: Exception | None = None
    focused = False
    released = False

    def focus(self) -> None:
        self.focused = True

    def frame(self) -> DesktopFrame:
        if self.failure:
            raise self.failure
        return self.frame_value

    def screenshot(self) -> tuple[bytes, DesktopFrame]:
        if self.failure:
            raise self.failure
        output = io.BytesIO()
        image = Image.new("RGB", (2, 1), (10, 20, 30))
        image.putpixel((1, 0), (11, 20, 30))
        image.save(output, format="PNG")
        return output.getvalue(), self.frame_value

    def xtest_action(self, _action, _frame: DesktopFrame, *, cancel_event=None) -> None:
        return None

    def release_xtest_input(self, _frame: DesktopFrame | None = None) -> None:
        self.released = True

    def abort_xtest_connection(self) -> None:
        return None


class FakeDesktopBridge:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], str]] = []
        self.failure: Exception | None = None

    async def command(
        self, method: str, params: dict[str, Any] | None = None, *, request_id: str
    ) -> dict[str, Any]:
        if self.failure:
            raise self.failure
        self.calls.append((method, params or {}, request_id))
        return {"accepted": True, "scene_revision": 0}


class FakeInputBackend:
    name = "fake_input"

    def __init__(self) -> None:
        self.actions: list[tuple[object, DesktopFrame, str]] = []
        self.releases: list[tuple[DesktopFrame, str]] = []
        self.failure: Exception | None = None

    async def apply(self, action, frame: DesktopFrame, *, request_id: str):
        self.actions.append((action, frame, request_id))
        if self.failure:
            raise self.failure
        return {"accepted": True}

    async def release(self, frame: DesktopFrame, *, request_id: str) -> None:
        self.releases.append((frame, request_id))


def x11_window_capture(data: bytes) -> _X11WindowCapture:
    with Image.open(io.BytesIO(data)) as image:
        width, height = image.size
    return _X11WindowCapture(
        data=data,
        visible_data=data,
        visible_rect=(0, 0, width, height),
    )


@pytest.fixture
def desktop(tmp_path: Path) -> tuple[DesktopService, FakeDesktopBridge]:
    workspace = Workspace.create(tmp_path / "workspace")
    lifecycle = EnvironmentLifecycle("env-desktop")
    lifecycle.mark_ready()
    audit = AuditStream(
        workspace.resolve("trace/audit.jsonl"),
        environment_id=lifecycle.environment_id,
    )
    bridge = FakeDesktopBridge()
    controller = FakeController()
    service = DesktopService(
        lifecycle=lifecycle,
        workspace=workspace,
        audit=audit,
        controller=controller,  # type: ignore[arg-type]
        bridge=bridge,
        input_backend=XTestInputBackend(controller, bridge),  # type: ignore[arg-type]
        termination_requested=asyncio.Event(),
        command_lock=asyncio.Lock(),
    )
    return service, bridge


@pytest.mark.asyncio
async def test_desktop_screenshot_uses_declared_frame(
    desktop: tuple[DesktopService, FakeDesktopBridge],
) -> None:
    service, _ = desktop
    result = await service.screenshot(request_id="req-shot")
    assert result.data.startswith(b"\x89PNG")
    assert result.frame.width == 800
    assert service.workspace.resolve(result.artifact_path).read_bytes() == result.data


def test_screenshot_pixel_change_ratio_counts_changed_pixels() -> None:
    def png(pixels: list[tuple[int, int, int]], size: tuple[int, int] = (2, 2)) -> bytes:
        output = io.BytesIO()
        image = Image.new("RGB", size)
        image.putdata(pixels)
        image.save(output, format="PNG")
        return output.getvalue()

    baseline = png([(0, 0, 0)] * 4)
    one_changed = png([(0, 0, 1), (0, 0, 0), (0, 0, 0), (0, 0, 0)])

    assert _screenshot_pixel_change_ratio(baseline, baseline) == 0.0
    assert _screenshot_pixel_change_ratio(baseline, one_changed) == 0.25
    assert _screenshot_pixel_change_ratio(baseline, png([(0, 0, 0)] * 6, (3, 2))) == 1.0


def test_xtest_startup_probe_requires_viewport_change_and_restoration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = DesktopFrame(window_id=7, width=800, height=600, root_x=0, root_y=0)

    def png(color: tuple[int, int, int]) -> bytes:
        output = io.BytesIO()
        Image.new("RGB", (20, 20), color).save(output, format="PNG")
        return output.getvalue()

    baseline = png((10, 20, 30))
    screenshots = iter(
        [
            (baseline, frame),
            (png((30, 20, 10)), frame),
            (baseline, frame),
        ]
    )
    actions: list[object] = []
    controller = X11DesktopController(":90", 123)
    controller.frame = lambda: frame  # type: ignore[method-assign]
    controller.screenshot = lambda: next(screenshots)  # type: ignore[method-assign]
    controller.xtest_action = lambda action, observed: actions.append(action)  # type: ignore[method-assign]
    monkeypatch.setattr("blender_driver.desktop.time.sleep", lambda _delay: None)

    assert controller.verify_interactive_viewport_xtest() is True
    assert [action.type for action in actions] == ["move", "key", "key"]


def test_xtest_startup_probe_rejects_an_unresponsive_viewport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = DesktopFrame(window_id=7, width=800, height=600, root_x=0, root_y=0)
    output = io.BytesIO()
    Image.new("RGB", (20, 20), (10, 20, 30)).save(output, format="PNG")
    baseline = output.getvalue()
    actions: list[object] = []
    controller = X11DesktopController(":90", 123)
    controller.frame = lambda: frame  # type: ignore[method-assign]
    controller.screenshot = lambda: (baseline, frame)  # type: ignore[method-assign]
    controller.xtest_action = lambda action, observed: actions.append(action)  # type: ignore[method-assign]
    monkeypatch.setattr("blender_driver.desktop.time.sleep", lambda _delay: None)

    assert controller.verify_interactive_viewport_xtest() is False
    assert [action.type for action in actions] == ["move", "key", "key"]


def test_xtest_startup_probe_restores_toggle_after_capture_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = DesktopFrame(window_id=7, width=800, height=600, root_x=0, root_y=0)
    output = io.BytesIO()
    Image.new("RGB", (20, 20), (10, 20, 30)).save(output, format="PNG")
    screenshots = iter([(output.getvalue(), frame), RuntimeError("capture failed")])
    actions: list[object] = []
    controller = X11DesktopController(":90", 123)
    controller.frame = lambda: frame  # type: ignore[method-assign]

    def screenshot():
        result = next(screenshots)
        if isinstance(result, Exception):
            raise result
        return result

    controller.screenshot = screenshot  # type: ignore[method-assign]
    controller.xtest_action = lambda action, observed: actions.append(action)  # type: ignore[method-assign]
    monkeypatch.setattr("blender_driver.desktop.time.sleep", lambda _delay: None)

    with pytest.raises(RuntimeError, match="capture failed"):
        controller.verify_interactive_viewport_xtest()

    assert [action.type for action in actions] == ["move", "key", "key"]


@pytest.mark.asyncio
async def test_desktop_service_routes_the_whole_batch_through_one_selected_backend(
    desktop: tuple[DesktopService, FakeDesktopBridge],
) -> None:
    service, _bridge = desktop
    backend = FakeInputBackend()
    service.input_backend = backend
    batch = ACTION_BATCH_ADAPTER.validate_python(
        {
            "actions": [
                {"type": "move", "x": 1, "y": 2},
                {"type": "type_text", "text": "ab", "interval_ms": 1},
            ]
        }
    )

    result = await service.action(batch, request_id="req-backend")

    assert [item[0].type for item in backend.actions] == ["move", "type_text", "type_text"]
    assert [item[0].text for item in backend.actions[1:]] == ["a", "b"]
    assert _bridge.calls == []
    assert result["input_backend"] == "fake_input"


@pytest.mark.asyncio
async def test_selected_backend_releases_held_input_after_partial_failure(
    desktop: tuple[DesktopService, FakeDesktopBridge],
) -> None:
    service, _bridge = desktop
    backend = FakeInputBackend()
    service.input_backend = backend

    async def fail_second(action, frame: DesktopFrame, *, request_id: str):
        backend.actions.append((action, frame, request_id))
        if len(backend.actions) == 2:
            raise RuntimeBridgeError("backend failed")
        return {"accepted": True}

    backend.apply = fail_second  # type: ignore[method-assign]
    batch = ACTION_BATCH_ADAPTER.validate_python(
        {
            "actions": [
                {"type": "key", "key": "shift", "state": "down"},
                {"type": "key", "key": "a"},
                {"type": "key", "key": "shift", "state": "up"},
            ]
        }
    )

    with pytest.raises(RuntimeBridgeError, match="backend failed"):
        await service.action(batch, request_id="req-release")

    assert backend.releases == [(service.controller.frame_value, "req-release:release")]  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_concurrent_desktop_batches_are_not_interleaved(
    desktop: tuple[DesktopService, FakeDesktopBridge],
) -> None:
    service, _bridge = desktop
    backend = FakeInputBackend()
    service.input_backend = backend
    batch = ACTION_BATCH_ADAPTER.validate_python(
        {"actions": [{"type": "key", "key": "a"}, {"type": "key", "key": "b"}]}
    )

    await asyncio.gather(
        service.action(batch, request_id="req-one"),
        service.action(batch, request_id="req-two"),
    )

    assert [request_id.split(":")[0] for _, _, request_id in backend.actions] in (
        ["req-one", "req-one", "req-two", "req-two"],
        ["req-two", "req-two", "req-one", "req-one"],
    )


@pytest.mark.asyncio
async def test_every_desktop_action_and_delay_is_preserved(
    desktop: tuple[DesktopService, FakeDesktopBridge], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _bridge = desktop
    backend = FakeInputBackend()
    service.input_backend = backend
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr("blender_driver.desktop.asyncio.sleep", fake_sleep)
    batch = ACTION_BATCH_ADAPTER.validate_python(
        {
            "actions": [
                {"type": "focus"},
                {"type": "move", "x": 799, "y": 599},
                {"type": "click", "x": 0, "y": 0, "button": "right", "count": 3},
                {"type": "button", "button": "middle", "state": "down"},
                {"type": "button", "button": "middle", "state": "up"},
                {"type": "key", "key": "shift", "state": "down"},
                {"type": "key", "key": "shift", "state": "up"},
                {"type": "type_text", "text": "abc", "interval_ms": 5},
                {"type": "scroll", "dx": -2, "dy": 3},
                {"type": "wait", "milliseconds": 7},
            ]
        }
    )

    result = await service.action(batch, request_id="req-all")

    assert result["action_count"] == 10
    assert len(backend.actions) == 11
    assert [call[0].type for call in backend.actions] == [
        "focus",
        "move",
        "click",
        "button",
        "button",
        "key",
        "key",
        "type_text",
        "type_text",
        "type_text",
        "scroll",
    ]
    assert [call[2] for call in backend.actions] == [
        "req-all:0",
        "req-all:1",
        "req-all:2",
        "req-all:3",
        "req-all:4",
        "req-all:5",
        "req-all:6",
        "req-all:7:0",
        "req-all:7:1",
        "req-all:7:2",
        "req-all:8",
    ]
    assert [call[0].text for call in backend.actions[7:10]] == ["a", "b", "c"]
    assert delays == [0.005, 0.005, 0.007]
    assert service.controller.focused is True  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "payload",
    [
        {"actions": []},
        {"actions": [{"type": "focus"}] * 129},
        {"actions": [{"type": "focus", "extra": True}]},
        {"actions": [{"type": "click", "x": 0, "y": 0, "count": 0}]},
        {"actions": [{"type": "click", "x": 0, "y": 0, "count": 4}]},
        {"actions": [{"type": "key", "key": ""}]},
        {"actions": [{"type": "key", "key": "definitely-invalid"}]},
        {"actions": [{"type": "key", "key": "numpad1"}]},
        {"actions": [{"type": "key", "key": "F25"}]},
        {"actions": [{"type": "key", "key": "x" * 33}]},
        {"actions": [{"type": "type_text", "text": "x" * 4097}]},
        {"actions": [{"type": "type_text", "text": "x", "interval_ms": 1001}]},
        {"actions": [{"type": "scroll", "dx": 101}]},
        {"actions": [{"type": "wait", "milliseconds": 5001}]},
        {"actions": [{"type": "move", "x": True, "y": 0}]},
        {"actions": [{"type": "wait", "milliseconds": "10"}]},
        {"actions": [{"type": "click", "x": 0, "y": 0, "count": True}]},
        {"actions": [{"type": "key", "key": "shift", "state": "down"}]},
        {"actions": [{"type": "button", "button": "left", "state": "up"}]},
        {"actions": [{"type": "unknown"}]},
    ],
)
def test_desktop_action_schema_rejects_invalid_payloads(payload: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        ACTION_BATCH_ADAPTER.validate_python(payload)


def test_action_schema_rejects_excessive_batch_delay() -> None:
    with pytest.raises(Exception, match="delay exceeds 30000"):
        ACTION_BATCH_ADAPTER.validate_python(
            {"actions": [{"type": "wait", "milliseconds": 5000}] * 7}
        )

    with pytest.raises(Exception, match="delay exceeds 30000"):
        ACTION_BATCH_ADAPTER.validate_python(
            {"actions": [{"type": "type_text", "text": "x" * 32, "interval_ms": 1000}]}
        )


def test_action_schema_accepts_exact_delay_budget_and_single_character_interval() -> None:
    batch = ACTION_BATCH_ADAPTER.validate_python(
        {
            "actions": [
                {"type": "type_text", "text": "x" * 31, "interval_ms": 1000},
                {"type": "type_text", "text": "y", "interval_ms": 1000},
            ]
        }
    )
    assert len(batch.actions) == 2


@pytest.mark.parametrize("key", ["a", "7", "F1", "f24", "esc", "escape", "control"])
def test_action_schema_accepts_supported_keys(key: str) -> None:
    batch = ACTION_BATCH_ADAPTER.validate_python({"actions": [{"type": "key", "key": key}]})
    assert batch.actions[0].key == key  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_text_content_is_not_written_to_audit(
    desktop: tuple[DesktopService, FakeDesktopBridge],
) -> None:
    service, _ = desktop
    batch = ACTION_BATCH_ADAPTER.validate_python(
        {"actions": [{"type": "type_text", "text": "private text"}]}
    )
    await service.action(batch, request_id="req-text")
    audit = service.workspace.resolve("trace/audit.jsonl").read_text(encoding="utf-8")
    assert "private text" not in audit
    assert '"characters":12' in audit


@pytest.mark.asyncio
async def test_out_of_frame_action_is_rejected(
    desktop: tuple[DesktopService, FakeDesktopBridge],
) -> None:
    service, _ = desktop
    batch = ACTION_BATCH_ADAPTER.validate_python({"actions": [{"type": "move", "x": 800, "y": 0}]})
    with pytest.raises(ValueError, match="outside"):
        await service.action(batch, request_id="req-bounds")
    records = [
        json.loads(line)
        for line in service.workspace.resolve("trace/audit.jsonl").read_text().splitlines()
    ]
    assert records[-1]["event"] == "desktop.action_failed"
    assert records[-1]["failure_kind"] == "validation"
    assert records[-1]["action_index"] == 0


@pytest.mark.asyncio
async def test_runtime_failure_is_terminal(
    desktop: tuple[DesktopService, FakeDesktopBridge],
) -> None:
    service, bridge = desktop
    bridge.failure = RuntimeUnavailable("Blender stopped")
    batch = ACTION_BATCH_ADAPTER.validate_python({"actions": [{"type": "key", "key": "n"}]})
    with pytest.raises(RuntimeUnavailable):
        await service.action(batch, request_id="req-failure")
    assert service.lifecycle.state is EnvironmentState.FAILED
    assert service.termination_requested.is_set()


@pytest.mark.asyncio
async def test_command_failure_is_recoverable_and_audited(
    desktop: tuple[DesktopService, FakeDesktopBridge],
) -> None:
    service, bridge = desktop
    bridge.failure = RuntimeBridgeError("unsupported key")
    batch = ACTION_BATCH_ADAPTER.validate_python({"actions": [{"type": "key", "key": "b"}]})

    with pytest.raises(RuntimeBridgeError):
        await service.action(batch, request_id="req-command")

    assert service.lifecycle.state is EnvironmentState.RUNNING
    audit = service.workspace.resolve("trace/audit.jsonl").read_text()
    assert '"event":"desktop.action_failed"' in audit
    assert '"failure_kind":"command"' in audit


@pytest.mark.asyncio
async def test_input_integrity_failure_is_terminal(
    desktop: tuple[DesktopService, FakeDesktopBridge],
) -> None:
    service, _bridge = desktop
    backend = FakeInputBackend()
    backend.always_release_on_failure = True
    backend.failure = DesktopInputIntegrityError("keymap restore failed")
    service.input_backend = backend
    batch = ACTION_BATCH_ADAPTER.validate_python(
        {"actions": [{"type": "type_text", "text": "text"}]}
    )

    with pytest.raises(DesktopInputIntegrityError, match="keymap restore"):
        await service.action(batch, request_id="req-integrity")

    assert service.lifecycle.state is EnvironmentState.FAILED
    assert service.termination_requested.is_set()
    assert (
        '"failure_kind":"desktop_input_integrity"'
        in service.workspace.resolve("trace/audit.jsonl").read_text()
    )


@pytest.mark.asyncio
async def test_failed_input_cleanup_terminally_fails_environment(
    desktop: tuple[DesktopService, FakeDesktopBridge],
) -> None:
    service, _bridge = desktop
    backend = FakeInputBackend()
    backend.always_release_on_failure = True
    service.input_backend = backend

    async def fail_apply(action, frame, *, request_id: str):
        raise RuntimeUnavailable("runtime disconnected during input")

    async def fail_release(frame, *, request_id: str) -> None:
        raise DesktopInputIntegrityError("held Shift could not be released")

    backend.apply = fail_apply  # type: ignore[method-assign]
    backend.release = fail_release  # type: ignore[method-assign]
    batch = ACTION_BATCH_ADAPTER.validate_python({"actions": [{"type": "key", "key": "n"}]})

    with pytest.raises(RuntimeUnavailable, match="runtime disconnected"):
        await service.action(batch, request_id="req-cleanup-integrity")

    assert service.lifecycle.state is EnvironmentState.FAILED
    assert "held Shift could not be released" in (service.lifecycle.failure or "")
    assert service.termination_requested.is_set()
    audit = service.workspace.resolve("trace/audit.jsonl").read_text()
    assert '"event":"desktop.input_release_failed"' in audit
    assert '"failure_kind":"desktop_input_integrity"' in audit


@pytest.mark.asyncio
async def test_partial_batch_releases_held_input_and_audits_applied_work(
    desktop: tuple[DesktopService, FakeDesktopBridge],
) -> None:
    service, bridge = desktop

    async def fail_second(method: str, params=None, *, request_id: str):
        bridge.calls.append((method, params or {}, request_id))
        if ":1:" in request_id:
            raise RuntimeBridgeError("second action failed")
        return {"accepted": True, "scene_revision": 1}

    bridge.command = fail_second  # type: ignore[method-assign]
    batch = ACTION_BATCH_ADAPTER.validate_python(
        {
            "actions": [
                {"type": "key", "key": "shift", "state": "down"},
                {"type": "key", "key": "a"},
                {"type": "key", "key": "shift", "state": "up"},
            ]
        }
    )

    with pytest.raises(RuntimeBridgeError, match="second action failed"):
        await service.action(batch, request_id="req-partial")

    record = json.loads(service.workspace.resolve("trace/audit.jsonl").read_text().splitlines()[-1])
    assert record["failure_kind"] == "command"
    assert record["applied_count"] == 1
    assert record["scene_revision"] == 1


@pytest.mark.asyncio
async def test_completed_desktop_batch_audits_latest_scene_revision(
    desktop: tuple[DesktopService, FakeDesktopBridge],
) -> None:
    service, bridge = desktop
    revisions = iter([4, 5])

    async def advance(method: str, params=None, *, request_id: str):
        bridge.calls.append((method, params or {}, request_id))
        return {"accepted": True, "scene_revision": next(revisions)}

    bridge.command = advance  # type: ignore[method-assign]
    batch = ACTION_BATCH_ADAPTER.validate_python(
        {"actions": [{"type": "key", "key": "g"}, {"type": "key", "key": "enter"}]}
    )

    result = await service.action(batch, request_id="req-revision")

    assert result["scene_revision"] == 5
    record = json.loads(service.workspace.resolve("trace/audit.jsonl").read_text().splitlines()[-1])
    assert record["event"] == "desktop.action_completed"
    assert record["scene_revision"] == 5


@pytest.mark.asyncio
async def test_interval_typing_rechecks_service_state_between_characters(
    desktop: tuple[DesktopService, FakeDesktopBridge],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, bridge = desktop

    async def terminate_after_first(method: str, params=None, *, request_id: str):
        bridge.calls.append((method, params or {}, request_id))
        service.lifecycle.request_termination()
        return {"accepted": True, "scene_revision": 1}

    async def no_sleep(delay: float) -> None:
        return None

    bridge.command = terminate_after_first  # type: ignore[method-assign]
    monkeypatch.setattr("blender_driver.desktop.asyncio.sleep", no_sleep)
    batch = ACTION_BATCH_ADAPTER.validate_python(
        {"actions": [{"type": "type_text", "text": "abc", "interval_ms": 1}]}
    )

    with pytest.raises(Exception, match="service is stopping"):
        await service.action(batch, request_id="req-revoke")

    assert [call[0] for call in bridge.calls] == ["mark_desktop_mutation"]
    record = json.loads(service.workspace.resolve("trace/audit.jsonl").read_text().splitlines()[-1])
    assert record["failure_kind"] == "service_state"
    assert record["characters_applied"] == 1


@pytest.mark.asyncio
async def test_desktop_batch_has_hard_wall_clock_timeout(
    desktop: tuple[DesktopService, FakeDesktopBridge], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, bridge = desktop

    async def slow_command(method: str, params=None, *, request_id: str):
        await asyncio.sleep(0.05)
        return {"accepted": True, "scene_revision": 1}

    bridge.command = slow_command  # type: ignore[method-assign]
    monkeypatch.setattr("blender_driver.desktop.DESKTOP_BATCH_TIMEOUT_SECONDS", 0.01)
    batch = ACTION_BATCH_ADAPTER.validate_python({"actions": [{"type": "key", "key": "n"}]})

    with pytest.raises(RuntimeBridgeError, match="exceeded"):
        await service.action(batch, request_id="req-timeout")

    record = json.loads(service.workspace.resolve("trace/audit.jsonl").read_text().splitlines()[-1])
    assert record["failure_kind"] == "timeout"


@pytest.mark.asyncio
async def test_cancelled_batch_releases_held_input(
    desktop: tuple[DesktopService, FakeDesktopBridge],
) -> None:
    service, bridge = desktop
    batch = ACTION_BATCH_ADAPTER.validate_python(
        {
            "actions": [
                {"type": "key", "key": "shift", "state": "down"},
                {"type": "wait", "milliseconds": 5000},
                {"type": "key", "key": "shift", "state": "up"},
            ]
        }
    )
    task = asyncio.create_task(service.action(batch, request_id="req-cancel"))
    while not bridge.calls:
        await asyncio.sleep(0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert service.controller.released is True  # type: ignore[attr-defined]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "controller_error",
    [RuntimeError("window disappeared"), ValueError("window disappeared")],
)
async def test_controller_failures_are_audited(
    desktop: tuple[DesktopService, FakeDesktopBridge],
    controller_error: Exception,
) -> None:
    service, _ = desktop
    controller = service.controller
    controller.failure = controller_error  # type: ignore[attr-defined]

    with pytest.raises(type(controller_error), match="window disappeared"):
        await service.screenshot(request_id="req-shot-fail")
    screenshot_audit = service.workspace.resolve("trace/audit.jsonl").read_text()
    assert '"event":"desktop.screenshot_failed"' in screenshot_audit

    batch = ACTION_BATCH_ADAPTER.validate_python({"actions": [{"type": "focus"}]})
    with pytest.raises(type(controller_error), match="window disappeared"):
        await service.action(batch, request_id="req-frame-fail")
    records = [
        json.loads(line)
        for line in service.workspace.resolve("trace/audit.jsonl").read_text().splitlines()
    ]
    action_records = [
        record
        for record in records
        if record.get("request_id") == "req-frame-fail"
        and record["event"] == "desktop.action_failed"
    ]
    assert len(action_records) == 1
    assert action_records[0]["failure_kind"] == "desktop_frame"
    assert action_records[0]["action_index"] is None


@pytest.mark.asyncio
async def test_desktop_screenshot_rejects_uniform_pixels(
    desktop: tuple[DesktopService, FakeDesktopBridge],
) -> None:
    service, _ = desktop
    output = io.BytesIO()
    Image.new("RGB", (2, 2), (0, 0, 0)).save(output, format="PNG")
    service.controller.screenshot = lambda: (output.getvalue(), service.controller.frame_value)  # type: ignore[attr-defined,method-assign]

    with pytest.raises(RuntimeError, match="fully uniform"):
        await service.screenshot(request_id="req-uniform")


@pytest.mark.parametrize(
    ("raw", "expected_pixel"),
    [
        (b"\x00\x00\xff\x00", (255, 0, 0)),
        (b"\x00\xff\x00", (0, 255, 0)),
    ],
)
def test_x11_screenshot_converts_bgr_pixels_to_png(
    raw: bytes, expected_pixel: tuple[int, int, int]
) -> None:
    frame = DesktopFrame(window_id=9, width=2, height=1, root_x=2, root_y=3)
    second = b"\x00\x00\x00\x00" if len(raw) == 4 else b"\x00\x00\x00"
    window = SimpleNamespace(get_image=lambda *args: SimpleNamespace(data=raw + second))
    connection = SimpleNamespace(
        screen=lambda: SimpleNamespace(width_in_pixels=100, height_in_pixels=100),
        sync=lambda: None,
    )
    controller = X11DesktopController(":90", 123)
    controller._target = lambda: (connection, window, frame)  # type: ignore[method-assign]

    data, returned_frame = controller.screenshot()

    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    assert returned_frame == frame
    with Image.open(io.BytesIO(data)) as image:
        assert image.getpixel((0, 0)) == expected_pixel


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (None, "did not return"),
        (b"\x00\x00", "Unsupported X11 pixel size"),
    ],
)
def test_x11_screenshot_rejects_invalid_pixels(raw: bytes | None, message: str) -> None:
    frame = DesktopFrame(window_id=9, width=1, height=1, root_x=0, root_y=0)
    window = SimpleNamespace(
        get_image=lambda *args: None if raw is None else SimpleNamespace(data=raw)
    )
    controller = X11DesktopController(":90", 123)
    connection = SimpleNamespace(
        screen=lambda: SimpleNamespace(width_in_pixels=100, height_in_pixels=100),
        sync=lambda: None,
    )
    controller._target = lambda: (connection, window, frame)  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match=message):
        controller.screenshot()


def test_x11_screenshot_pads_partially_offscreen_window_without_changing_frame() -> None:
    frame = DesktopFrame(window_id=9, width=2, height=2, root_x=0, root_y=-1)
    raw = b"\x00\x00\xff\x00\x00\xff\x00\x00"
    calls: list[tuple[Any, ...]] = []
    window = SimpleNamespace(
        get_image=lambda *args: calls.append(args) or SimpleNamespace(data=raw)
    )
    connection = SimpleNamespace(
        screen=lambda: SimpleNamespace(width_in_pixels=2, height_in_pixels=1),
        sync=lambda: None,
    )
    controller = X11DesktopController(":90", 123)
    controller._target = lambda: (connection, window, frame)  # type: ignore[method-assign]

    data, returned_frame = controller.screenshot()

    assert returned_frame == frame
    assert calls[0][:4] == (0, 1, 2, 1)
    with Image.open(io.BytesIO(data)) as image:
        assert image.size == (2, 2)
        assert [image.getpixel((x, 0)) for x in range(2)] == [(0, 0, 0), (0, 0, 0)]
        assert [image.getpixel((x, 1)) for x in range(2)] == [(255, 0, 0), (0, 255, 0)]


def test_x11_normalizes_partially_offscreen_window_on_managed_display() -> None:
    before = DesktopFrame(
        window_id=9,
        width=1280,
        height=800,
        root_x=-387,
        root_y=223,
        screen_width=1280,
        screen_height=800,
    )
    after = DesktopFrame(
        window_id=9,
        width=1280,
        height=800,
        root_x=0,
        root_y=0,
        screen_width=1280,
        screen_height=800,
    )
    calls: list[tuple[str, object]] = []
    window = SimpleNamespace(configure=lambda **value: calls.append(("configure", value)))
    connection = SimpleNamespace(sync=lambda: calls.append(("sync", None)))
    controller = X11DesktopController(":90", 123, normalize_windows=True)
    controller._frame_for_window = lambda *_args: after  # type: ignore[method-assign]
    controller._wait_for_normalized_window_redraw = (  # type: ignore[method-assign]
        lambda *_args, **kwargs: calls.append(("wait", kwargs))
    )

    normalized = controller._normalize_window(connection, window, before)

    assert normalized == after
    assert calls == [
        ("configure", {"x": 0, "y": 0}),
        ("sync", None),
        (
            "wait",
            {
                "normalized_frame": after,
            },
        ),
    ]


def test_x11_does_not_move_partially_offscreen_native_window() -> None:
    frame = DesktopFrame(
        window_id=9,
        width=1104,
        height=625,
        root_x=104,
        root_y=-189,
        screen_width=1280,
        screen_height=800,
    )
    window = SimpleNamespace(
        configure=lambda **_value: (_ for _ in ()).throw(
            AssertionError("native window must not move")
        )
    )
    connection = SimpleNamespace(
        sync=lambda: (_ for _ in ()).throw(AssertionError("native window must not sync"))
    )
    controller = X11DesktopController(":0", 123)

    assert controller._normalize_window(connection, window, frame) == frame


def test_x11_normalizes_oversized_managed_window_to_screen_origin() -> None:
    before = DesktopFrame(
        window_id=9,
        width=1600,
        height=900,
        root_x=120,
        root_y=80,
        screen_width=1280,
        screen_height=800,
    )
    after = DesktopFrame(
        window_id=9,
        width=1600,
        height=900,
        root_x=0,
        root_y=0,
        screen_width=1280,
        screen_height=800,
    )
    calls: list[dict[str, int]] = []
    window = SimpleNamespace(configure=lambda **value: calls.append(value))
    connection = SimpleNamespace(sync=lambda: None)
    controller = X11DesktopController(":90", 123, normalize_windows=True)
    controller._frame_for_window = lambda *_args: after  # type: ignore[method-assign]
    controller._wait_for_normalized_window_redraw = (  # type: ignore[method-assign]
        lambda *_args, **_kwargs: None
    )

    assert controller._normalize_window(connection, window, before) == after
    assert calls == [{"x": 0, "y": 0}]


def test_x11_oversized_managed_window_checks_only_uniform_visible_pixels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = DesktopFrame(9, 16, 9, 0, 0, 12, 8)
    raw = bytes((0, 0, 255, 0)) * (12 * 8)
    window = SimpleNamespace(
        get_image=lambda *_args: SimpleNamespace(data=raw),
        get_wm_name=lambda: "Blender",
    )
    connection = SimpleNamespace(
        screen=lambda: SimpleNamespace(width_in_pixels=12, height_in_pixels=8),
        sync=lambda: None,
    )
    monkeypatch.setattr("blender_driver.desktop.X11_WINDOW_NORMALIZE_TIMEOUT_SECONDS", 0.0)
    controller = X11DesktopController(":90", 123, normalize_windows=True)

    capture = controller._capture_window(connection, window, frame)
    assert capture.visible_rect == (0, 0, 12, 8)
    with Image.open(io.BytesIO(capture.data)) as padded:
        assert padded.size == (16, 9)
    with Image.open(io.BytesIO(capture.visible_data)) as visible:
        assert visible.size == (12, 8)

    with pytest.raises(RuntimeError, match="did not redraw"):
        controller._wait_for_normalized_window_redraw(
            connection,
            window,
            normalized_frame=frame,
        )


def test_x11_native_partial_offscreen_rejects_uniform_visible_pixels() -> None:
    frame = DesktopFrame(9, 4, 4, 0, -2, 4, 4)
    raw = bytes((0, 0, 255, 0)) * (4 * 2)
    window = SimpleNamespace(id=9, get_image=lambda *_args: SimpleNamespace(data=raw))
    connection = SimpleNamespace(
        screen=lambda: SimpleNamespace(width_in_pixels=4, height_in_pixels=4),
        sync=lambda: None,
    )
    controller = X11DesktopController(":0", 123)
    controller._target = lambda: (connection, window, frame)  # type: ignore[method-assign]
    controller._find_windows = lambda _connection: [window]  # type: ignore[method-assign]

    capture = controller._capture_window(connection, window, frame)
    assert isinstance(capture, _X11WindowCapture)
    assert capture.visible_rect == (0, 2, 4, 2)

    with pytest.raises(RuntimeError, match="fully uniform"):
        controller.screenshot()


def test_x11_waits_until_normalized_window_has_dense_visual_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    normalized = DesktopFrame(9, 4, 2, 0, 0, 4, 2)

    def png(pixels: list[tuple[int, int, int]]) -> bytes:
        output = io.BytesIO()
        image = Image.new("RGB", (4, 2))
        image.putdata(pixels)
        image.save(output, format="PNG")
        return output.getvalue()

    stale = png([(255, 0, 0)] * 8)
    redrawn = png(
        [
            (1, 2, 3),
            (1, 2, 3),
            (10, 20, 30),
            (40, 50, 60),
            (4, 5, 6),
            (4, 5, 6),
            (20, 30, 40),
            (50, 60, 70),
        ]
    )
    captures = iter([x11_window_capture(stale), x11_window_capture(redrawn)])
    sleeps: list[float] = []
    monkeypatch.setattr("blender_driver.desktop.time.sleep", sleeps.append)
    controller = X11DesktopController(":90", 123, normalize_windows=True)
    controller._capture_window = lambda *_args: next(captures)  # type: ignore[method-assign]

    controller._wait_for_normalized_window_redraw(
        SimpleNamespace(),
        SimpleNamespace(),
        normalized_frame=normalized,
    )

    assert sleeps == [0.1]


def test_x11_render_window_gets_extended_normalized_redraw_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = DesktopFrame(9, 4, 2, 0, 0, 4, 2)

    def png(pixels: list[tuple[int, int, int]]) -> bytes:
        output = io.BytesIO()
        image = Image.new("RGB", (4, 2))
        image.putdata(pixels)
        image.save(output, format="PNG")
        return output.getvalue()

    stale = png([(255, 0, 0)] * 8)
    redrawn = png(
        [
            (1, 2, 3),
            (1, 2, 3),
            (10, 20, 30),
            (40, 50, 60),
            (4, 5, 6),
            (4, 5, 6),
            (20, 30, 40),
            (50, 60, 70),
        ]
    )
    captures = iter([x11_window_capture(stale), x11_window_capture(redrawn)])
    times = iter([100.0, 110.0])
    sleeps: list[float] = []
    monkeypatch.setattr("blender_driver.desktop.time.monotonic", lambda: next(times))
    monkeypatch.setattr("blender_driver.desktop.time.sleep", sleeps.append)
    controller = X11DesktopController(":90", 123, normalize_windows=True)
    controller._capture_window = lambda *_args: next(captures)  # type: ignore[method-assign]
    window = SimpleNamespace(get_wm_name=lambda: b"Blender Render")

    controller._wait_for_normalized_window_redraw(
        SimpleNamespace(),
        window,
        normalized_frame=frame,
    )

    assert sleeps == [0.1]


def test_x11_normalized_window_redraw_timeout_is_explicit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = DesktopFrame(9, 2, 2, 0, 0, 2, 2)

    def png(color: tuple[int, int, int]) -> bytes:
        output = io.BytesIO()
        Image.new("RGB", (2, 2), color).save(output, format="PNG")
        return output.getvalue()

    monkeypatch.setattr("blender_driver.desktop.X11_WINDOW_NORMALIZE_TIMEOUT_SECONDS", 0.0)
    controller = X11DesktopController(":90", 123, normalize_windows=True)
    controller._capture_window = lambda *_args: x11_window_capture(  # type: ignore[method-assign]
        png((255, 0, 0))
    )

    with pytest.raises(RuntimeError, match="did not redraw"):
        controller._wait_for_normalized_window_redraw(
            SimpleNamespace(),
            SimpleNamespace(),
            normalized_frame=frame,
        )


def test_x11_screenshot_repairs_focus_after_uniform_render_window() -> None:
    preferred = SimpleNamespace(id=12)
    calls: list[tuple[str, object]] = []
    main = SimpleNamespace(
        id=11,
        configure=lambda **kwargs: calls.append(("configure", kwargs)),
        set_input_focus=lambda *args: calls.append(("focus", args)),
    )
    connection = SimpleNamespace(sync=lambda: calls.append(("sync", None)))
    preferred_frame = DesktopFrame(12, 2, 2, 0, 0)
    main_frame = DesktopFrame(11, 2, 2, 0, 0)

    def screenshot_data(color: tuple[int, int, int], *, varied: bool = False) -> bytes:
        output = io.BytesIO()
        image = Image.new("RGB", (2, 2), color)
        if varied:
            image.putpixel((1, 1), (255, 255, 255))
        image.save(output, format="PNG")
        return output.getvalue()

    controller = X11DesktopController(":90", 123)
    controller._target = lambda: (connection, preferred, preferred_frame)  # type: ignore[method-assign]
    controller._find_windows = lambda _connection: [preferred, main]  # type: ignore[method-assign]
    controller._frame_for_window = lambda _connection, window: (  # type: ignore[method-assign]
        preferred_frame if window is preferred else main_frame
    )
    controller._capture_window = lambda _connection, window, _frame: (  # type: ignore[method-assign]
        x11_window_capture(screenshot_data((0, 0, 0)))
        if window is preferred
        else x11_window_capture(screenshot_data((10, 20, 30), varied=True))
    )

    data, selected_frame = controller.screenshot()

    with Image.open(io.BytesIO(data)) as image:
        assert image.getpixel((1, 1)) == (255, 255, 255)
    assert selected_frame == main_frame
    assert controller._window is main
    assert calls == [
        ("configure", {"stack_mode": X.Above}),
        ("focus", (X.RevertToParent, X.CurrentTime)),
        ("sync", None),
    ]


def test_x11_screenshot_continues_after_fallback_focus_race() -> None:
    class SimulatedXError(error.XError):
        def __init__(self) -> None:
            Exception.__init__(self, "window disappeared")

    preferred = SimpleNamespace(id=12)
    disappeared = SimpleNamespace(
        id=13,
        configure=lambda **_kwargs: (_ for _ in ()).throw(SimulatedXError()),
        set_input_focus=lambda *_args: None,
    )
    calls: list[str] = []
    main = SimpleNamespace(
        id=11,
        configure=lambda **_kwargs: calls.append("configure"),
        set_input_focus=lambda *_args: calls.append("focus"),
    )
    connection = SimpleNamespace(sync=lambda: calls.append("sync"))
    frames = {
        12: DesktopFrame(12, 2, 2, 0, 0),
        13: DesktopFrame(13, 2, 2, 0, 0),
        11: DesktopFrame(11, 2, 2, 0, 0),
    }

    def screenshot_data(*, uniform: bool) -> bytes:
        output = io.BytesIO()
        image = Image.new("RGB", (2, 2), (0, 0, 0))
        if not uniform:
            image.putpixel((1, 1), (255, 255, 255))
        image.save(output, format="PNG")
        return output.getvalue()

    controller = X11DesktopController(":90", 123)
    controller._target = lambda: (connection, preferred, frames[12])  # type: ignore[method-assign]
    controller._find_windows = lambda _connection: [  # type: ignore[method-assign]
        preferred,
        disappeared,
        main,
    ]
    controller._frame_for_window = lambda _connection, window: frames[window.id]  # type: ignore[method-assign]
    controller._capture_window = lambda _connection, window, _frame: x11_window_capture(  # type: ignore[method-assign]
        screenshot_data(uniform=window is preferred)
    )

    _, selected_frame = controller.screenshot()

    assert selected_frame == frames[11]
    assert controller._window is main
    assert calls == ["configure", "focus", "sync"]


def test_x11_screenshot_rejects_when_all_managed_candidates_are_uniform() -> None:
    preferred = SimpleNamespace(id=12)
    secondary = SimpleNamespace(id=11)
    connection = SimpleNamespace()
    frame = DesktopFrame(12, 2, 2, 0, 0)
    output = io.BytesIO()
    Image.new("RGB", (2, 2), (0, 0, 0)).save(output, format="PNG")
    uniform = output.getvalue()

    controller = X11DesktopController(":90", 123)
    controller._target = lambda: (connection, preferred, frame)  # type: ignore[method-assign]
    controller._find_windows = lambda _connection: [preferred, secondary]  # type: ignore[method-assign]
    controller._frame_for_window = lambda _connection, _window: DesktopFrame(  # type: ignore[method-assign]
        11, 2, 2, 0, 0
    )
    controller._capture_window = lambda *_args: x11_window_capture(  # type: ignore[method-assign]
        uniform
    )

    with pytest.raises(RuntimeError, match="fully uniform"):
        controller.screenshot()
    assert controller._window is None


def test_x11_screenshot_repairs_after_preferred_capture_xerror() -> None:
    class SimulatedXError(error.XError):
        def __init__(self) -> None:
            Exception.__init__(self, "window disappeared")

    preferred = SimpleNamespace(id=12)
    calls: list[str] = []
    main = SimpleNamespace(
        id=11,
        configure=lambda **_kwargs: calls.append("configure"),
        set_input_focus=lambda *_args: calls.append("focus"),
    )
    connection = SimpleNamespace(sync=lambda: calls.append("sync"))
    preferred_frame = DesktopFrame(12, 2, 2, 0, 0)
    main_frame = DesktopFrame(11, 2, 2, 0, 0)
    output = io.BytesIO()
    image = Image.new("RGB", (2, 2), (0, 0, 0))
    image.putpixel((1, 1), (255, 255, 255))
    image.save(output, format="PNG")

    controller = X11DesktopController(":90", 123)
    controller._target = lambda: (connection, preferred, preferred_frame)  # type: ignore[method-assign]
    controller._find_windows = lambda _connection: [preferred, main]  # type: ignore[method-assign]
    controller._frame_for_window = lambda _connection, _window: main_frame  # type: ignore[method-assign]

    def capture(_connection: object, window: object, _frame: DesktopFrame) -> _X11WindowCapture:
        if window is preferred:
            raise SimulatedXError()
        return x11_window_capture(output.getvalue())

    controller._capture_window = capture  # type: ignore[method-assign]

    _, selected_frame = controller.screenshot()

    assert selected_frame == main_frame
    assert controller._window is main
    assert calls == ["configure", "focus", "sync"]


def test_x11_screenshot_does_not_search_when_preferred_is_nonuniform() -> None:
    preferred = SimpleNamespace(id=12)
    frame = DesktopFrame(12, 2, 2, 0, 0)
    output = io.BytesIO()
    image = Image.new("RGB", (2, 2), (0, 0, 0))
    image.putpixel((1, 1), (255, 255, 255))
    image.save(output, format="PNG")
    controller = X11DesktopController(":90", 123)
    controller._target = lambda: (object(), preferred, frame)  # type: ignore[method-assign]
    controller._capture_window = lambda *_args: x11_window_capture(  # type: ignore[method-assign]
        output.getvalue()
    )
    controller._find_windows = lambda _connection: (_ for _ in ()).throw(  # type: ignore[method-assign]
        AssertionError("fallback search must not run")
    )

    _, selected_frame = controller.screenshot()

    assert selected_frame == frame


def test_x11_screenshot_rejects_fully_offscreen_window() -> None:
    frame = DesktopFrame(window_id=9, width=2, height=2, root_x=0, root_y=-3)
    connection = SimpleNamespace(
        screen=lambda: SimpleNamespace(width_in_pixels=2, height_in_pixels=2),
        sync=lambda: None,
    )
    controller = X11DesktopController(":90", 123)
    controller._target = lambda: (connection, object(), frame)  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="no visible pixels"):
        controller.screenshot()


def test_x11_connection_is_opened_lazily_and_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []
    connection = object()

    def open_display(name: str):
        opened.append(name)
        return connection

    monkeypatch.setattr("blender_driver.desktop.display.Display", open_display)
    controller = X11DesktopController(":91", 123)

    assert controller._connection() is connection
    assert controller._connection() is connection
    assert opened == [":91"]


class FakeXTestWindow:
    id = 77

    def __init__(self) -> None:
        self.focus_calls: list[tuple[int, int]] = []
        self.configure_calls: list[dict[str, int]] = []

    def configure(self, **kwargs: int) -> None:
        self.configure_calls.append(kwargs)

    def set_input_focus(self, revert_to: int, timestamp: int) -> None:
        self.focus_calls.append((revert_to, timestamp))


class FakeXTestConnection:
    def __init__(self, *, focused_id: int = 77, extension: bool = True) -> None:
        self.display = SimpleNamespace(info=SimpleNamespace(min_keycode=8, max_keycode=12))
        self.root = SimpleNamespace(id=1)
        self.focused = SimpleNamespace(id=focused_id)
        self.extension = extension
        self.sync_count = 0
        self.mapping_changes: list[tuple[int, list[tuple[int, ...]]]] = []
        self.mapping = [
            (ord("a"), ord("A")),
            (ord("1"), ord("!")),
            (0xFFE1, 0),
            (0, 0),
            (0, 0),
        ]

    def has_extension(self, name: str) -> bool:
        assert name == "XTEST"
        return self.extension

    def get_input_focus(self):
        return SimpleNamespace(focus=self.focused)

    def screen(self):
        return SimpleNamespace(root=self.root)

    def sync(self) -> None:
        self.sync_count += 1

    def keysym_to_keycode(self, keysym: int) -> int:
        return {0xFFE1: 10, 0xFF1B: 11}.get(keysym, 0)

    def get_keyboard_mapping(self, first: int, count: int):
        assert (first, count) == (8, 5)
        return self.mapping

    def change_keyboard_mapping(self, first: int, mapping: list[tuple[int, ...]]) -> None:
        self.mapping_changes.append((first, mapping))


def _xtest_controller(
    connection: FakeXTestConnection | None = None,
    *,
    frame: DesktopFrame | None = None,
) -> tuple[X11DesktopController, FakeXTestConnection, FakeXTestWindow, DesktopFrame]:
    selected = connection or FakeXTestConnection()
    window = FakeXTestWindow()
    selected_frame = frame or DesktopFrame(
        window_id=77,
        width=800,
        height=600,
        root_x=10,
        root_y=20,
        screen_width=1280,
        screen_height=800,
    )
    controller = X11DesktopController(":90", 123)
    controller._target = lambda: (selected, window, selected_frame)  # type: ignore[method-assign]
    controller._display = selected  # type: ignore[assignment]
    return controller, selected, window, selected_frame


def test_xtest_click_targets_root_coordinates_and_delays_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, connection, _window, frame = _xtest_controller()
    events: list[tuple[int, int, dict[str, Any]]] = []
    monkeypatch.setattr(
        "blender_driver.desktop.xtest.fake_input",
        lambda _connection, event_type, detail=0, **kwargs: events.append(
            (event_type, detail, kwargs)
        ),
    )

    controller.xtest_action(ClickAction(type="click", x=100, y=200, button="right", count=2), frame)

    assert events[0] == (X.MotionNotify, 0, {"x": 110, "y": 220, "root": connection.root})
    assert [(event, detail) for event, detail, _ in events[1:]] == [
        (X.ButtonPress, 3),
        (X.ButtonRelease, 3),
        (X.ButtonPress, 3),
        (X.ButtonRelease, 3),
    ]
    assert events[2][2]["time"] == 5
    assert controller._xtest_buttons == set()


def test_xtest_text_uses_keyboard_mapping_and_balances_shift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, _connection, _window, frame = _xtest_controller()
    events: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "blender_driver.desktop.xtest.fake_input",
        lambda _connection, event_type, detail=0, **_kwargs: events.append((event_type, detail)),
    )

    controller.xtest_action(TypeTextAction(type="type_text", text="aA!"), frame)

    assert events == [
        (X.KeyPress, 8),
        (X.KeyRelease, 8),
        (X.KeyPress, 10),
        (X.KeyPress, 8),
        (X.KeyRelease, 8),
        (X.KeyRelease, 10),
        (X.KeyPress, 10),
        (X.KeyPress, 9),
        (X.KeyRelease, 9),
        (X.KeyRelease, 10),
    ]
    assert controller._xtest_keys == set()


def test_xtest_rejects_stale_frame_missing_extension_and_offscreen_pointer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("blender_driver.desktop.xtest.fake_input", lambda *args, **kwargs: None)
    controller, _connection, _window, current = _xtest_controller()
    stale = DesktopFrame(**{**current.__dict__, "window_id": 88})
    with pytest.raises(RuntimeError, match="frame is stale"):
        controller.xtest_action(KeyAction(type="key", key="escape"), stale)

    controller, _connection, _window, frame = _xtest_controller(
        FakeXTestConnection(extension=False)
    )
    with pytest.raises(RuntimeError, match="XTEST extension"):
        controller.xtest_action(KeyAction(type="key", key="escape"), frame)

    offscreen = DesktopFrame(
        window_id=77,
        width=800,
        height=600,
        root_x=-100,
        root_y=0,
        screen_width=1280,
        screen_height=800,
    )
    controller, _connection, _window, frame = _xtest_controller(frame=offscreen)
    with pytest.raises(ValueError, match="physical X11 screen"):
        controller.xtest_action(ClickAction(type="click", x=0, y=1), frame)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("width", 799),
        ("height", 599),
        ("root_x", 11),
        ("root_y", 21),
        ("screen_width", 1279),
        ("screen_height", 799),
    ],
)
def test_xtest_rejects_same_window_after_geometry_changes(
    monkeypatch: pytest.MonkeyPatch, field: str, value: int
) -> None:
    monkeypatch.setattr("blender_driver.desktop.xtest.fake_input", lambda *args, **kwargs: None)
    current = DesktopFrame(
        window_id=77,
        width=800,
        height=600,
        root_x=10,
        root_y=20,
        screen_width=1280,
        screen_height=800,
    )
    changed = DesktopFrame(**{**current.__dict__, field: value})
    controller, _connection, _window, _frame = _xtest_controller(frame=changed)

    with pytest.raises(StaleDesktopFrame, match="geometry changed"):
        controller.xtest_action(KeyAction(type="key", key="n"), current)


def test_xtest_allows_global_release_after_a_modal_changes_the_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, _connection, _window, current = _xtest_controller()
    events: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "blender_driver.desktop.xtest.fake_input",
        lambda _connection, event_type, detail=0, **_kwargs: events.append((event_type, detail)),
    )
    controller.xtest_action(KeyAction(type="key", key="shift", state="down"), current)
    stale = DesktopFrame(**{**current.__dict__, "window_id": 88})

    controller.xtest_action(KeyAction(type="key", key="shift", state="up"), stale)

    assert events == [(X.KeyPress, 10), (X.KeyRelease, 10)]
    assert controller._xtest_keys == set()


def test_xtest_focuses_exact_managed_window_and_releases_held_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = FakeXTestConnection(focused_id=99)
    controller, _connection, window, frame = _xtest_controller(connection)
    events: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "blender_driver.desktop.xtest.fake_input",
        lambda _connection, event_type, detail=0, **_kwargs: events.append((event_type, detail)),
    )

    controller.xtest_action(KeyAction(type="key", key="shift", state="down"), frame)
    controller.release_xtest_input(frame)

    assert window.focus_calls == [(X.RevertToParent, X.CurrentTime)]
    assert window.configure_calls == [{"stack_mode": X.Above}]
    assert events == [(X.KeyPress, 10), (X.KeyRelease, 10)]
    assert controller._xtest_keys == set()


def test_xtest_failed_release_remains_tracked_for_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, _connection, _window, frame = _xtest_controller()
    fail_release = True

    def inject(_connection, event_type, detail=0, **_kwargs) -> None:
        if fail_release and event_type == X.KeyRelease:
            raise RuntimeError("XTEST release failed")

    monkeypatch.setattr("blender_driver.desktop.xtest.fake_input", inject)
    controller.xtest_action(KeyAction(type="key", key="shift", state="down"), frame)

    with pytest.raises(RuntimeError, match="release failed"):
        controller.xtest_action(KeyAction(type="key", key="shift", state="up"), frame)
    assert controller._xtest_keys == {10}

    fail_release = False
    controller.release_xtest_input(frame)
    assert controller._xtest_keys == set()


def test_xtest_release_attempts_every_held_input_before_failing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, _connection, _window, frame = _xtest_controller()
    controller._xtest_buttons = {1, 2}
    controller._xtest_keys = {10, 11}
    attempted: list[tuple[int, int]] = []

    def inject(_connection, event_type, detail=0, **_kwargs) -> None:
        attempted.append((event_type, detail))
        if detail in {1, 10}:
            raise RuntimeError("release rejected")

    monkeypatch.setattr("blender_driver.desktop.xtest.fake_input", inject)

    with pytest.raises(DesktopInputIntegrityError, match="2 XTEST"):
        controller.release_xtest_input(frame)

    assert attempted == [
        (X.ButtonRelease, 1),
        (X.ButtonRelease, 2),
        (X.KeyRelease, 10),
        (X.KeyRelease, 11),
    ]
    assert controller._xtest_buttons == {1}
    assert controller._xtest_keys == {10}


def test_xtest_scroll_maps_both_axes_and_unicode_uses_a_temporary_keymap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, _connection, _window, frame = _xtest_controller()
    events: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "blender_driver.desktop.xtest.fake_input",
        lambda _connection, event_type, detail=0, **_kwargs: events.append((event_type, detail)),
    )

    controller.xtest_action(ScrollAction(type="scroll", dx=-1, dy=2), frame)
    assert [(event, detail) for event, detail in events if event == X.ButtonPress] == [
        (X.ButtonPress, 4),
        (X.ButtonPress, 4),
        (X.ButtonPress, 6),
    ]

    controller.xtest_action(TypeTextAction(type="type_text", text="中"), frame)
    assert events[-2:] == [(X.KeyPress, 11), (X.KeyRelease, 11)]
    assert _connection.mapping_changes == [
        (11, [(0x01004E2D, 0)]),
        (11, [(0, 0)]),
    ]


def test_xtest_unicode_restores_keymap_when_injection_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, connection, _window, frame = _xtest_controller()

    def fail_release(_connection, event_type, detail=0, **_kwargs) -> None:
        if event_type == X.KeyRelease:
            raise RuntimeError("release failed")

    monkeypatch.setattr("blender_driver.desktop.xtest.fake_input", fail_release)

    with pytest.raises(RuntimeError, match="release failed"):
        controller.xtest_action(TypeTextAction(type="type_text", text="中"), frame)

    assert connection.mapping_changes[-1] == (11, [(0, 0)])
    assert controller._xtest_keys == {11}


def test_xtest_unicode_reports_restore_failure_as_terminal_integrity_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, connection, _window, frame = _xtest_controller()
    calls = 0

    def change_mapping(first: int, mapping: list[tuple[int, ...]]) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("mapping restore failed")

    connection.change_keyboard_mapping = change_mapping  # type: ignore[method-assign]
    monkeypatch.setattr("blender_driver.desktop.xtest.fake_input", lambda *args, **kwargs: None)

    with pytest.raises(DesktopInputIntegrityError, match="restore 1 X11 keymap"):
        controller.xtest_action(TypeTextAction(type="type_text", text="中"), frame)


def test_xtest_unicode_fails_without_mutating_a_full_keymap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = FakeXTestConnection()
    connection.mapping = [(index + 1, index + 101) for index in range(5)]
    controller, connection, _window, frame = _xtest_controller(connection)
    monkeypatch.setattr("blender_driver.desktop.xtest.fake_input", lambda *args, **kwargs: None)

    with pytest.raises(ValueError, match="0 temporary keycodes"):
        controller.xtest_action(TypeTextAction(type="type_text", text="中"), frame)

    assert connection.mapping_changes == []


@pytest.mark.asyncio
async def test_xtest_backend_marks_only_potential_scene_mutations() -> None:
    controller = FakeController()
    controller.actions = []
    controller.xtest_action = lambda action, frame, **_kwargs: controller.actions.append(action)  # type: ignore[attr-defined,method-assign]
    bridge = FakeDesktopBridge()
    backend = XTestInputBackend(controller, bridge)  # type: ignore[arg-type]
    frame = controller.frame()

    move = ACTION_BATCH_ADAPTER.validate_python(
        {"actions": [{"type": "move", "x": 1, "y": 2}]}
    ).actions[0]
    await backend.apply(move, frame, request_id="req-move")
    await backend.apply(KeyAction(type="key", key="n"), frame, request_id="req-key")

    assert [action.type for action in controller.actions] == ["move", "key"]
    assert bridge.calls == [("mark_desktop_mutation", {}, "req-key:revision")]


@pytest.mark.asyncio
async def test_xtest_backend_invalidates_revision_before_partial_input_failure() -> None:
    controller = FakeController()
    chronology: list[str] = []

    def fail_input(action, frame, **_kwargs) -> None:
        chronology.append("input")
        raise RuntimeError("partial input failed")

    controller.xtest_action = fail_input  # type: ignore[attr-defined,method-assign]
    bridge = FakeDesktopBridge()

    async def mark(method: str, params=None, *, request_id: str):
        chronology.append(method)
        return {"accepted": True, "scene_revision": 1}

    bridge.command = mark  # type: ignore[method-assign]
    backend = XTestInputBackend(controller, bridge)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="partial input"):
        await backend.apply(
            TypeTextAction(type="type_text", text="abc"),
            controller.frame(),
            request_id="req-partial-input",
        )

    assert chronology == ["mark_desktop_mutation", "input"]
    assert backend.latest_revision_result == {"accepted": True, "scene_revision": 1}


@pytest.mark.asyncio
async def test_xtest_service_splits_long_text_into_bounded_thread_work(
    desktop: tuple[DesktopService, FakeDesktopBridge],
) -> None:
    service, bridge = desktop
    controller = FakeController()
    chunks: list[str] = []
    controller.xtest_action = lambda action, frame, **_kwargs: chunks.append(action.text)  # type: ignore[attr-defined,method-assign]
    service.input_backend = XTestInputBackend(controller, bridge)  # type: ignore[arg-type]
    batch = ACTION_BATCH_ADAPTER.validate_python(
        {"actions": [{"type": "type_text", "text": "xyz"}]}
    )

    await service.action(batch, request_id="req-chunks")

    assert chunks == ["x", "y", "z"]
    assert [call[0] for call in bridge.calls] == ["mark_desktop_mutation"] * 3


@pytest.mark.asyncio
async def test_xtest_partial_text_failure_audits_completed_characters(
    desktop: tuple[DesktopService, FakeDesktopBridge],
) -> None:
    service, bridge = desktop
    controller = FakeController()
    calls = 0
    revisions = 0

    def fail_second_chunk(action, frame, **_kwargs) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("second chunk failed")

    controller.xtest_action = fail_second_chunk  # type: ignore[attr-defined,method-assign]

    async def advance(method: str, params=None, *, request_id: str):
        nonlocal revisions
        bridge.calls.append((method, params or {}, request_id))
        revisions += 1
        return {"accepted": True, "scene_revision": revisions}

    bridge.command = advance  # type: ignore[method-assign]
    service.input_backend = XTestInputBackend(controller, bridge)  # type: ignore[arg-type]
    batch = ACTION_BATCH_ADAPTER.validate_python(
        {"actions": [{"type": "type_text", "text": "xyz"}]}
    )

    with pytest.raises(RuntimeError, match="second chunk"):
        await service.action(batch, request_id="req-partial-chunks")

    record = json.loads(service.workspace.resolve("trace/audit.jsonl").read_text().splitlines()[-1])
    assert record["characters_applied"] == 1
    assert record["scene_revision"] == 2


@pytest.mark.asyncio
async def test_xtest_timeout_waits_for_inflight_chunk_before_returning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class BlockingController(FakeController):
        def __init__(self) -> None:
            self.lock = threading.Lock()
            self.events: list[str] = []

        def xtest_action(self, action, frame, *, cancel_event=None) -> None:
            with self.lock:
                if cancel_event.wait(0.05):
                    self.events.append("input-cancelled")
                    raise XTestActionCancelled("cancelled")
                self.events.append("input-finished")

        def release_xtest_input(self, frame) -> None:
            with self.lock:
                self.events.append("released")

    controller = BlockingController()
    bridge = FakeDesktopBridge()
    workspace = Workspace.create(tmp_path / "timeout-workspace")
    lifecycle = EnvironmentLifecycle("env-timeout-xtest")
    lifecycle.mark_ready()
    service = DesktopService(
        lifecycle=lifecycle,
        workspace=workspace,
        audit=AuditStream(
            workspace.resolve("trace/audit.jsonl"),
            environment_id=lifecycle.environment_id,
        ),
        controller=controller,  # type: ignore[arg-type]
        bridge=bridge,
        input_backend=XTestInputBackend(controller, bridge),  # type: ignore[arg-type]
        termination_requested=asyncio.Event(),
        command_lock=asyncio.Lock(),
    )
    monkeypatch.setattr("blender_driver.desktop.DESKTOP_BATCH_TIMEOUT_SECONDS", 0.01)
    batch = ACTION_BATCH_ADAPTER.validate_python(
        {"actions": [{"type": "type_text", "text": "x" * 64}]}
    )

    with pytest.raises(RuntimeBridgeError, match="exceeded"):
        await service.action(batch, request_id="req-timeout-xtest")

    assert controller.events == ["input-cancelled", "released"]
    time.sleep(0.06)
    assert controller.events == ["input-cancelled", "released"]


@pytest.mark.asyncio
async def test_xtest_noncooperative_timeout_aborts_connection_and_fails_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class NonCooperativeController(FakeController):
        def __init__(self) -> None:
            self.events: list[str] = []
            self.aborted = threading.Event()

        def xtest_action(self, action, frame, *, cancel_event=None) -> None:
            self.events.append("input-started")
            self.aborted.wait(0.2)
            self.events.append("input-stopped")

        def abort_xtest_connection(self) -> None:
            self.events.append("connection-aborted")
            self.aborted.set()

        def release_xtest_input(self, frame) -> None:
            self.events.append("released")
            raise DesktopInputIntegrityError("XTEST connection was aborted")

    controller = NonCooperativeController()
    bridge = FakeDesktopBridge()
    workspace = Workspace.create(tmp_path / "abort-workspace")
    lifecycle = EnvironmentLifecycle("env-abort-xtest")
    lifecycle.mark_ready()
    termination_requested = asyncio.Event()
    service = DesktopService(
        lifecycle=lifecycle,
        workspace=workspace,
        audit=AuditStream(
            workspace.resolve("trace/audit.jsonl"),
            environment_id=lifecycle.environment_id,
        ),
        controller=controller,  # type: ignore[arg-type]
        bridge=bridge,
        input_backend=XTestInputBackend(controller, bridge),  # type: ignore[arg-type]
        termination_requested=termination_requested,
        command_lock=asyncio.Lock(),
    )
    monkeypatch.setattr("blender_driver.desktop.DESKTOP_BATCH_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr("blender_driver.desktop.XTEST_CANCEL_GRACE_SECONDS", 0.01)
    monkeypatch.setattr("blender_driver.desktop.XTEST_ABORT_GRACE_SECONDS", 0.05)
    batch = ACTION_BATCH_ADAPTER.validate_python({"actions": [{"type": "key", "key": "n"}]})

    with pytest.raises(DesktopInputIntegrityError, match="cancellation grace"):
        await service.action(batch, request_id="req-abort-xtest")

    assert controller.events == [
        "input-started",
        "connection-aborted",
        "input-stopped",
        "released",
    ]
    assert lifecycle.state is EnvironmentState.FAILED
    assert termination_requested.is_set()


@pytest.mark.asyncio
async def test_xtest_connection_abort_has_a_bounded_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StuckController(FakeController):
        def xtest_action(self, action, frame, *, cancel_event=None) -> None:
            time.sleep(0.08)

        def abort_xtest_connection(self) -> None:
            time.sleep(0.08)

    controller = StuckController()
    backend = XTestInputBackend(controller, FakeDesktopBridge())  # type: ignore[arg-type]
    monkeypatch.setattr("blender_driver.desktop.XTEST_CANCEL_GRACE_SECONDS", 0.01)
    monkeypatch.setattr("blender_driver.desktop.XTEST_ABORT_GRACE_SECONDS", 0.01)
    task = asyncio.create_task(
        backend.apply(
            KeyAction(type="key", key="n"),
            controller.frame(),
            request_id="req-stuck-abort",
        )
    )
    await asyncio.sleep(0.005)
    task.cancel()

    with pytest.raises(DesktopInputIntegrityError, match="abort did not finish"):
        await task

    await asyncio.sleep(0.1)


def test_aborted_xtest_controller_rejects_future_connections() -> None:
    connection = SimpleNamespace(close=lambda: None)
    controller = X11DesktopController(":91", 123)
    controller._display = connection  # type: ignore[assignment]

    controller.abort_xtest_connection()

    with pytest.raises(DesktopInputIntegrityError, match="connection was aborted"):
        controller._connection()
    with pytest.raises(DesktopInputIntegrityError, match="connection was aborted"):
        controller.release_xtest_input()


def test_x11_focus_raises_and_focuses_managed_window() -> None:
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
    frame = DesktopFrame(window_id=9, width=100, height=80, root_x=0, root_y=0)
    window = SimpleNamespace(
        configure=lambda **kwargs: calls.append(("configure", (), kwargs)),
        set_input_focus=lambda *args: calls.append(("focus", args, {})),
    )
    connection = SimpleNamespace(sync=lambda: calls.append(("sync", (), {})))
    controller = X11DesktopController(":90", 123)
    controller._target = lambda: (connection, window, frame)  # type: ignore[method-assign]

    controller.focus()

    assert [call[0] for call in calls] == ["configure", "focus", "sync"]



class TreeWindow:
    def __init__(
        self,
        window_id: int,
        *,
        pid: int | None = None,
        name: str = "",
        window_class: tuple[str, ...] = (),
        children: list[TreeWindow] | None = None,
        width: int = 100,
        height: int = 80,
        viewable: bool = True,
    ) -> None:
        self.id = window_id
        self.pid = pid
        self.name = name
        self.window_class = window_class
        self.children = children or []
        self.width = width
        self.height = height
        self.viewable = viewable

    def get_full_property(self, _atom: object, _property_type: object):
        return None if self.pid is None else SimpleNamespace(value=[self.pid])

    def get_wm_name(self) -> str:
        return self.name

    def get_wm_class(self) -> tuple[str, ...]:
        return self.window_class

    def query_tree(self):
        return SimpleNamespace(children=self.children)

    def get_attributes(self):
        return SimpleNamespace(map_state=X.IsViewable if self.viewable else X.IsUnmapped)

    def get_geometry(self):
        return SimpleNamespace(width=self.width, height=self.height)


def test_x11_window_search_requires_managed_pid() -> None:
    fallback = TreeWindow(2, name="Blender", width=1000, height=800)
    hidden = TreeWindow(4, pid=123, width=1600, height=900, viewable=False)
    child = TreeWindow(5, pid=123, width=1200, height=900)
    managed = TreeWindow(
        3,
        pid=123,
        window_class=("Blender", "blender"),
        children=[child],
        width=800,
        height=600,
    )
    root = TreeWindow(1, children=[fallback, hidden, managed])
    connection = SimpleNamespace(
        screen=lambda: SimpleNamespace(root=root), intern_atom=lambda name: object()
    )

    assert X11DesktopController(":90", 123)._find_window(connection) is managed
    assert child not in X11DesktopController(":90", 123)._find_windows(connection)

    without_pid = SimpleNamespace(
        screen=lambda: SimpleNamespace(root=TreeWindow(1, children=[fallback])),
        intern_atom=lambda name: object(),
    )
    with pytest.raises(RuntimeError, match="managed Blender PID"):
        X11DesktopController(":90", 999)._find_window(without_pid)


def test_x11_window_search_prefers_focused_managed_modal_over_larger_main_window() -> None:
    main = TreeWindow(2, pid=123, name="Blender", width=1280, height=800)
    modal = TreeWindow(3, pid=123, name="Blender File View", width=1104, height=625)
    root = TreeWindow(1, children=[main, modal])
    connection = SimpleNamespace(
        screen=lambda: SimpleNamespace(root=root),
        intern_atom=lambda name: object(),
        get_input_focus=lambda: SimpleNamespace(focus=modal),
    )

    assert X11DesktopController(":90", 123)._find_window(connection) is modal


def test_x11_window_search_ignores_focused_window_owned_by_another_process() -> None:
    main = TreeWindow(2, pid=123, name="Blender", width=1280, height=800)
    secondary = TreeWindow(3, pid=123, name="Blender Render", width=640, height=480)
    foreign = TreeWindow(4, pid=999, name="Other", width=1920, height=1080)
    root = TreeWindow(1, children=[main, secondary, foreign])
    connection = SimpleNamespace(
        screen=lambda: SimpleNamespace(root=root),
        intern_atom=lambda name: object(),
        get_input_focus=lambda: SimpleNamespace(focus=foreign),
    )

    assert X11DesktopController(":90", 123)._find_window(connection) is main


def test_x11_window_search_fails_without_managed_window() -> None:
    connection = SimpleNamespace(
        screen=lambda: SimpleNamespace(root=TreeWindow(1)), intern_atom=lambda name: object()
    )

    with pytest.raises(RuntimeError, match="No X11 window"):
        X11DesktopController(":90", 123)._find_window(connection)
