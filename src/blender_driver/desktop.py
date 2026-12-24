from __future__ import annotations

import asyncio
import io
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Annotated, Any, Literal, Protocol, Union

from PIL import Image, ImageChops
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator
from Xlib import X, XK, display, error
from Xlib.ext import xtest

from .audit import AuditStream
from .bridge import RuntimeBridgeError, RuntimeUnavailable
from .state import EnvironmentLifecycle, EnvironmentState, InvalidTransition
from .workspace import Workspace

STRICT_MODEL_CONFIG = ConfigDict(extra="forbid", strict=True)
DESKTOP_BATCH_TIMEOUT_SECONDS = 45.0
DESKTOP_CAPABILITIES_SCHEMA = "blender-driver-desktop-capabilities/v1"
DESKTOP_NAMED_KEYS = frozenset(
    {
        "esc",
        "escape",
        "enter",
        "return",
        "tab",
        "backspace",
        "delete",
        "space",
        "left",
        "right",
        "up",
        "down",
        "home",
        "end",
        "pageup",
        "pagedown",
        "shift",
        "ctrl",
        "control",
        "alt",
        "oskey",
    }
)
XTEST_RELEASE_DELAY_MS = 5
XTEST_KEYMAP_SETTLE_SECONDS = 0.1
XTEST_TEXT_CHUNK_SIZE = 1
XTEST_CANCEL_GRACE_SECONDS = 1.0
XTEST_ABORT_GRACE_SECONDS = 0.5
XTEST_PROBE_MIN_CHANGE_RATIO = 0.01
XTEST_PROBE_MAX_RESIDUAL_RATIO = 0.005
X11_WINDOW_NORMALIZE_POLL_SECONDS = 0.1
X11_WINDOW_NORMALIZE_TIMEOUT_SECONDS = 5.0
X11_RENDER_WINDOW_NORMALIZE_TIMEOUT_SECONDS = 30.0
X11_WINDOW_NORMALIZE_MAX_DOMINANT_PIXEL_RATIO = 0.75
X11_WINDOW_NORMALIZE_SAMPLE_MAX_DIMENSION = 256


class StaleDesktopFrame(RuntimeError):
    pass


class DesktopInputIntegrityError(RuntimeError):
    pass


class XTestActionCancelled(RuntimeError):
    pass


class _DesktopFrameError(Exception):
    def __init__(self, error: Exception) -> None:
        super().__init__(str(error))
        self.error = error


class DesktopBridge(Protocol):
    async def command(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        request_id: str,
    ) -> dict[str, Any]: ...


class DesktopInputBackend(Protocol):
    name: str

    async def apply(
        self,
        action: DesktopAction,
        frame: DesktopFrame,
        *,
        request_id: str,
    ) -> dict[str, Any]: ...

    async def release(self, frame: DesktopFrame, *, request_id: str) -> None: ...


class FocusAction(BaseModel):
    model_config = STRICT_MODEL_CONFIG
    type: Literal["focus"]


class MoveAction(BaseModel):
    model_config = STRICT_MODEL_CONFIG
    type: Literal["move"]
    x: int
    y: int


class ClickAction(BaseModel):
    model_config = STRICT_MODEL_CONFIG
    type: Literal["click"]
    x: int
    y: int
    button: Literal["left", "middle", "right"] = "left"
    count: int = Field(default=1, ge=1, le=3)


class ButtonAction(BaseModel):
    model_config = STRICT_MODEL_CONFIG
    type: Literal["button"]
    button: Literal["left", "middle", "right"]
    state: Literal["down", "up"]


class KeyAction(BaseModel):
    model_config = STRICT_MODEL_CONFIG
    type: Literal["key"]
    key: str = Field(min_length=1, max_length=32)
    state: Literal["press", "down", "up"] = "press"

    @field_validator("key")
    @classmethod
    def validate_key(cls, value: str) -> str:
        lowered = value.lower()
        function_key = lowered.startswith("f") and lowered[1:].isdigit()
        if lowered in DESKTOP_NAMED_KEYS or (
            len(value) == 1 and value.isascii() and value.isalnum()
        ):
            return value
        if function_key and 1 <= int(lowered[1:]) <= 24:
            return value
        raise ValueError(f"unsupported desktop key: {value}")


class TypeTextAction(BaseModel):
    model_config = STRICT_MODEL_CONFIG
    type: Literal["type_text"]
    text: str = Field(max_length=4096)
    interval_ms: int = Field(default=0, ge=0, le=1000)


class ScrollAction(BaseModel):
    model_config = STRICT_MODEL_CONFIG
    type: Literal["scroll"]
    dx: int = Field(default=0, ge=-100, le=100)
    dy: int = Field(default=0, ge=-100, le=100)


class WaitAction(BaseModel):
    model_config = STRICT_MODEL_CONFIG
    type: Literal["wait"]
    milliseconds: int = Field(ge=0, le=5000)


DesktopAction = Annotated[
    Union[
        FocusAction,
        MoveAction,
        ClickAction,
        ButtonAction,
        KeyAction,
        TypeTextAction,
        ScrollAction,
        WaitAction,
    ],
    Field(discriminator="type"),
]


class DesktopActionBatch(BaseModel):
    model_config = STRICT_MODEL_CONFIG
    actions: list[DesktopAction] = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def validate_delay_budget(self) -> DesktopActionBatch:
        delay_ms = sum(
            action.milliseconds
            if isinstance(action, WaitAction)
            else action.interval_ms * max(0, len(action.text) - 1)
            if isinstance(action, TypeTextAction)
            else 0
            for action in self.actions
        )
        if delay_ms > 30_000:
            raise ValueError("desktop action batch delay exceeds 30000 milliseconds")
        held_buttons: set[str] = set()
        held_keys: set[str] = set()
        for action in self.actions:
            if isinstance(action, ButtonAction):
                _update_held_input(held_buttons, action.button, action.state, "button")
            elif isinstance(action, KeyAction) and action.state != "press":
                key = "ctrl" if action.key.lower() == "control" else action.key.lower()
                _update_held_input(held_keys, key, action.state, "key")
        if held_buttons or held_keys:
            raise ValueError("desktop down/up actions must be balanced within one batch")
        return self


