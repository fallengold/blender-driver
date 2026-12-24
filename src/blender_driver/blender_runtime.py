"""Private Blender Runtime Bridge.

This file is launched directly by Blender. Keep imports limited to Blender's
bundled modules and the Python standard library.
"""

from __future__ import annotations

import contextlib
import http.server
import json
import math
import os
import queue
import re
import shutil
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import bpy
import mathutils


HOST = "127.0.0.1"
PORT = int(os.environ["BLENDER_DRIVER_BRIDGE_PORT"])
WORKSPACE = Path(os.environ["BLENDER_DRIVER_WORKSPACE"]).resolve()
CODE_ERROR_RECOVERY = os.environ.get("BLENDER_DRIVER_CODE_ERROR_RECOVERY", "none")
RENDER_POLICY = os.environ.get("BLENDER_DRIVER_RENDER_POLICY", "any")
_checkpoint_dir_value = os.environ.get("BLENDER_DRIVER_CHECKPOINT_DIR")
CHECKPOINT_DIR = Path(_checkpoint_dir_value).resolve() if _checkpoint_dir_value else None
MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_CAPTURE_BYTES = 256 * 1024
MAX_ANIMATION_PIXELS = 8192 * 8192
TRACEBACK_TRUNCATION_MARKER = "\n... [traceback truncated] ...\n"
EXCEPTION_TRUNCATION_MARKER = "... [exception message truncated] ..."
COMMAND_WAIT_SECONDS = float(os.environ.get("BLENDER_DRIVER_COMMAND_WAIT_SECONDS", "895"))
COMMAND_QUEUE: queue.Queue["PendingCommand"] = queue.Queue(maxsize=16)
SAFE_NAMESPACE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
MAX_EXECUTION_NAMESPACES = 4


def workspace_path(path: str | os.PathLike[str]) -> Path:
    """Resolve an operational path inside the fixed Environment Workspace."""
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = WORKSPACE / candidate
    candidate = candidate.resolve()
    if not candidate.is_relative_to(WORKSPACE):
        raise ValueError("path escapes the Blender Driver Workspace")
    return candidate