ACTION_BATCH_ADAPTER = TypeAdapter(DesktopActionBatch)


def desktop_capabilities(input_backend: str) -> dict[str, object]:
    document: dict[str, object] = {
        "schema": DESKTOP_CAPABILITIES_SCHEMA,
        "input_backend": input_backend,
        "endpoints": {
            "describe": {"method": "GET", "path": "/desktop/capabilities"},
            "observe": {"method": "GET", "path": "/desktop/screenshot"},
            "act": {"method": "POST", "path": "/desktop/action"},
        },
        "coordinate_frame": {
            "source": "latest screenshot response",
            "origin": "top-left",
            "scale": 1,
            "x_range": "0 <= x < X-Frame-Width",
            "y_range": "0 <= y < X-Frame-Height",
        },
        "limits": {
            "actions_per_batch": 128,
            "explicit_delay_milliseconds_per_batch": 30_000,
            "execution_timeout_seconds": DESKTOP_BATCH_TIMEOUT_SECONDS,
        },
        "key_vocabulary": {
            "named": sorted(DESKTOP_NAMED_KEYS),
            "single_character": "one ASCII letter or digit",
            "function_keys": "f1 through f24",
            "case_sensitive": False,
        },
        "schema_scope": (
            "action_batch_schema describes JSON structure and field-local bounds; "
            "key_vocabulary, aggregate delay, and balanced input rules are additional "
            "POST validation"
        ),
        "rules": [
            "Take a new screenshot before every coordinate-dependent batch.",
            "Blender routes many shortcuts by the editor or menu under the pointer; move or click into the intended region before sending keys.",
            "In an open Blender menu, letter keys may start inline search; use arrows, ordinary digit keys, and Enter for deterministic menu navigation.",
            "Use type_text for text entry and wait.milliseconds for delays.",
            "Actions execute sequentially in array order.",
            "Include short waits after focus-changing input before dependent input.",
            "Every key or button down must have a matching up in the same batch.",
            "A modal, move, or resize can stale the batch frame; rescreenshot before retrying.",
        ],
        "examples": [
            {
                "purpose": "focus and click a visible point",
                "body": {
                    "actions": [
                        {"type": "focus"},
                        {"type": "move", "x": 400, "y": 250},
                        {"type": "click", "x": 400, "y": 250, "button": "left"},
                    ]
                },
            },
            {
                "purpose": "open rename, enter text, and confirm",
                "body": {
                    "actions": [
                        {"type": "key", "key": "f2"},
                        {"type": "wait", "milliseconds": 250},
                        {"type": "type_text", "text": "ExampleName"},
                        {"type": "key", "key": "enter"},
                    ]
                },
            },
            {
                "purpose": "press a balanced keyboard shortcut",
                "body": {
                    "actions": [
                        {"type": "key", "key": "ctrl", "state": "down"},
                        {"type": "key", "key": "s"},
                        {"type": "key", "key": "ctrl", "state": "up"},
                    ]
                },
            },
            {
                "purpose": "scroll at the last confirmed pointer",
                "body": {"actions": [{"type": "scroll", "dx": 0, "dy": -3}]},
            },
        ],
        "action_batch_schema": ACTION_BATCH_ADAPTER.json_schema(),
    }
    return document


@dataclass(frozen=True)
class DesktopFrame:
    window_id: int
    width: int
    height: int
    root_x: int
    root_y: int
    screen_width: int = 0
    screen_height: int = 0


@dataclass(frozen=True)
class DesktopScreenshot:
    data: bytes
    frame: DesktopFrame
    artifact_path: str


@dataclass(frozen=True)
class _X11WindowCapture:
    data: bytes
    visible_data: bytes
    visible_rect: tuple[int, int, int, int]


class X11DesktopController:
    def __init__(
        self, display_name: str, blender_pid: int, *, normalize_windows: bool = False
    ) -> None:
        self.display_name = display_name
        self.blender_pid = blender_pid
        self.normalize_windows = normalize_windows
        self._lock = threading.RLock()
        self._display: display.Display | None = None
        self._window = None
        self._xtest_keys: set[int] = set()
        self._xtest_buttons: set[int] = set()
        self._xtest_aborted = False

    def screenshot(self) -> tuple[bytes, DesktopFrame]:
        with self._lock:
            connection, window, frame = self._target()
            try:
                capture = self._capture_window(connection, window, frame)
                _validate_screenshot_pixels(capture.visible_data)
            except (RuntimeError, error.XError) as preferred_error:
                uniform = (
                    isinstance(preferred_error, RuntimeError)
                    and str(preferred_error) == "managed Blender window screenshot is fully uniform"
                )
                if not uniform and not isinstance(preferred_error, error.XError):
                    raise
                for candidate in self._find_windows(connection):
                    if int(candidate.id) == frame.window_id:
                        continue
                    try:
                        candidate_frame = self._frame_for_window(connection, candidate)
                        candidate_frame = self._normalize_window(
                            connection, candidate, candidate_frame
                        )
                        candidate_capture = self._capture_window(
                            connection, candidate, candidate_frame
                        )
                        _validate_screenshot_pixels(candidate_capture.visible_data)
                        candidate.configure(stack_mode=X.Above)
                        candidate.set_input_focus(X.RevertToParent, X.CurrentTime)
                        connection.sync()
                    except (RuntimeError, error.XError):
                        continue
                    self._window = candidate
                    return candidate_capture.data, candidate_frame
                raise preferred_error
            return capture.data, frame

    def _capture_window(
        self, connection: display.Display, window: Any, frame: DesktopFrame
    ) -> _X11WindowCapture:
        screen = connection.screen()
        left = max(0, -frame.root_x)
        top = max(0, -frame.root_y)
        right = min(frame.width, int(screen.width_in_pixels) - frame.root_x)
        bottom = min(frame.height, int(screen.height_in_pixels) - frame.root_y)
        visible_width = right - left
        visible_height = bottom - top
        if visible_width <= 0 or visible_height <= 0:
            raise RuntimeError("managed Blender window has no visible pixels")
        raw = window.get_image(
            left,
            top,
            visible_width,
            visible_height,
            X.ZPixmap,
            0xFFFFFFFF,
        )
        if raw is None:
            raise RuntimeError("X11 did not return Blender window pixels")
        pixel_count = visible_width * visible_height
        bytes_per_pixel = len(raw.data) // pixel_count
        if bytes_per_pixel == 4:
            visible = Image.frombytes(
                "RGB", (visible_width, visible_height), raw.data, "raw", "BGRX"
            )
        elif bytes_per_pixel == 3:
            visible = Image.frombytes(
                "RGB", (visible_width, visible_height), raw.data, "raw", "BGR"
            )
        else:
            raise RuntimeError(f"Unsupported X11 pixel size: {bytes_per_pixel}")
        visible_output = io.BytesIO()
        visible.save(visible_output, format="PNG", optimize=False)
        image = Image.new("RGB", (frame.width, frame.height))
        image.paste(visible, (left, top))
        output = io.BytesIO()
        image.save(output, format="PNG", optimize=False)
        connection.sync()
        return _X11WindowCapture(
            data=output.getvalue(),
            visible_data=visible_output.getvalue(),
            visible_rect=(left, top, visible_width, visible_height),
        )

    def frame(self) -> DesktopFrame:
        with self._lock:
            _connection, _window, frame = self._target()
            return frame

    def focus(self) -> None:
        with self._lock:
            connection, window, _frame = self._target()
            window.configure(stack_mode=X.Above)
            window.set_input_focus(X.RevertToParent, X.CurrentTime)
            connection.sync()

    def xtest_action(
        self,
        action: DesktopAction,
        frame: DesktopFrame,
        *,
        cancel_event: threading.Event | None = None,
    ) -> None:
        with self._lock:
            if _is_global_input_release(action):
                connection = self._connection()
                if not connection.has_extension("XTEST"):
                    raise RuntimeError("X11 server does not provide the XTEST extension")
                if isinstance(action, KeyAction):
                    self._xtest_key_action(connection, action)
                else:
                    self._xtest_button_event(connection, _xtest_button(action.button), False)
                connection.sync()
                return
            connection, window, current = self._target()
            self._validate_xtest_target(connection, window, frame, current)
            _check_xtest_cancelled(cancel_event)
            if isinstance(action, FocusAction):
                return
            if isinstance(action, MoveAction):
                self._xtest_move(connection, current, action.x, action.y)
            elif isinstance(action, ClickAction):
                self._xtest_move(connection, current, action.x, action.y)
                button = _xtest_button(action.button)
                for _ in range(action.count):
                    _check_xtest_cancelled(cancel_event)
                    self._xtest_button_event(connection, button, True)
                    self._xtest_button_event(connection, button, False)
            elif isinstance(action, ButtonAction):
                self._xtest_button_event(
                    connection, _xtest_button(action.button), action.state == "down"
                )
            elif isinstance(action, KeyAction):
                self._xtest_key_action(connection, action)
            elif isinstance(action, TypeTextAction):
                self._xtest_type_text(connection, action.text, cancel_event)
            elif isinstance(action, ScrollAction):
                self._xtest_scroll(connection, action.dx, action.dy, cancel_event)
            else:
                raise ValueError(f"unsupported XTEST desktop action: {action.type}")
            connection.sync()

    def release_xtest_input(self, frame: DesktopFrame | None = None) -> None:
        if self._xtest_aborted:
            raise DesktopInputIntegrityError("XTEST connection was aborted")
        with self._lock:
            connection = self._connection()
            failures: list[Exception] = []
            for button in tuple(self._xtest_buttons):
                try:
                    xtest.fake_input(
                        connection,
                        X.ButtonRelease,
                        button,
                        time=XTEST_RELEASE_DELAY_MS,
                    )
                    self._xtest_buttons.discard(button)
                except Exception as error:
                    failures.append(error)
            for keycode in tuple(self._xtest_keys):
                try:
                    xtest.fake_input(
                        connection,
                        X.KeyRelease,
                        keycode,
                        time=XTEST_RELEASE_DELAY_MS,
                    )
                    self._xtest_keys.discard(keycode)
                except Exception as error:
                    failures.append(error)
            try:
                connection.sync()
            except Exception as error:
                failures.append(error)
            if failures:
                raise DesktopInputIntegrityError(
                    f"failed to release {len(failures)} XTEST input event(s)"
                ) from failures[0]

    def dismiss_startup_ui_xtest(self) -> None:
        frame = self.frame()
        self.xtest_action(KeyAction(type="key", key="escape"), frame)

    def verify_interactive_viewport_xtest(self) -> bool:
        frame = self.frame()
        self.xtest_action(MoveAction(type="move", x=frame.width // 2, y=frame.height // 2), frame)
        time.sleep(0.1)
        before, frame = self.screenshot()
        self.xtest_action(KeyAction(type="key", key="n"), frame)
        try:
            time.sleep(0.35)
            after, changed_frame = self.screenshot()
            changed_ratio = _screenshot_pixel_change_ratio(before, after)
            if (
                changed_frame.window_id != frame.window_id
                or changed_ratio < XTEST_PROBE_MIN_CHANGE_RATIO
            ):
                return False
        finally:
            restore_frame = self.frame()
            self.xtest_action(KeyAction(type="key", key="n"), restore_frame)
            time.sleep(0.35)
        restored, restored_frame = self.screenshot()
        residual_ratio = _screenshot_pixel_change_ratio(before, restored)
        return (
            restored_frame.window_id == frame.window_id
            and residual_ratio <= XTEST_PROBE_MAX_RESIDUAL_RATIO
        )

    def abort_xtest_connection(self) -> None:
        self._xtest_aborted = True
        connection = self._display
        if connection is not None:
            connection.close()

    def _validate_xtest_target(
        self,
        connection: display.Display,
        window: Any,
        expected: DesktopFrame,
        current: DesktopFrame,
    ) -> None:
        if not connection.has_extension("XTEST"):
            raise RuntimeError("X11 server does not provide the XTEST extension")
        if not _same_desktop_frame(current, expected):
            raise StaleDesktopFrame(
                "Desktop frame is stale: managed Blender window identity or geometry changed"
            )
        try:
            focused = connection.get_input_focus().focus
            focused_id = int(focused.id)
        except (AttributeError, TypeError, error.XError):
            focused_id = None
        if focused_id != current.window_id:
            window.configure(stack_mode=X.Above)
            window.set_input_focus(X.RevertToParent, X.CurrentTime)
            connection.sync()

    def _xtest_move(self, connection: display.Display, frame: DesktopFrame, x: int, y: int) -> None:
        root_x = frame.root_x + x
        root_y = frame.root_y + y
        if not (0 <= root_x < frame.screen_width and 0 <= root_y < frame.screen_height):
            raise ValueError(f"pointer coordinate ({x}, {y}) maps outside the physical X11 screen")
        xtest.fake_input(
            connection,
            X.MotionNotify,
            x=root_x,
            y=root_y,
            root=connection.screen().root,
        )

    def _xtest_button_event(self, connection: display.Display, button: int, pressed: bool) -> None:
        if pressed:
            if button in self._xtest_buttons:
                raise ValueError(f"XTEST mouse button {button} is already down")
            xtest.fake_input(connection, X.ButtonPress, button)
            self._xtest_buttons.add(button)
            return
        if button not in self._xtest_buttons:
            raise ValueError(f"XTEST mouse button {button} is not down")
        xtest.fake_input(
            connection,
            X.ButtonRelease,
            button,
            time=XTEST_RELEASE_DELAY_MS,
        )
        self._xtest_buttons.discard(button)

    def _xtest_key_action(self, connection: display.Display, action: KeyAction) -> None:
        keysym = _xtest_named_keysym(action.key)
        keycode = int(connection.keysym_to_keycode(keysym))
        if keycode == 0:
            raise ValueError(f"X11 keyboard map has no key for {action.key!r}")
        if action.state == "press":
            self._xtest_key_event(connection, keycode, True)
            self._xtest_key_event(connection, keycode, False)
        else:
            self._xtest_key_event(connection, keycode, action.state == "down")

    def _xtest_key_event(self, connection: display.Display, keycode: int, pressed: bool) -> None:
        if pressed:
            if keycode in self._xtest_keys:
                raise ValueError(f"XTEST keycode {keycode} is already down")
            xtest.fake_input(connection, X.KeyPress, keycode)
            self._xtest_keys.add(keycode)
            return
        if keycode not in self._xtest_keys:
            raise ValueError(f"XTEST keycode {keycode} is not down")
        xtest.fake_input(
            connection,
            X.KeyRelease,
            keycode,
            time=XTEST_RELEASE_DELAY_MS,
        )
        self._xtest_keys.discard(keycode)

    def _xtest_type_text(
        self,
        connection: display.Display,
        text: str,
        cancel_event: threading.Event | None,
    ) -> None:
        info = connection.display.info
        minimum = int(info.min_keycode)
        maximum = int(info.max_keycode)
        mapping = [
            tuple(int(value) for value in row)
            for row in connection.get_keyboard_mapping(minimum, maximum - minimum + 1)
        ]
        missing = list(
            dict.fromkeys(
                character
                for character in text
                if _xtest_character_key_from_mapping(mapping, minimum, character) is None
            )
        )
        for character in missing:
            codepoint = ord(character)
            if codepoint == 0 or 0xD800 <= codepoint <= 0xDFFF:
                raise ValueError(f"U+{codepoint:04X} is not a valid XTEST text keysym")
        available = [
            (minimum + offset, row)
            for offset, row in enumerate(mapping)
            if row and all(value == 0 for value in row)
        ]
        if len(missing) > len(available):
            raise ValueError(
                f"X11 keyboard map has {len(available)} temporary keycodes but "
                f"text requires {len(missing)}"
            )
        temporary_mappings: list[tuple[int, tuple[int, ...]]] = []
        restore_failures: list[Exception] = []
        try:
            for character, (keycode, original) in zip(
                missing, available[: len(missing)], strict=True
            ):
                codepoint = ord(character)
                keysym = codepoint if codepoint <= 0xFF else 0x01000000 | codepoint
                temporary = (keysym, *(0 for _ in range(len(original) - 1)))
                connection.change_keyboard_mapping(keycode, [temporary])
                mapping[keycode - minimum] = temporary
                temporary_mappings.append((keycode, original))
            if temporary_mappings:
                connection.sync()
                _wait_for_xtest(cancel_event, XTEST_KEYMAP_SETTLE_SECONDS)
            for character in text:
                _check_xtest_cancelled(cancel_event)
                mapped = _xtest_character_key_from_mapping(mapping, minimum, character)
                if mapped is None:
                    raise RuntimeError(
                        f"temporary X11 mapping was not created for U+{ord(character):04X}"
                    )
                keycode, shift = mapped
                shift_keycode = 0
                try:
                    if shift:
                        shift_keycode = int(connection.keysym_to_keycode(XK.XK_Shift_L))
                        if shift_keycode == 0:
                            raise ValueError("X11 keyboard map has no left Shift key")
                        self._xtest_key_event(connection, shift_keycode, True)
                    self._xtest_key_event(connection, keycode, True)
                    self._xtest_key_event(connection, keycode, False)
                finally:
                    if shift_keycode in self._xtest_keys:
                        self._xtest_key_event(connection, shift_keycode, False)
            connection.sync()
            if temporary_mappings:
                _wait_for_xtest(cancel_event, XTEST_KEYMAP_SETTLE_SECONDS)
        finally:
            for keycode, original in temporary_mappings:
                try:
                    connection.change_keyboard_mapping(keycode, [original])
                except Exception as error:
                    restore_failures.append(error)
            if temporary_mappings:
                try:
                    connection.sync()
                except Exception as error:
                    restore_failures.append(error)
            if restore_failures:
                raise DesktopInputIntegrityError(
                    f"failed to restore {len(restore_failures)} X11 keymap operation(s)"
                ) from restore_failures[0]

    def _xtest_scroll(
        self,
        connection: display.Display,
        dx: int,
        dy: int,
        cancel_event: threading.Event | None,
    ) -> None:
        for button, count in ((4 if dy > 0 else 5, abs(dy)), (6 if dx < 0 else 7, abs(dx))):
            for _ in range(count):
                _check_xtest_cancelled(cancel_event)
                self._xtest_button_event(connection, button, True)
                self._xtest_button_event(connection, button, False)

    def _target(self):
        connection = self._connection()
        self._window = self._find_window(connection)
        try:
            frame = self._frame_for_window(connection, self._window)
            frame = self._normalize_window(connection, self._window, frame)
        except error.XError:
            self._window = self._find_window(connection)
            frame = self._frame_for_window(connection, self._window)
            frame = self._normalize_window(connection, self._window, frame)
        return connection, self._window, frame

    def _normalize_window(
        self, connection: display.Display, window: Any, frame: DesktopFrame
    ) -> DesktopFrame:
        if not self.normalize_windows:
            return frame
        maximum_x = max(0, frame.screen_width - frame.width)
        maximum_y = max(0, frame.screen_height - frame.height)
        target_x = min(max(0, frame.root_x), maximum_x)
        target_y = min(max(0, frame.root_y), maximum_y)
        if (target_x, target_y) == (frame.root_x, frame.root_y):
            return frame
        window.configure(x=target_x, y=target_y)
        connection.sync()
        normalized = self._frame_for_window(connection, window)
        self._wait_for_normalized_window_redraw(
            connection,
            window,
            normalized_frame=normalized,
        )
        return normalized

    def _wait_for_normalized_window_redraw(
        self,
        connection: display.Display,
        window: Any,
        *,
        normalized_frame: DesktopFrame,
    ) -> None:
        timeout = X11_WINDOW_NORMALIZE_TIMEOUT_SECONDS
        if _x11_window_title(window).startswith("Blender Render"):
            timeout = X11_RENDER_WINDOW_NORMALIZE_TIMEOUT_SECONDS
        deadline = time.monotonic() + timeout
        while True:
            candidate = self._capture_window(connection, window, normalized_frame)
            if (
                _screenshot_dominant_pixel_ratio(candidate.visible_data)
                <= X11_WINDOW_NORMALIZE_MAX_DOMINANT_PIXEL_RATIO
            ):
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("managed Blender window did not redraw after normalization")
            time.sleep(min(X11_WINDOW_NORMALIZE_POLL_SECONDS, remaining))

    def _frame_for_window(self, connection: display.Display, window: Any) -> DesktopFrame:
        geometry = window.get_geometry()
        translated = connection.screen().root.translate_coords(window, 0, 0)
        frame = DesktopFrame(
            window_id=int(window.id),
            width=int(geometry.width),
            height=int(geometry.height),
            root_x=int(translated.x),
            root_y=int(translated.y),
            screen_width=int(connection.screen().width_in_pixels),
            screen_height=int(connection.screen().height_in_pixels),
        )
        if frame.width <= 0 or frame.height <= 0:
            raise RuntimeError("Blender X11 window has invalid geometry")
        return frame

    def _connection(self) -> display.Display:
        if self._xtest_aborted:
            raise DesktopInputIntegrityError("XTEST connection was aborted")
        if self._display is None:
            self._display = display.Display(self.display_name)
        return self._display

    def _find_window(self, connection: display.Display):
        return self._find_windows(connection)[0]

    def _find_windows(self, connection: display.Display) -> list[Any]:
        root = connection.screen().root
        pid_atom = connection.intern_atom("_NET_WM_PID")
        try:
            focused = connection.get_input_focus().focus
            focused_id = int(focused.id)
        except (AttributeError, TypeError, error.XError):
            focused_id = None
        candidates: list[tuple[bool, int, Any]] = []
        for window in root.query_tree().children:
            try:
                property_value = window.get_full_property(pid_atom, X.AnyPropertyType)
                if property_value is not None and self.blender_pid in property_value.value:
                    attributes = window.get_attributes()
                    geometry = window.get_geometry()
                    if attributes.map_state == X.IsViewable:
                        area = int(geometry.width) * int(geometry.height)
                        candidates.append((int(window.id) == focused_id, area, window))
            except error.XError:
                continue
        if candidates:
            return [
                candidate[2]
                for candidate in sorted(
                    candidates,
                    key=lambda candidate: (candidate[0], candidate[1]),
                    reverse=True,
                )
            ]
        raise RuntimeError(f"No X11 window found for managed Blender PID {self.blender_pid}")


class XTestInputBackend:
    name = "x11_xtest"
    always_release_on_failure = True
    text_chunk_size = XTEST_TEXT_CHUNK_SIZE

    def __init__(self, controller: X11DesktopController, bridge: DesktopBridge) -> None:
        self.controller = controller
        self.bridge = bridge
        self.latest_revision_result: dict[str, Any] | None = None

    async def apply(
        self, action: DesktopAction, frame: DesktopFrame, *, request_id: str
    ) -> dict[str, Any]:
        self.latest_revision_result = None
        mutating = isinstance(
            action, ClickAction | ButtonAction | KeyAction | TypeTextAction | ScrollAction
        )
        result: dict[str, Any] = {"accepted": True}
        if mutating:
            result = await self.bridge.command(
                "mark_desktop_mutation", request_id=f"{request_id}:revision"
            )
            self.latest_revision_result = result
        cancel_event = threading.Event()
        task = asyncio.create_task(
            asyncio.to_thread(
                self.controller.xtest_action,
                action,
                frame,
                cancel_event=cancel_event,
            )
        )
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as cancelled:
            cancel_event.set()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=XTEST_CANCEL_GRACE_SECONDS)
            except XTestActionCancelled:
                pass
            except DesktopInputIntegrityError:
                raise
            except TimeoutError as timeout:
                try:
                    await asyncio.wait_for(
                        asyncio.to_thread(self.controller.abort_xtest_connection),
                        timeout=XTEST_ABORT_GRACE_SECONDS,
                    )
                except TimeoutError as abort_timeout:
                    raise DesktopInputIntegrityError(
                        "XTEST connection abort did not finish within its grace period"
                    ) from abort_timeout
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=XTEST_ABORT_GRACE_SECONDS)
                except Exception:
                    pass
                raise DesktopInputIntegrityError(
                    "XTEST action did not stop within the cancellation grace period"
                ) from timeout
            except Exception:
                pass
            raise cancelled
        return result

    async def release(self, frame: DesktopFrame, *, request_id: str) -> None:
        await asyncio.to_thread(self.controller.release_xtest_input, frame)