def _effective_render_resolution(scene: Any) -> tuple[int, int]:
    percentage = int(scene.render.resolution_percentage)
    return (
        max(1, int(scene.render.resolution_x) * percentage // 100),
        max(1, int(scene.render.resolution_y) * percentage // 100),
    )


def _transport_bytes(value: str) -> bytes:
    """Encode text for JSON transport without rejecting lone surrogates."""
    return value.encode("utf-8", errors="backslashreplace")


def _utf8_prefix(value: bytes, max_bytes: int) -> bytes:
    if len(value) <= max_bytes:
        return value
    return value[:max_bytes].decode("utf-8", errors="ignore").encode("utf-8")


def _utf8_suffix(value: bytes, max_bytes: int) -> bytes:
    if max_bytes <= 0:
        return b""
    if len(value) <= max_bytes:
        return value
    return value[-max_bytes:].decode("utf-8", errors="ignore").encode("utf-8")


class CaptureBuffer:
    """Capture a UTF-8 text prefix without allowing unbounded growth."""

    _COUNT_CHARS = 4096

    def __init__(self, max_bytes: int) -> None:
        if max_bytes < 0:
            raise ValueError("max_bytes must be non-negative")
        self.max_bytes = max_bytes
        self.total_bytes = 0
        self.stored_bytes = 0
        self.last_character = ""
        self._value = bytearray()

    @property
    def truncated(self) -> bool:
        return self.total_bytes > self.stored_bytes

    def write(self, value: str) -> int:
        if not isinstance(value, str):
            raise TypeError(f"string argument expected, got {type(value).__name__}")
        if value:
            self.last_character = value[-1]

        retain_prefix = self.stored_bytes == self.total_bytes
        for start in range(0, len(value), self._COUNT_CHARS):
            encoded = _transport_bytes(value[start : start + self._COUNT_CHARS])
            self.total_bytes += len(encoded)
            if not retain_prefix:
                continue

            remaining = self.max_bytes - self.stored_bytes
            if len(encoded) <= remaining:
                self._value.extend(encoded)
                self.stored_bytes += len(encoded)
                continue

            retained = _utf8_prefix(encoded, remaining)
            if retained:
                self._value.extend(retained)
                self.stored_bytes += len(retained)
            retain_prefix = False
        return len(value)

    def getvalue(self) -> str:
        return bytes(self._value).decode("utf-8")

    def close(self) -> None:
        return None

    def flush(self) -> None:
        return None


class HeadTailCaptureBuffer:
    """Bounded UTF-8 capture retaining both ends of a potentially large value."""

    _COUNT_CHARS = 4096

    def __init__(self, max_bytes: int) -> None:
        if max_bytes < 0:
            raise ValueError("max_bytes must be non-negative")
        self.max_bytes = max_bytes
        self.total_bytes = 0
        self._prefix = bytearray()
        self._suffix = bytearray()

    @property
    def truncated(self) -> bool:
        return self.total_bytes > self.max_bytes

    def write(self, value: str) -> int:
        if not isinstance(value, str):
            raise TypeError(f"string argument expected, got {type(value).__name__}")

        for start in range(0, len(value), self._COUNT_CHARS):
            encoded = _transport_bytes(value[start : start + self._COUNT_CHARS])
            self.total_bytes += len(encoded)

            remaining = self.max_bytes - len(self._prefix)
            if remaining > 0:
                self._prefix.extend(_utf8_prefix(encoded, remaining))

            combined_suffix = bytes(self._suffix) + encoded
            self._suffix = bytearray(_utf8_suffix(combined_suffix, self.max_bytes))
        return len(value)

    def render(
        self,
        max_bytes: int | None = None,
        marker: str = TRACEBACK_TRUNCATION_MARKER,
    ) -> str:
        budget = self.max_bytes if max_bytes is None else min(max_bytes, self.max_bytes)
        if budget <= 0:
            return ""
        if self.total_bytes <= budget:
            return _utf8_prefix(bytes(self._prefix), budget).decode("utf-8")

        marker_bytes = _transport_bytes(marker)
        if len(marker_bytes) >= budget:
            return _utf8_prefix(marker_bytes, budget).decode("utf-8")

        content_budget = budget - len(marker_bytes)
        head_budget = content_budget // 2
        tail_budget = content_budget - head_budget
        head = _utf8_prefix(bytes(self._prefix), head_budget)
        tail = _utf8_suffix(bytes(self._suffix), tail_budget)
        return (head + marker_bytes + tail).decode("utf-8")

    def getvalue(self) -> str:
        return self.render()

    def close(self) -> None:
        return None

    def flush(self) -> None:
        return None


def _bounded_exception_summary(error: BaseException, max_bytes: int) -> str:
    summary = HeadTailCaptureBuffer(max_bytes)
    summary.write(type(error).__name__)
    try:
        message = str(error)
    except BaseException as formatting_error:
        message = f"<unprintable: {type(formatting_error).__name__}>"
    if message:
        summary.write(": ")
        summary.write(message)
    summary.write("\n")
    return summary.render(marker=EXCEPTION_TRUNCATION_MARKER)


def _exception_stderr(
    captured: CaptureBuffer,
    exception_traceback: HeadTailCaptureBuffer,
    exception_summary: str,
) -> tuple[str, int, bool]:
    """Fit stderr and a traceback into one cap, prioritizing the traceback."""
    separator = "\n" if captured.total_bytes and captured.last_character != "\n" else ""
    total_bytes = (
        captured.total_bytes + len(_transport_bytes(separator)) + exception_traceback.total_bytes
    )
    if not captured.truncated and not exception_traceback.truncated:
        combined = captured.getvalue() + separator + exception_traceback.getvalue()
        if len(_transport_bytes(combined)) <= MAX_CAPTURE_BYTES:
            return combined, total_bytes, False

    if exception_traceback.truncated:
        summary_bytes = len(_transport_bytes(exception_summary))
        separator_bytes = 1 if exception_summary else 0
        traceback_budget = MAX_CAPTURE_BYTES - summary_bytes - separator_bytes
        traceback_text = exception_traceback.render(traceback_budget)
        return (
            traceback_text + ("\n" if exception_summary else "") + exception_summary,
            total_bytes,
            True,
        )

    traceback_text = exception_traceback.getvalue()
    traceback_bytes = len(_transport_bytes(traceback_text))
    stderr_budget = MAX_CAPTURE_BYTES - traceback_bytes
    if stderr_budget <= 1 or not captured.getvalue():
        return traceback_text, total_bytes, True

    prefix = _transport_bytes(captured.getvalue())[: stderr_budget - 1]
    captured_prefix = prefix.decode("utf-8", errors="ignore")
    if not captured_prefix:
        return traceback_text, total_bytes, True
    return captured_prefix + "\n" + traceback_text, total_bytes, True


@dataclass
class PendingCommand:
    request_id: str
    method: str
    params: dict[str, Any]
    done: threading.Event = field(default_factory=threading.Event)
    result: dict[str, Any] | None = None
    error: str | None = None
    fatal: bool = False
    state: str = "pending"
    lock: threading.Lock = field(default_factory=threading.Lock)

    def start(self) -> bool:
        with self.lock:
            if self.state != "pending":
                return False
            self.state = "running"
            return True

    def cancel(self) -> bool:
        with self.lock:
            if self.state != "pending":
                return False
            self.state = "cancelled"
            self.done.set()
            return True

    def finish(self) -> None:
        with self.lock:
            if self.state == "running":
                self.state = "done"
            self.done.set()


class BlenderDocumentRollbackError(RuntimeError):
    """The pre-execution document could not be restored reliably."""


@dataclass
class ExecutionNamespace:
    namespace_id: str
    values: dict[str, Any]
    revision: int = 0
    generation: int = 0


class BlenderRuntime:
    def __init__(
        self,
        *,
        code_error_recovery: str | None = None,
        checkpoint_dir: Path | None = None,
        render_policy: str | None = None,
    ) -> None:
        self.code_error_recovery = code_error_recovery or CODE_ERROR_RECOVERY
        if self.code_error_recovery not in {"document", "none"}:
            raise ValueError("code_error_recovery must be 'document' or 'none'")
        configured_checkpoint_dir = checkpoint_dir or CHECKPOINT_DIR
        if self.code_error_recovery == "document" and configured_checkpoint_dir is None:
            raise ValueError("document recovery requires a checkpoint directory")
        self.checkpoint_dir = (
            configured_checkpoint_dir.resolve() if configured_checkpoint_dir is not None else None
        )
        self.render_policy = render_policy or RENDER_POLICY
        if self.render_policy not in {"any", "cycles_only"}:
            raise ValueError("render_policy must be 'any' or 'cycles_only'")
        self._active_recovery_checkpoint: Path | None = None
        self.execution_namespaces: dict[str, ExecutionNamespace] = {}
        self.scene_revision = 0
        self.render_observations: dict[str, dict[str, Any]] = {}
        self.animation_render_original_frame: int | None = None
        self.animation_render_last_frame: int | None = None

    @staticmethod
    def _base_execution_namespace(filename: str) -> dict[str, Any]:
        return {
            "__builtins__": __builtins__,
            "__file__": filename,
            "__name__": "__blender_driver_exec__",
            "bpy": bpy,
            "WORKSPACE_ROOT": WORKSPACE,
            "workspace_path": workspace_path,
        }

    def _path_context(self) -> dict[str, Any]:
        current_raw = str(getattr(getattr(bpy, "data", None), "filepath", "") or "")
        current = Path(current_raw).resolve() if current_raw else None
        return {
            "workspace_root": str(WORKSPACE),
            "current_document": str(current) if current is not None else None,
            "document_root": str(current.parent) if current is not None else None,
            "active_file_is_checkpoint": self._active_file_is_checkpoint(),
        }

    @staticmethod
    def _validate_namespace_id(namespace_id: str | None) -> None:
        if namespace_id is not None and (
            not isinstance(namespace_id, str) or not SAFE_NAMESPACE_ID.fullmatch(namespace_id)
        ):
            raise ValueError("namespace_id must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}")

    def _validate_namespace_capacity(self, namespace_id: str | None) -> None:
        if (
            namespace_id is not None
            and namespace_id not in self.execution_namespaces
            and len(self.execution_namespaces) >= MAX_EXECUTION_NAMESPACES
        ):
            raise RuntimeError(
                f"an Environment supports at most {MAX_EXECUTION_NAMESPACES} execution namespaces"
            )

    def _execution_namespace(
        self, namespace_id: str | None, filename: str
    ) -> tuple[dict[str, Any], ExecutionNamespace | None]:
        if namespace_id is None:
            return self._base_execution_namespace(filename), None
        persistent = self.execution_namespaces.get(namespace_id)
        if persistent is None:
            persistent = ExecutionNamespace(
                namespace_id=namespace_id,
                values=self._base_execution_namespace(filename),
            )
            self.execution_namespaces[namespace_id] = persistent
        else:
            persistent.values.update(self._base_execution_namespace(filename))
        return persistent.values, persistent

    def _reset_execution_namespace(self, persistent: ExecutionNamespace, filename: str) -> None:
        persistent.values.clear()
        persistent.values.update(self._base_execution_namespace(filename))
        persistent.revision = 0
        persistent.generation += 1

    def _reset_all_execution_namespaces(self, filename: str) -> int:
        for persistent in self.execution_namespaces.values():
            self._reset_execution_namespace(persistent, filename)
        return len(self.execution_namespaces)

    @staticmethod
    def _capture_handler_state() -> dict[str, list[Any]]:
        handlers_module = getattr(bpy.app, "handlers", None)
        if handlers_module is None:
            return {}
        state: dict[str, list[Any]] = {}
        for name in dir(handlers_module):
            value = getattr(handlers_module, name)
            if isinstance(value, list):
                state[name] = list(value)
        return state

    @staticmethod
    def _replace_handler_state(state: dict[str, list[Any]]) -> None:
        handlers_module = getattr(bpy.app, "handlers", None)
        if handlers_module is None:
            return
        for name, values in state.items():
            current = getattr(handlers_module, name, None)
            if isinstance(current, list):
                current[:] = values

    @contextlib.contextmanager
    def _suspended_handlers(self, restore: dict[str, list[Any]]):
        current = self._capture_handler_state()
        self._replace_handler_state({name: [] for name in current})
        try:
            yield
        finally:
            self._replace_handler_state(restore)

    @staticmethod
    def _discard_checkpoint(path: Path) -> bool:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            return False
        return True

    def _mirror_relative_resource_roots(self) -> bool:
        """Mirror child roots; report parents requiring native checkpoint remapping."""
        assert self.checkpoint_dir is not None
        mappings: dict[str, Path] = {}
        requires_remap = False
        for raw_path in bpy.utils.blend_paths(absolute=False, packed=False, local=True):
            raw = str(raw_path)
            if not raw.startswith("//"):
                continue
            suffix = raw[2:]
            raw_parts = suffix.split("/")
            if raw_parts[-1:] == [""]:
                raw_parts.pop()
            relative = Path(suffix)
            if relative.is_absolute():
                raise RuntimeError(
                    "document recovery cannot mirror a relative Blender path with an "
                    f"absolute-style suffix: {raw!r}"
                )
            parts = relative.parts
            if not parts or any(part in {"", "."} for part in raw_parts):
                raise RuntimeError(
                    "document recovery cannot mirror a relative Blender path "
                    f"containing an empty, current, or parent segment: {raw!r}"
                )
            if ".." in raw_parts:
                source = Path(bpy.path.abspath(raw)).resolve()
                checkpoint_source = (self.checkpoint_dir / suffix).resolve()
                if source != checkpoint_source:
                    # A normal Save As can produce //../texture or installation
                    # library paths. Their original strings cannot be mirrored
                    # without writing outside private storage. Remap only the
                    # checkpoint copy through Blender instead.
                    requires_remap = True
                if source.is_relative_to(self.checkpoint_dir):
                    raise RuntimeError(
                        f"relative Blender path resolves inside checkpoint storage: {raw!r}"
                    )
                continue
            root_name = parts[0]
            if self._active_file_is_checkpoint():
                active_stem = Path(str(bpy.data.filepath)).stem
                if root_name == f"blendcache_{active_stem}":
                    continue
            if root_name in {
                "execute-0.blend",
                "execute-1.blend",
                "blendcache_execute-0",
                "blendcache_execute-1",
            }:
                raise RuntimeError(
                    f"relative Blender path conflicts with checkpoint storage: {raw!r}"
                )
            source_root = Path(bpy.path.abspath(raw))
            for _part in parts[1:]:
                source_root = source_root.parent
            source_root = source_root.resolve()
            if source_root.is_relative_to(self.checkpoint_dir):
                raise RuntimeError(
                    f"relative Blender path resolves inside checkpoint storage: {raw!r}"
                )
            existing = mappings.setdefault(root_name, source_root)
            if existing != source_root:
                raise RuntimeError(
                    "relative Blender paths resolve one checkpoint root to multiple "
                    f"locations: {root_name!r}"
                )

        pending: list[tuple[Path, Path, str | None]] = []
        for root_name, source_root in mappings.items():
            mirror = self.checkpoint_dir / root_name
            if mirror.is_symlink():
                if mirror.resolve() != source_root:
                    if self._active_file_is_checkpoint():
                        raise RuntimeError(
                            "relative Blender path conflicts with an active checkpoint "
                            f"mirror: {root_name!r}"
                        )
                    pending.append((mirror, source_root, os.readlink(mirror)))
                continue
            if mirror.exists():
                raise RuntimeError(
                    f"relative Blender path conflicts with checkpoint storage: {root_name!r}"
                )
            pending.append((mirror, source_root, None))

        attempted: list[tuple[Path, str | None]] = []
        try:
            for mirror, source_root, previous_target in pending:
                attempted.append((mirror, previous_target))
                mirror.unlink(missing_ok=True)
                mirror.symlink_to(source_root, target_is_directory=source_root.is_dir())
        except BaseException:
            for mirror, previous_target in reversed(attempted):
                mirror.unlink(missing_ok=True)
                if previous_target is not None:
                    mirror.symlink_to(previous_target)
            raise
        return requires_remap

    def _save_document_checkpoint(
        self, handler_state: dict[str, list[Any]]
    ) -> tuple[Path, int, float]:
        assert self.checkpoint_dir is not None
        if not self.checkpoint_dir.is_dir():
            raise RuntimeError(f"checkpoint directory is unavailable: {self.checkpoint_dir}")
        requires_remap = self._mirror_relative_resource_roots()

        first = self.checkpoint_dir / "execute-0.blend"
        second = self.checkpoint_dir / "execute-1.blend"
        target = second if self._active_recovery_checkpoint == first else first
        self._mirror_implicit_blend_cache(target)
        target.unlink(missing_ok=True)
        started = time.perf_counter()
        try:
            with self._suspended_handlers(handler_state):
                outcome = bpy.ops.wm.save_as_mainfile(
                    filepath=str(target),
                    check_existing=False,
                    compress=False,
                    relative_remap=requires_remap,
                    copy=True,
                    show_save_modified_images_dialog=False,
                )
            if "FINISHED" not in outcome:
                raise RuntimeError(f"Blender refused the document checkpoint: {outcome}")
            checkpoint_bytes = target.stat().st_size
            with target.open("rb") as stream:
                signature = stream.read(7)
            if signature != b"BLENDER":
                raise RuntimeError("Blender produced an invalid document checkpoint")
            target.chmod(0o600)
        except BaseException:
            self._discard_checkpoint(target)
            raise
        save_ms = (time.perf_counter() - started) * 1000.0
        return target, checkpoint_bytes, save_ms

    def _mirror_implicit_blend_cache(self, checkpoint: Path) -> None:
        """Preserve filename-scoped Point Cache lookup after opening a checkpoint."""
        assert self.checkpoint_dir is not None
        mirror = self.checkpoint_dir / f"blendcache_{checkpoint.stem}"
        current_raw = str(getattr(getattr(bpy, "data", None), "filepath", ""))
        if not current_raw:
            if mirror.is_symlink():
                mirror.unlink()
            return
        current = Path(current_raw).resolve()
        source = current.parent / f"blendcache_{current.stem}"
        if source.is_symlink():
            source = source.resolve()
        elif not source.is_dir():
            if mirror.is_symlink():
                mirror.unlink()
            return
        if not source.is_dir():
            if mirror.is_symlink():
                mirror.unlink()
            return
        private_cache_names = {"blendcache_execute-0", "blendcache_execute-1"}
        if source.is_relative_to(self.checkpoint_dir) and not (
            source.parent == self.checkpoint_dir and source.name in private_cache_names
        ):
            raise RuntimeError("implicit Blender cache resolves inside checkpoint storage")

        if mirror.is_symlink():
            if mirror.resolve() == source:
                return
            active_cache = current.parent / f"blendcache_{current.stem}"
            if self._active_file_is_checkpoint() and mirror == active_cache:
                raise RuntimeError("active checkpoint has a conflicting implicit cache mirror")
            previous_target = os.readlink(mirror)
            mirror.unlink()
            try:
                mirror.symlink_to(source, target_is_directory=True)
            except BaseException:
                mirror.symlink_to(previous_target)
                raise
            return
        elif mirror.is_dir():
            if mirror.resolve() == source:
                return
            active_cache = current.parent / f"blendcache_{current.stem}"
            if self._active_file_is_checkpoint() and mirror == active_cache:
                raise RuntimeError("active checkpoint has a conflicting implicit cache directory")
            if mirror.parent != self.checkpoint_dir or mirror.name not in private_cache_names:
                raise RuntimeError("implicit Blender cache conflicts with checkpoint storage")

            stale = self.checkpoint_dir / f".{mirror.name}-{uuid.uuid4().hex}.stale"
            mirror.rename(stale)
            try:
                mirror.symlink_to(source, target_is_directory=True)
                shutil.rmtree(stale)
            except BaseException:
                if mirror.is_symlink():
                    mirror.unlink()
                if stale.exists():
                    stale.rename(mirror)
                raise
            return
        elif mirror.exists():
            raise RuntimeError("implicit Blender cache conflicts with checkpoint storage")
        mirror.symlink_to(source, target_is_directory=True)

    def _detach_checkpoint_resource_paths(self) -> None:
        """Keep restored local resources independent of private checkpoint mirrors."""
        assert self.checkpoint_dir is not None

        def restore_path(owner: Any, raw: str, metadata: Any) -> str | None:
            # Native traversal handles nested paths and external fonts without
            # assigning read-only RNA filepath properties. Linked data keeps its
            # library-relative base rather than adopting the checkpoint base.
            if owner.library is not None or metadata.is_readonly or not raw.startswith("//"):
                return None
            resolved = Path(bpy.path.abspath(raw)).resolve()
            if resolved.is_relative_to(self.checkpoint_dir):
                return None
            return str(resolved) + (os.sep if raw.endswith(("/", "\\")) else "")

        bpy.data.file_path_foreach(restore_path)

    def _restore_document_checkpoint(
        self, checkpoint: Path, handler_state: dict[str, list[Any]]
    ) -> tuple[float, bool]:
        previous = self._active_recovery_checkpoint
        started = time.perf_counter()
        try:
            with self._suspended_handlers(handler_state):
                outcome = bpy.ops.wm.open_mainfile(
                    filepath=str(checkpoint),
                    load_ui=True,
                    use_scripts=False,
                    display_file_selector=False,
                )
            if "FINISHED" not in outcome:
                raise RuntimeError(f"Blender refused the document rollback: {outcome}")
            # A checkpoint is private recovery storage, not a document dependency.
            # Detach its mirrors before callers save; submission code must not
            # rewrite every data-block filepath or repack resources to undo rollback.
            self._detach_checkpoint_resource_paths()
        except BaseException as error:
            raise BlenderDocumentRollbackError(
                f"failed to restore Blender document checkpoint {checkpoint}: {error}"
            ) from error

        self._active_recovery_checkpoint = checkpoint
        cleanup_pending = bool(
            previous is not None
            and previous != checkpoint
            and not self._discard_checkpoint(previous)
        )
        self.render_observations.clear()
        return (time.perf_counter() - started) * 1000.0, cleanup_pending

    def _release_inactive_recovery_checkpoint(self) -> bool:
        checkpoint = self._active_recovery_checkpoint
        if checkpoint is None:
            return False
        if self._active_file_is_checkpoint():
            return False
        if not self._discard_checkpoint(checkpoint):
            return True
        self._active_recovery_checkpoint = None
        return False

    def _active_file_is_checkpoint(self) -> bool:
        checkpoint = self._active_recovery_checkpoint
        current_filepath = str(getattr(getattr(bpy, "data", None), "filepath", ""))
        return bool(
            checkpoint is not None
            and current_filepath
            and Path(current_filepath).resolve() == checkpoint
        )

    def dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        handlers = {
            "execute_code": self.execute_code,
            "get_revision": self.get_revision,
            "get_scene_info": self.get_scene_info,
            "render": self.render,
            "begin_animation_render": self.begin_animation_render,
            "render_animation_frame": self.render_animation_frame,
            "end_animation_render": self.end_animation_render,
            "probe": self.probe,
            "mark_desktop_mutation": self.mark_desktop_mutation,
        }
        handler = handlers.get(method)
        if handler is None:
            raise ValueError(f"Unknown Runtime Bridge method: {method}")
        return handler(**params)

    def execute_code(
        self,
        code: str,
        filename: str = "<blender-driver>",
        mutates_scene: bool = True,
        namespace_id: str | None = None,
        restore_after_execution: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(code, str):
            raise TypeError("code must be a string")
        self._validate_namespace_id(namespace_id)
        if restore_after_execution and self.code_error_recovery != "document":
            raise RuntimeError("restore_after_execution requires document recovery")
        if restore_after_execution and namespace_id is not None:
            raise ValueError("restore_after_execution does not support namespace_id")
        persistent = (
            self.execution_namespaces.get(namespace_id) if namespace_id is not None else None
        )
        namespace = (
            persistent.values
            if persistent is not None
            else self._base_execution_namespace(filename)
        )
        stdout = CaptureBuffer(MAX_CAPTURE_BYTES)
        stderr = CaptureBuffer(MAX_CAPTURE_BYTES)
        executed = False
        exception_type = None
        stderr_value = ""
        stderr_bytes = 0
        stderr_truncated = False
        checkpoint: Path | None = None
        checkpoint_bytes = 0
        save_ms: float | None = None
        restore_ms: float | None = None
        cleanup_pending = False
        scene_effect = "none"
        namespace_effect = "fresh" if persistent is None else "unchanged"
        namespaces_reset = 0
        handler_state: dict[str, list[Any]] = {}

        def record_exception(error: BaseException) -> None:
            nonlocal exception_type, stderr_value, stderr_bytes, stderr_truncated
            exception_type = type(error).__name__
            exception_traceback = HeadTailCaptureBuffer(MAX_CAPTURE_BYTES)
            traceback.print_exception(
                type(error), error, error.__traceback__, file=exception_traceback
            )
            summary_budget = min(MAX_CAPTURE_BYTES // 4, 64 * 1024)
            exception_summary = _bounded_exception_summary(error, summary_budget)
            stderr_value, stderr_bytes, stderr_truncated = _exception_stderr(
                stderr, exception_traceback, exception_summary
            )

        try:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                compiled = compile(code, filename, "exec")
        except BaseException as error:
            record_exception(error)
        else:
            self._validate_namespace_capacity(namespace_id)
            if (
                mutates_scene or restore_after_execution
            ) and self.code_error_recovery == "document":
                handler_state = self._capture_handler_state()
                checkpoint, checkpoint_bytes, save_ms = self._save_document_checkpoint(
                    handler_state
                )
            namespace, persistent = self._execution_namespace(namespace_id, filename)
            try:
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    exec(compiled, namespace, namespace)
                    if checkpoint is not None:
                        self._mirror_relative_resource_roots()
                executed = True
            except BaseException as error:
                record_exception(error)
                if checkpoint is not None:
                    restore_ms, cleanup_pending = self._restore_document_checkpoint(
                        checkpoint, handler_state
                    )
                    namespaces_reset = self._reset_all_execution_namespaces(filename)
                    scene_effect = "rolled_back"
                else:
                    self.scene_revision += 1
                    scene_effect = "partial_possible"
                if persistent is not None:
                    if checkpoint is None:
                        self._reset_execution_namespace(persistent, filename)
                        namespaces_reset = 1
                    namespace_effect = "reset"
            else:
                if restore_after_execution:
                    assert checkpoint is not None
                    restore_ms, cleanup_pending = self._restore_document_checkpoint(
                        checkpoint, handler_state
                    )
                    namespaces_reset = self._reset_all_execution_namespaces(filename)
                    scene_effect = "restored"
                else:
                    if mutates_scene:
                        self.scene_revision += 1
                        scene_effect = "committed"
                    if persistent is not None:
                        persistent.revision += 1
                        namespace_effect = "committed"
                    if checkpoint is not None:
                        cleanup_pending = not self._discard_checkpoint(checkpoint)
                    cleanup_pending = (
                        self._release_inactive_recovery_checkpoint() or cleanup_pending
                    )
        if executed:
            stderr_value = stderr.getvalue()
            stderr_bytes = stderr.total_bytes
            stderr_truncated = stderr.truncated
        result = {
            "executed": executed,
            "stdout": stdout.getvalue(),
            "stderr": stderr_value,
            "stdout_bytes": stdout.total_bytes,
            "stderr_bytes": stderr_bytes,
            "stdout_truncated": stdout.truncated,
            "stderr_truncated": stderr_truncated,
            "exception_type": exception_type,
            "scene_revision": self.scene_revision,
            "scene_effect": scene_effect,
            "paths": self._path_context(),
            "recovery": {
                "policy": self.code_error_recovery,
                "checkpoint_bytes": checkpoint_bytes,
                "save_ms": save_ms,
                "restore_ms": restore_ms,
                "cleanup_pending": cleanup_pending,
                "active_file_is_checkpoint": self._active_file_is_checkpoint(),
            },
        }
        if persistent is not None:
            result["namespace"] = {
                "id": persistent.namespace_id,
                "revision": persistent.revision,
                "generation": persistent.generation,
                "effect": namespace_effect,
            }
        if namespaces_reset:
            result["recovery"]["namespaces_reset"] = namespaces_reset
        return result

    def get_revision(self) -> dict[str, Any]:
        return {"scene_revision": self.scene_revision}

    def mark_desktop_mutation(self) -> dict[str, Any]:
        self.scene_revision += 1
        return {"accepted": True, "scene_revision": self.scene_revision}

    def get_scene_info(self) -> dict[str, Any]:
        scene = bpy.context.scene
        objects = []
        type_counts: dict[str, int] = {}
        for obj in scene.objects:
            type_counts[obj.type] = type_counts.get(obj.type, 0) + 1
            item: dict[str, Any] = {
                "name": obj.name,
                "type": obj.type,
                "location": _vector(obj.location),
                "rotation_euler": _vector(obj.rotation_euler),
                "scale": _vector(obj.scale),
                "dimensions": _vector(obj.dimensions),
                "visible": bool(obj.visible_get()),
                "materials": [
                    slot.material.name for slot in obj.material_slots if slot.material is not None
                ],
            }
            if obj.type == "MESH" and obj.data is not None:
                item["mesh"] = {
                    "vertices": len(obj.data.vertices),
                    "edges": len(obj.data.edges),
                    "polygons": len(obj.data.polygons),
                }
                item["world_bounds"] = _world_bounds(obj)
            elif obj.type == "CAMERA" and obj.data is not None:
                item["camera"] = {
                    "type": obj.data.type,
                    "lens": float(obj.data.lens),
                    "clip_start": float(obj.data.clip_start),
                    "clip_end": float(obj.data.clip_end),
                }
            objects.append(item)

        return {
            "scene_revision": self.scene_revision,
            "paths": self._path_context(),
            "scene": scene.name,
            "active_camera": scene.camera.name if scene.camera else None,
            "object_count": len(objects),
            "object_type_counts": type_counts,
            "objects": objects,
            "materials": sorted(material.name for material in bpy.data.materials),
            "collections": sorted(collection.name for collection in bpy.data.collections),
            "render": {
                "engine": scene.render.engine,
                "resolution": [
                    int(scene.render.resolution_x),
                    int(scene.render.resolution_y),
                    int(scene.render.resolution_percentage),
                ],
                "frame": int(scene.frame_current),
            },
        }

    def render(
        self,
        camera_id: str,
        mode: str = "engine",
        destroy_after_preview: bool = False,
        filepath: str | None = None,
        format: str = "png",
        retain_observation: bool = True,
    ) -> dict[str, Any]:
        if mode not in {"engine", "viewport"}:
            raise ValueError("mode must be 'engine' or 'viewport'")
        path = _artifact_path(filepath)
        camera = bpy.data.objects.get(camera_id)
        if camera is None or camera.type != "CAMERA":
            raise ValueError(f"Camera object not found: {camera_id}")
        if retain_observation and camera.data.type not in {"PERSP", "ORTHO"}:
            raise ValueError("render supports probeable PERSP and ORTHO cameras only")

        scene = bpy.context.scene
        render_policy = self._validate_render_policy(mode, scene)
        if retain_observation and getattr(scene.render, "use_border", False):
            raise ValueError(
                "render does not support border rendering because probe mapping would be ambiguous"
            )
        source_frame = int(scene.frame_current)
        source_fps = float(scene.render.fps) / float(scene.render.fps_base)
        if retain_observation:
            camera_metadata, camera_snapshot = self._camera_observation(camera, scene)
        else:
            camera_metadata = {"camera_type": camera.data.type}
            camera_snapshot = None
        old_camera = scene.camera
        old_filepath = scene.render.filepath
        old_format = scene.render.image_settings.file_format
        if format == "jpeg":
            old_color_mode = scene.render.image_settings.color_mode
            old_quality = scene.render.image_settings.quality
        try:
            scene.camera = camera
            scene.render.filepath = str(path)
            scene.render.image_settings.file_format = format.upper()
            if format == "jpeg":
                # JPEG has no alpha channel; ordinary previews use RGB at fixed quality.
                scene.render.image_settings.color_mode = "RGB"
                scene.render.image_settings.quality = 92
            if mode == "engine":
                bpy.ops.render.render(write_still=True)
            else:
                bpy.ops.render.opengl(write_still=True, view_context=False)
        finally:
            scene.camera = old_camera
            scene.render.filepath = old_filepath
            scene.render.image_settings.file_format = old_format
            if format == "jpeg":
                scene.render.image_settings.color_mode = old_color_mode
                scene.render.image_settings.quality = old_quality

        if not path.is_file():
            raise RuntimeError("Blender did not create the render file")
        width, height = _image_size(path)
        destroyed = False
        if destroy_after_preview:
            camera_data = camera.data
            bpy.data.objects.remove(camera, do_unlink=True)
            if camera_data.users == 0:
                bpy.data.cameras.remove(camera_data)
            self.scene_revision += 1
            destroyed = True

        result = {
            "success": True,
            "format": format,
            "scene_revision": self.scene_revision,
            "mode": mode,
            "frame": source_frame,
            "fps": source_fps,
            "resolution": [width, height],
            "camera_id": camera_id,
            "render_policy": render_policy,
            "camera_type": camera_metadata["camera_type"],
            "camera_destroyed": destroyed,
        }
        if retain_observation:
            render_id = f"render_{uuid.uuid4().hex}"
            observation = {
                "render_id": render_id,
                "scene_revision": self.scene_revision,
                "mode": mode,
                "frame": source_frame,
                "fps": source_fps,
                "width": width,
                "height": height,
                "camera": camera_metadata,
                "_camera": camera_snapshot,
            }
            self.render_observations[render_id] = observation
            while len(self.render_observations) > 64:
                del self.render_observations[next(iter(self.render_observations))]
            result["render_id"] = render_id
        return result

    def _validate_render_policy(self, mode: str, scene: Any) -> dict[str, Any]:
        if self.render_policy == "any":
            return {"policy": "any"}
        if mode != "engine":
            raise ValueError("cycles_only policy rejects viewport rendering")
        if scene.render.engine != "CYCLES":
            raise ValueError("cycles_only policy requires scene render engine CYCLES")
        return {
            "policy": self.render_policy,
            "engine": scene.render.engine,
        }

    def render_animation_frame(
        self,
        camera_id: str,
        frame: int,
        mode: str = "engine",
        filepath: str | None = None,
        format: str = "png",
        max_pixels: int = MAX_ANIMATION_PIXELS,
    ) -> dict[str, Any]:
        if isinstance(frame, bool) or not isinstance(frame, int):
            raise TypeError("frame must be an integer")
        if self.animation_render_original_frame is None:
            raise RuntimeError("animation render sequence has not begun")
        if isinstance(max_pixels, bool) or not isinstance(max_pixels, int) or max_pixels <= 0:
            raise ValueError("max_pixels must be a positive integer")
        if (
            self.animation_render_last_frame is not None
            and frame <= self.animation_render_last_frame
        ):
            raise ValueError("animation render frames must increase monotonically")
        scene = bpy.context.scene
        scene.frame_set(frame)
        width, height = _effective_render_resolution(scene)
        pixel_limit = min(max_pixels, MAX_ANIMATION_PIXELS)
        if width * height > pixel_limit:
            raise ValueError(
                f"animation resolution {width}x{height} exceeds the {pixel_limit} pixel limit"
            )
        result = self.render(
            camera_id,
            mode=mode,
            destroy_after_preview=False,
            filepath=filepath,
            format=format,
            retain_observation=False,
        )
        self.animation_render_last_frame = frame
        return result

    def begin_animation_render(self) -> dict[str, Any]:
        if self.animation_render_original_frame is not None:
            raise RuntimeError("animation render sequence is already active")
        scene = bpy.context.scene
        width, height = _effective_render_resolution(scene)
        self.animation_render_original_frame = int(scene.frame_current)
        self.animation_render_last_frame = None
        return {
            "scene_revision": self.scene_revision,
            "original_frame": self.animation_render_original_frame,
            "fps": float(scene.render.fps) / float(scene.render.fps_base),
            "resolution": [width, height],
        }

    def end_animation_render(self) -> dict[str, Any]:
        original_frame = self.animation_render_original_frame
        if original_frame is None:
            return {"restored": False, "scene_revision": self.scene_revision}
        bpy.context.scene.frame_set(original_frame)
        self.animation_render_original_frame = None
        self.animation_render_last_frame = None
        return {
            "restored": True,
            "frame": original_frame,
            "scene_revision": self.scene_revision,
        }

    def probe(self, render_id: str, x: float, y: float) -> dict[str, Any]:
        if (
            not math.isfinite(x)
            or not math.isfinite(y)
            or not 0.0 <= x <= 1.0
            or not 0.0 <= y <= 1.0
        ):
            raise ValueError("x and y must be normalized coordinates in [0, 1]")
        observation = self.render_observations.get(render_id)
        if observation is None:
            raise ValueError(f"Unknown or expired render_id: {render_id}")

        width = observation["width"]
        height = observation["height"]
        pixel_x = min(width - 1, max(0, int(x * width)))
        pixel_y = min(height - 1, max(0, int(y * height)))
        common = {
            "render_id": render_id,
            "scene_revision": observation["scene_revision"],
            "source_resolution": [width, height],
            "normalized_coordinates": [x, y],
            "source_pixel": [pixel_x, pixel_y],
            "coordinate_origin": "top_left",
            "source_frame": observation.get("frame"),
            "source_fps": observation.get("fps"),
        }
        if observation["scene_revision"] != self.scene_revision:
            return {
                **common,
                "stale": True,
                "hit": False,
                "error": "Scene changed after render; render again before probing",
            }
        source_frame = observation.get("frame")
        if source_frame is not None and int(bpy.context.scene.frame_current) != source_frame:
            return {
                **common,
                "stale": True,
                "hit": False,
                "error": "Scene frame changed after render; render again before probing",
            }

        camera = observation["camera"]
        if camera["camera_type"] not in {"PERSP", "ORTHO"}:
            raise ValueError("probe supports PERSP and ORTHO cameras")
        matrix = observation["_camera"]["matrix_world"]
        corners = _frame_corners(observation["_camera"]["frame_local"])
        top = corners["top_left"].lerp(corners["top_right"], x)
        bottom = corners["bottom_left"].lerp(corners["bottom_right"], x)
        frame_point = top.lerp(bottom, y)
        if camera["camera_type"] == "PERSP":
            direction = (matrix.to_3x3() @ frame_point).normalized()
            origin = matrix.translation + direction * camera["clip_start"]
        else:
            direction = (matrix.to_3x3() @ mathutils.Vector((0.0, 0.0, -1.0))).normalized()
            origin = (
                matrix @ mathutils.Vector((frame_point.x, frame_point.y, 0.0))
                + direction * camera["clip_start"]
            )

        depsgraph = bpy.context.evaluated_depsgraph_get()
        hit, location, normal, face_index, obj, _matrix = bpy.context.scene.ray_cast(
            depsgraph,
            origin,
            direction,
            distance=camera["clip_end"] - camera["clip_start"],
        )
        result: dict[str, Any] = {
            **common,
            "stale": False,
            "hit": bool(hit),
            "ray": {"origin": _vector(origin), "direction": _vector(direction)},
        }
        if hit:
            material_index = None
            if obj.type == "MESH" and 0 <= face_index < len(obj.data.polygons):
                material_index = int(obj.data.polygons[face_index].material_index)
            result.update(
                {
                    "object": {"name": obj.name, "type": obj.type},
                    "geometry": {
                        "world_position": _vector(location),
                        "world_normal": _vector(normal),
                        "distance": float((location - origin).length),
                        "face_index": int(face_index),
                        "material_index": material_index,
                    },
                }
            )
        return result

    @staticmethod
    def _camera_observation(
        camera: bpy.types.Object, scene: bpy.types.Scene
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        return (
            {
                "camera_id": camera.name,
                "camera_type": camera.data.type,
                "clip_start": float(camera.data.clip_start),
                "clip_end": float(camera.data.clip_end),
            },
            {
                "matrix_world": camera.matrix_world.copy(),
                "frame_local": [corner.copy() for corner in camera.data.view_frame(scene=scene)],
            },
        )


RUNTIME = BlenderRuntime()


class RuntimeRequestHandler(http.server.BaseHTTPRequestHandler):
    server_version = "BlenderDriverBridge/1"

    def do_GET(self) -> None:
        if self.path != "/health":
            self._json(404, {"error": "not found"})
            return
        self._json(
            200,
            {
                "status": "ok",
                "blender_version": bpy.app.version_string,
                "scene_revision": RUNTIME.scene_revision,
                "queue_depth": COMMAND_QUEUE.qsize(),
            },
        )

    def do_POST(self) -> None:
        if self.path != "/command":
            self._json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._json(400, {"ok": False, "error": "invalid Content-Length"})
            return
        if length <= 0 or length > MAX_BODY_BYTES:
            self._json(413, {"ok": False, "error": "request body size is invalid"})
            return
        try:
            payload = json.loads(self.rfile.read(length))
            request_id = str(payload["id"])
            method = str(payload["method"])
            params = payload.get("params", {})
            if not isinstance(params, dict):
                raise TypeError("params must be an object")
        except (json.JSONDecodeError, KeyError, TypeError, UnicodeDecodeError) as error:
            self._json(400, {"ok": False, "error": f"invalid request: {error}"})
            return

        command = PendingCommand(request_id=request_id, method=method, params=params)
        try:
            COMMAND_QUEUE.put(command, timeout=1.0)
        except queue.Full:
            self._json(503, {"ok": False, "error": "Runtime Bridge queue is full"})
            return
        if not command.done.wait(COMMAND_WAIT_SECONDS):
            command.cancel()
            self._json(504, {"ok": False, "error": "Blender main-thread command timed out"})
            return
        if command.error is not None:
            status = 500 if command.fatal else 422
            self._json(status, {"ok": False, "id": request_id, "error": command.error})
            return
        self._json(200, {"ok": True, "id": request_id, "result": command.result})

    def log_message(self, format: str, *args: Any) -> None:
        print(f"[Blender Driver Bridge] {self.address_string()} {format % args}", flush=True)

    def _json(self, status: int, body: dict[str, Any]) -> None:
        encoded = json.dumps(body, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        try:
            self.wfile.write(encoded)
        except (BrokenPipeError, ConnectionResetError):
            pass


def drain_commands() -> float:
    for _ in range(4):
        try:
            command = COMMAND_QUEUE.get_nowait()
        except queue.Empty:
            break
        try:
            if not command.start():
                continue
            command.result = RUNTIME.dispatch(command.method, command.params)
        except BlenderDocumentRollbackError:
            command.error = traceback.format_exc()
            command.fatal = True
        except Exception:
            command.error = traceback.format_exc()
        finally:
            command.finish()
            COMMAND_QUEUE.task_done()
    return 0.01


def _artifact_path(value: str | None) -> Path:
    if not value:
        raise ValueError("filepath is required")
    path = Path(value).resolve()
    if not path.is_relative_to(WORKSPACE):
        raise ValueError("artifact path escapes the Workspace")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _vector(value: Any) -> list[float]:
    return [float(component) for component in value]


def _world_bounds(obj: bpy.types.Object) -> list[list[float]]:
    corners = [obj.matrix_world @ mathutils.Vector(corner) for corner in obj.bound_box]
    return [
        [min(corner[index] for corner in corners) for index in range(3)],
        [max(corner[index] for corner in corners) for index in range(3)],
    ]


def _image_size(path: Path) -> tuple[int, int]:
    image = bpy.data.images.load(str(path), check_existing=False)
    try:
        return int(image.size[0]), int(image.size[1])
    finally:
        bpy.data.images.remove(image)


def _frame_corners(frame: list[mathutils.Vector]) -> dict[str, mathutils.Vector]:
    top = sorted(frame, key=lambda value: value.y, reverse=True)[:2]
    bottom = sorted(frame, key=lambda value: value.y)[:2]
    return {
        "top_left": min(top, key=lambda value: value.x),
        "top_right": max(top, key=lambda value: value.x),
        "bottom_left": min(bottom, key=lambda value: value.x),
        "bottom_right": max(bottom, key=lambda value: value.x),
    }


def main() -> None:
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    server = http.server.ThreadingHTTPServer((HOST, PORT), RuntimeRequestHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, name="runtime-bridge", daemon=True)
    thread.start()
    bpy.app.timers.register(drain_commands, first_interval=0.01, persistent=True)
    print(
        f"[Blender Driver Bridge] ready http://{HOST}:{PORT} Blender {bpy.app.version_string}",
        flush=True,
    )


if __name__ == "__main__":
    main()