class DesktopService:
    def __init__(
        self,
        *,
        lifecycle: EnvironmentLifecycle,
        workspace: Workspace,
        audit: AuditStream,
        controller: X11DesktopController,
        bridge: DesktopBridge,
        input_backend: DesktopInputBackend,
        termination_requested: asyncio.Event,
        command_lock: asyncio.Lock,
    ) -> None:
        self.lifecycle = lifecycle
        self.workspace = workspace
        self.audit = audit
        self.controller = controller
        self.bridge = bridge
        self.input_backend = input_backend
        self.termination_requested = termination_requested
        self.command_lock = command_lock

    def capabilities(self) -> dict[str, object]:
        self.lifecycle.require_running(action="describe desktop capabilities")
        return desktop_capabilities(self.input_backend.name)

    async def screenshot(self, *, request_id: str) -> DesktopScreenshot:
        self.lifecycle.require_running(action="capture desktop screenshot")
        event_id = f"evt_{uuid.uuid4().hex}"
        self.audit.write(
            "desktop.screenshot_started",
            operation_id=event_id,
            request_id=request_id,
        )
        try:
            async with self.command_lock:
                self.lifecycle.require_running(action="capture desktop screenshot")
                data, frame = await asyncio.to_thread(self.controller.screenshot)
                await asyncio.to_thread(_validate_screenshot_pixels, data)
                self.lifecycle.require_running(action="capture desktop screenshot")
                path = self.workspace.artifact_path(event_id, ".png")
                path.write_bytes(data)
        except Exception as error:
            self.audit.write(
                "desktop.screenshot_failed",
                operation_id=event_id,
                request_id=request_id,
                error=str(error),
            )
            raise
        relative = str(path.relative_to(self.workspace.root))
        self.audit.write(
            "desktop.screenshot_completed",
            operation_id=event_id,
            request_id=request_id,
            path=relative,
            bytes=len(data),
            width=frame.width,
            height=frame.height,
            window_id=frame.window_id,
        )
        return DesktopScreenshot(data, frame, relative)

    async def action(self, batch: DesktopActionBatch, *, request_id: str) -> dict[str, object]:
        self.lifecycle.require_running(action="apply desktop action")
        event_id = f"evt_{uuid.uuid4().hex}"
        summaries = [_action_summary(action) for action in batch.actions]
        self.audit.write(
            "desktop.action_started",
            operation_id=event_id,
            request_id=request_id,
            actions=summaries,
            input_backend=self.input_backend.name,
        )
        applied_count = 0
        characters_applied = 0
        current_index: int | None = None
        release_on_failure = bool(
            getattr(self.input_backend, "always_release_on_failure", False)
        ) or any(
            isinstance(action, ButtonAction | KeyAction) and action.state == "down"
            for action in batch.actions
        )
        completed = False
        frame: DesktopFrame | None = None
        scene_revision: int | None = None

        def retain_revision(result: object) -> None:
            nonlocal scene_revision
            if not isinstance(result, dict):
                return
            revision = result.get("scene_revision")
            if isinstance(revision, int) and not isinstance(revision, bool):
                scene_revision = (
                    revision if scene_revision is None else max(scene_revision, revision)
                )

        def record_failure(
            error: BaseException, failure_kind: str, *, audit_error: str | None = None
        ) -> None:
            retain_revision(getattr(self.input_backend, "latest_revision_result", None))
            _annotate_action_error(error, applied_count, current_index, characters_applied, frame)
            self.audit.write(
                "desktop.action_failed",
                operation_id=event_id,
                request_id=request_id,
                action_index=current_index,
                applied_count=applied_count,
                characters_applied=characters_applied,
                scene_revision=scene_revision,
                failure_kind=failure_kind,
                error=audit_error if audit_error is not None else str(error),
            )

        try:
            async with asyncio.timeout(DESKTOP_BATCH_TIMEOUT_SECONDS):
                async with self.command_lock:
                    self.lifecycle.require_running(action="apply desktop action")
                    try:
                        frame = await asyncio.to_thread(self.controller.frame)
                    except Exception as error:
                        raise _DesktopFrameError(error) from error
                    try:
                        for index, action in enumerate(batch.actions):
                            current_index = index
                            self.lifecycle.require_running(action="apply desktop action")
                            if isinstance(action, WaitAction):
                                await asyncio.sleep(action.milliseconds / 1000)
                                self.lifecycle.require_running(action="apply desktop action")
                                applied_count += 1
                                continue
                            _validate_coordinates(action, frame)
                            if isinstance(action, FocusAction):
                                await asyncio.to_thread(self.controller.focus)
                            if isinstance(action, TypeTextAction) and action.text:
                                chunk_size = (
                                    1
                                    if action.interval_ms
                                    else int(
                                        getattr(
                                            self.input_backend,
                                            "text_chunk_size",
                                            len(action.text),
                                        )
                                    )
                                )
                                for offset in range(0, len(action.text), chunk_size):
                                    chunk = action.text[offset : offset + chunk_size]
                                    self.lifecycle.require_running(action="apply desktop action")
                                    result = await self.input_backend.apply(
                                        TypeTextAction(type="type_text", text=chunk),
                                        frame,
                                        request_id=f"{request_id}:{index}:{offset}",
                                    )
                                    retain_revision(result)
                                    characters_applied += len(chunk)
                                    if action.interval_ms and offset < len(action.text) - 1:
                                        await asyncio.sleep(action.interval_ms / 1000)
                            else:
                                result = await self.input_backend.apply(
                                    action,
                                    frame,
                                    request_id=f"{request_id}:{index}",
                                )
                                retain_revision(result)
                            applied_count += 1
                        completed = True
                    finally:
                        if release_on_failure and not completed:
                            try:
                                await asyncio.wait_for(
                                    asyncio.shield(
                                        self.input_backend.release(
                                            frame,
                                            request_id=f"{request_id}:release",
                                        )
                                    ),
                                    timeout=2.0,
                                )
                            except Exception as release_error:
                                reason = (
                                    f"Desktop input state could not be restored: {release_error}"
                                )
                                self.lifecycle.fail(reason)
                                self.termination_requested.set()
                                self.audit.write(
                                    "desktop.input_release_failed",
                                    operation_id=event_id,
                                    request_id=request_id,
                                    error=str(release_error),
                                )
                                self.audit.write(
                                    "environment.failed",
                                    operation_id=event_id,
                                    request_id=request_id,
                                    operation="desktop.action",
                                    failure_kind="desktop_input_integrity",
                                    error=reason,
                                )
        except TimeoutError as error:
            reported = RuntimeBridgeError(
                f"Desktop action batch exceeded {DESKTOP_BATCH_TIMEOUT_SECONDS:g} seconds"
            )
            record_failure(
                reported,
                "timeout",
                audit_error=f"desktop batch exceeded {DESKTOP_BATCH_TIMEOUT_SECONDS:g} seconds",
            )
            raise reported from error
        except _DesktopFrameError as frame_error:
            error = frame_error.error
            record_failure(error, "desktop_frame")
            raise error
        except ValueError as error:
            record_failure(error, "validation")
            raise
        except InvalidTransition as error:
            record_failure(error, "service_state")
            raise
        except DesktopInputIntegrityError as error:
            record_failure(error, "desktop_input_integrity")
            reason = f"Desktop input integrity failed: {error}"
            self.lifecycle.fail(reason)
            self.termination_requested.set()
            self.audit.write(
                "environment.failed",
                operation_id=event_id,
                request_id=request_id,
                operation="desktop.action",
                action_index=current_index,
                applied_count=applied_count,
                characters_applied=characters_applied,
                failure_kind="desktop_input_integrity",
                error=reason,
            )
            raise
        except RuntimeUnavailable as error:
            record_failure(error, "runtime")
            if self.lifecycle.state is not EnvironmentState.FAILED:
                self.lifecycle.fail(str(error))
                self.termination_requested.set()
                self.audit.write(
                    "environment.failed",
                    operation_id=event_id,
                    request_id=request_id,
                    operation="desktop.action",
                    action_index=current_index,
                    applied_count=applied_count,
                    characters_applied=characters_applied,
                    failure_kind="runtime",
                    error=str(error),
                )
            raise
        except RuntimeBridgeError as error:
            record_failure(error, "command")
            raise
        except Exception as error:
            record_failure(error, "desktop_controller")
            raise
        self.audit.write(
            "desktop.action_completed",
            operation_id=event_id,
            request_id=request_id,
            action_count=len(batch.actions),
            window_id=frame.window_id,
            input_backend=self.input_backend.name,
            scene_revision=scene_revision,
        )
        return {
            "ok": True,
            "action_count": len(batch.actions),
            "input_backend": self.input_backend.name,
            "scene_revision": scene_revision,
            "coordinate_frame": _coordinate_frame(frame),
        }


def _annotate_action_error(
    error: BaseException,
    applied_count: int,
    action_index: int | None,
    characters_applied: int,
    frame: DesktopFrame | None,
) -> None:
    setattr(
        error,
        "desktop_execution",
        {
            "state": "rejected" if applied_count == 0 and characters_applied == 0 else "partial",
            "applied_count": applied_count,
            "action_index": action_index,
            "characters_applied": characters_applied,
        },
    )
    if frame is not None:
        setattr(error, "desktop_coordinate_frame", _coordinate_frame(frame))


def _coordinate_frame(frame: DesktopFrame) -> dict[str, object]:
    return {
        "kind": "blender_window",
        "origin": "top_left",
        "width": frame.width,
        "height": frame.height,
        "scale": 1,
        "window_id": frame.window_id,
    }


def _validate_coordinates(action: DesktopAction, frame: DesktopFrame) -> None:
    if isinstance(action, MoveAction | ClickAction) and not (
        0 <= action.x < frame.width and 0 <= action.y < frame.height
    ):
        raise ValueError(
            f"pointer coordinate ({action.x}, {action.y}) is outside {frame.width}x{frame.height}"
        )


def _same_desktop_frame(first: DesktopFrame, second: DesktopFrame) -> bool:
    return (
        first.window_id,
        first.width,
        first.height,
        first.root_x,
        first.root_y,
        first.screen_width,
        first.screen_height,
    ) == (
        second.window_id,
        second.width,
        second.height,
        second.root_x,
        second.root_y,
        second.screen_width,
        second.screen_height,
    )


def _xtest_button(button: str) -> int:
    try:
        return {"left": 1, "middle": 2, "right": 3}[button]
    except KeyError as error:
        raise ValueError(f"unknown XTEST mouse button: {button}") from error


def _is_global_input_release(action: DesktopAction) -> bool:
    return (isinstance(action, KeyAction) and action.state == "up") or (
        isinstance(action, ButtonAction) and action.state == "up"
    )


def _check_xtest_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise XTestActionCancelled("XTEST action was cancelled")


def _wait_for_xtest(cancel_event: threading.Event | None, timeout: float) -> None:
    if cancel_event is None:
        time.sleep(timeout)
        return
    if cancel_event.wait(timeout):
        raise XTestActionCancelled("XTEST action was cancelled")


def _xtest_named_keysym(key: str) -> int:
    lowered = key.lower()
    aliases = {
        "esc": XK.XK_Escape,
        "escape": XK.XK_Escape,
        "enter": XK.XK_Return,
        "return": XK.XK_Return,
        "tab": XK.XK_Tab,
        "backspace": XK.XK_BackSpace,
        "delete": XK.XK_Delete,
        "space": XK.XK_space,
        "left": XK.XK_Left,
        "right": XK.XK_Right,
        "up": XK.XK_Up,
        "down": XK.XK_Down,
        "home": XK.XK_Home,
        "end": XK.XK_End,
        "pageup": XK.XK_Page_Up,
        "pagedown": XK.XK_Page_Down,
        "shift": XK.XK_Shift_L,
        "ctrl": XK.XK_Control_L,
        "control": XK.XK_Control_L,
        "alt": XK.XK_Alt_L,
        "oskey": XK.XK_Super_L,
    }
    if lowered in aliases:
        return int(aliases[lowered])
    if lowered.startswith("f") and lowered[1:].isdigit():
        keysym = XK.string_to_keysym(lowered.upper())
        if keysym:
            return int(keysym)
    if len(key) == 1 and key.isascii() and key.isalnum():
        return ord(key.lower())
    raise ValueError(f"unsupported XTEST key: {key}")


def _xtest_character_key(connection: display.Display, character: str) -> tuple[int, bool] | None:
    if len(character) != 1:
        raise ValueError("XTEST text input accepts one character at a time")
    info = connection.display.info
    minimum = int(info.min_keycode)
    maximum = int(info.max_keycode)
    mapping = connection.get_keyboard_mapping(minimum, maximum - minimum + 1)
    return _xtest_character_key_from_mapping(mapping, minimum, character)


def _xtest_character_key_from_mapping(
    mapping: Any, minimum: int, character: str
) -> tuple[int, bool] | None:
    codepoint = ord(character)
    keysym = codepoint if codepoint <= 0xFF else 0x01000000 | codepoint
    for offset, row in enumerate(mapping):
        if row and int(row[0]) == keysym:
            return minimum + offset, False
        if len(row) > 1 and int(row[1]) == keysym:
            return minimum + offset, True
    return None


def _validate_screenshot_pixels(data: bytes) -> None:
    with Image.open(io.BytesIO(data)) as source:
        extrema = source.convert("RGB").getextrema()
    if all(low == high for low, high in extrema):
        raise RuntimeError("managed Blender window screenshot is fully uniform")


def _screenshot_dominant_pixel_ratio(data: bytes) -> float:
    with Image.open(io.BytesIO(data)) as source:
        image = source.convert("RGB")
        image.thumbnail(
            (
                X11_WINDOW_NORMALIZE_SAMPLE_MAX_DIMENSION,
                X11_WINDOW_NORMALIZE_SAMPLE_MAX_DIMENSION,
            ),
            Image.Resampling.NEAREST,
        )
        colors = image.getcolors(image.width * image.height)
    assert colors is not None
    return max(count for count, _color in colors) / (image.width * image.height)


def _x11_window_title(window: Any) -> str:
    try:
        title = window.get_wm_name()
    except (AttributeError, TypeError, error.XError):
        return ""
    if isinstance(title, bytes):
        return title.decode("utf-8", errors="replace")
    return title if isinstance(title, str) else ""


def _screenshot_pixel_change_ratio(first: bytes, second: bytes) -> float:
    with (
        Image.open(io.BytesIO(first)) as first_image,
        Image.open(io.BytesIO(second)) as second_image,
    ):
        first_rgb = first_image.convert("RGB")
        second_rgb = second_image.convert("RGB")
        if first_rgb.size != second_rgb.size:
            return 1.0
        channels = ImageChops.difference(first_rgb, second_rgb).split()
        changed = channels[0].point(lambda value: 255 if value else 0)
        for channel in channels[1:]:
            changed = ImageChops.lighter(changed, channel.point(lambda value: 255 if value else 0))
        return changed.histogram()[255] / (first_rgb.width * first_rgb.height)


def _update_held_input(held: set[str], value: str, state: str, kind: str) -> None:
    if state == "down":
        if value in held:
            raise ValueError(f"desktop {kind} {value} is pressed down more than once")
        held.add(value)
        return
    if value not in held:
        raise ValueError(f"desktop {kind} {value} is released without a matching down")
    held.remove(value)


def _action_summary(action: DesktopAction) -> dict[str, object]:
    data = action.model_dump()
    if isinstance(action, TypeTextAction):
        encoded = action.text.encode("utf-8")
        data["text"] = {
            "characters": len(action.text),
            "bytes": len(encoded),
        }
    return data
