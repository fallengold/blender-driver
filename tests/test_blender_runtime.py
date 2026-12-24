from __future__ import annotations

import importlib.util
import io
import json
import os
import queue
import sys
import types
from pathlib import Path
from typing import Any

import pytest


class FakeWindow:
    def __init__(
        self,
        *,
        width: int = 200,
        height: int = 100,
        x: int = 0,
        y: int = 0,
    ) -> None:
        self.width = width
        self.height = height
        self.x = x
        self.y = y


@pytest.fixture
def runtime_module(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BLENDER_DRIVER_BRIDGE_PORT", "12345")
    monkeypatch.setenv("BLENDER_DRIVER_WORKSPACE", "/tmp/blender-runtime-test")

    fake_bpy = types.ModuleType("bpy")
    fake_bpy.context = types.SimpleNamespace(window=FakeWindow())  # type: ignore[attr-defined]
    fake_bpy.app = types.SimpleNamespace(version_string="test", timers=types.SimpleNamespace())  # type: ignore[attr-defined]
    fake_bpy.path = types.SimpleNamespace(  # type: ignore[attr-defined]
        abspath=lambda value: str(Path("/tmp/blender-runtime-test") / value[2:])
        if value.startswith("//")
        else value
    )
    fake_mathutils = types.ModuleType("mathutils")
    monkeypatch.setitem(sys.modules, "bpy", fake_bpy)
    monkeypatch.setitem(sys.modules, "mathutils", fake_mathutils)

    path = Path(__file__).parents[1] / "src/blender_driver/blender_runtime.py"
    name = "blender_driver.blender_runtime"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def test_execute_code_uses_fresh_namespace_and_captures_streams(runtime_module) -> None:
    runtime = runtime_module.BlenderRuntime()

    first = runtime.execute_code(
        "import sys\nvalue = 7\nprint('hello')\nprint('warning', file=sys.stderr)",
        filename="/workspace/work/good.py",
    )
    second = runtime.execute_code("print('value' in globals())", mutates_scene=False)

    assert first == {
        "executed": True,
        "stdout": "hello\n",
        "stderr": "warning\n",
        "stdout_bytes": 6,
        "stderr_bytes": 8,
        "stdout_truncated": False,
        "stderr_truncated": False,
        "exception_type": None,
        "scene_revision": 1,
        "scene_effect": "committed",
        "paths": {
            "workspace_root": "/tmp/blender-runtime-test",
            "current_document": None,
            "document_root": None,
            "active_file_is_checkpoint": False,
        },
        "recovery": {
            "policy": "none",
            "checkpoint_bytes": 0,
            "save_ms": None,
            "restore_ms": None,
            "cleanup_pending": False,
            "active_file_is_checkpoint": False,
        },
    }
    assert second["stdout"] == "False\n"
    assert second["scene_revision"] == 1


def test_execution_namespace_exposes_stable_workspace_paths(runtime_module) -> None:
    runtime = runtime_module.BlenderRuntime()

    result = runtime.execute_code(
        "print(WORKSPACE_ROOT)\n"
        "print(workspace_path('work/assets/chair.blend'))\n"
        "print(workspace_path(WORKSPACE_ROOT / 'output/final.blend'))",
        mutates_scene=False,
    )

    assert result["executed"] is True
    assert result["stdout"].splitlines() == [
        "/tmp/blender-runtime-test",
        "/tmp/blender-runtime-test/work/assets/chair.blend",
        "/tmp/blender-runtime-test/output/final.blend",
    ]


def test_workspace_path_rejects_escape(runtime_module) -> None:
    with pytest.raises(ValueError, match="escapes the Blender Driver Workspace"):
        runtime_module.workspace_path("../outside")


def test_execute_code_uses_driver_module_name_not_main(runtime_module) -> None:
    runtime = runtime_module.BlenderRuntime()

    result = runtime.execute_code(
        "print(__name__, __file__)\n"
        "if __name__ == '__main__':\n"
        "    raise AssertionError('main guard must not run')",
        filename="/workspace/work/entrypoint.py",
        mutates_scene=False,
    )

    assert result["executed"] is True
    assert result["stdout"] == (
        "__blender_driver_exec__ /workspace/work/entrypoint.py\n"
    )


def test_execute_code_reuses_and_isolates_explicit_namespaces(runtime_module) -> None:
    runtime = runtime_module.BlenderRuntime()

    first = runtime.execute_code(
        "items = ['first']\n"
        "def append_item(value):\n"
        "    items.append(value)\n"
        "append_item('second')",
        namespace_id="modeling",
        mutates_scene=False,
    )
    reused = runtime.execute_code(
        "append_item('third')\nprint(items)",
        namespace_id="modeling",
        mutates_scene=False,
    )
    isolated = runtime.execute_code(
        "print('items' in globals())", namespace_id="materials", mutates_scene=False
    )

    assert first["namespace"] == {
        "id": "modeling",
        "revision": 1,
        "generation": 0,
        "effect": "committed",
    }
    assert reused["stdout"] == "['first', 'second', 'third']\n"
    assert reused["namespace"]["revision"] == 2
    assert isolated["stdout"] == "False\n"


def test_execution_error_resets_only_used_namespace_without_document_reload(
    runtime_module,
) -> None:
    runtime = runtime_module.BlenderRuntime(code_error_recovery="none")
    runtime.execute_code("items = []\nstable = 7", namespace_id="modeling", mutates_scene=False)
    runtime.execute_code("other = 9", namespace_id="other", mutates_scene=False)

    failed = runtime.execute_code(
        "items.append('partial')\nleaked = 1\nraise ValueError('failed')",
        namespace_id="modeling",
        mutates_scene=False,
    )
    recovered = runtime.execute_code(
        "print('items' in globals(), 'stable' in globals(), 'leaked' in globals())",
        namespace_id="modeling",
        mutates_scene=False,
    )
    untouched = runtime.execute_code("print(other)", namespace_id="other", mutates_scene=False)

    assert failed["namespace"] == {
        "id": "modeling",
        "revision": 0,
        "generation": 1,
        "effect": "reset",
    }
    assert failed["recovery"]["namespaces_reset"] == 1
    assert failed["scene_effect"] == "partial_possible"
    assert failed["scene_revision"] == 1
    assert recovered["stdout"] == "False False False\n"
    assert untouched["stdout"] == "9\n"


def test_compile_error_preserves_explicit_namespace(runtime_module) -> None:
    runtime = runtime_module.BlenderRuntime(code_error_recovery="none")
    runtime.execute_code(
        "value = 7\ndef source_file(): return __file__",
        filename="successful.py",
        namespace_id="modeling",
        mutates_scene=False,
    )

    failed = runtime.execute_code(
        "if True print('bad')", namespace_id="modeling", mutates_scene=False
    )
    filename_after_compile_error = runtime.execution_namespaces["modeling"].values["__file__"]
    recovered = runtime.execute_code(
        "print(value, source_file())", namespace_id="modeling", mutates_scene=False
    )

    assert failed["exception_type"] == "SyntaxError"
    assert failed["namespace"]["effect"] == "unchanged"
    assert failed["namespace"]["revision"] == 1
    assert filename_after_compile_error == "successful.py"
    assert recovered["stdout"] == "7 <blender-driver>\n"


def test_compile_error_does_not_allocate_new_namespace(runtime_module) -> None:
    runtime = runtime_module.BlenderRuntime(code_error_recovery="none")

    failed = runtime.execute_code(
        "if True print('bad')", namespace_id="never-created", mutates_scene=False
    )

    assert failed["exception_type"] == "SyntaxError"
    assert "namespace" not in failed
    assert runtime.execution_namespaces == {}


def test_base_exception_resets_explicit_namespace(runtime_module) -> None:
    runtime = runtime_module.BlenderRuntime(code_error_recovery="none")
    runtime.execute_code("value = 7", namespace_id="modeling", mutates_scene=False)

    failed = runtime.execute_code(
        "raise SystemExit(5)", namespace_id="modeling", mutates_scene=False
    )
    recovered = runtime.execute_code(
        "print('value' in globals())", namespace_id="modeling", mutates_scene=False
    )

    assert failed["exception_type"] == "SystemExit"
    assert failed["namespace"]["effect"] == "reset"
    assert recovered["stdout"] == "False\n"


def test_execution_namespace_validates_ids_and_limits_count(runtime_module) -> None:
    runtime = runtime_module.BlenderRuntime(code_error_recovery="none")

    for invalid in ("", "bad/id", "a" * 65):
        with pytest.raises(ValueError, match="namespace_id must match"):
            runtime.execute_code("pass", namespace_id=invalid)

    for index in range(runtime_module.MAX_EXECUTION_NAMESPACES):
        runtime.execute_code("pass", namespace_id=f"namespace-{index}")
    with pytest.raises(RuntimeError, match="at most 4"):
        runtime.execute_code("pass", namespace_id="namespace-overflow")


def test_failed_pre_execution_steps_do_not_consume_namespace_capacity(
    runtime_module, tmp_path: Path
) -> None:
    runtime = runtime_module.BlenderRuntime(code_error_recovery="none")

    for index in range(runtime_module.MAX_EXECUTION_NAMESPACES + 2):
        result = runtime.execute_code(
            "if True print('bad')",
            namespace_id=f"compile-failure-{index}",
            mutates_scene=False,
        )
        assert result["exception_type"] == "SyntaxError"
    assert runtime.execution_namespaces == {}

    document_runtime, _state, _calls = _document_runtime(runtime_module, tmp_path)
    runtime_module.bpy.ops.wm.save_as_mainfile = lambda **_kwargs: {"CANCELLED"}
    for index in range(runtime_module.MAX_EXECUTION_NAMESPACES + 2):
        with pytest.raises(RuntimeError, match="refused the document checkpoint"):
            document_runtime.execute_code("pass", namespace_id=f"checkpoint-failure-{index}")
    assert document_runtime.execution_namespaces == {}


def test_execute_code_returns_full_traceback_and_keeps_runtime_alive(runtime_module) -> None:
    runtime = runtime_module.BlenderRuntime()
    source = """
import sys
print("before failure")
print("captured warning", file=sys.stderr)
def nested():
    raise ValueError("bad model")
nested()
""".strip()

    failed = runtime.execute_code(source, filename="/workspace/work/bad.py")
    recovered = runtime.execute_code("print('still alive')", mutates_scene=False)

    assert failed["executed"] is False
    assert failed["exception_type"] == "ValueError"
    assert failed["stdout"] == "before failure\n"
    assert "captured warning\nTraceback (most recent call last):" in failed["stderr"]
    assert 'File "/workspace/work/bad.py", line 5, in nested' in failed["stderr"]
    assert "ValueError: bad model" in failed["stderr"]
    assert failed["stderr_bytes"] == len(failed["stderr"].encode("utf-8"))
    assert failed["stdout_bytes"] == len(failed["stdout"].encode("utf-8"))
    assert failed["stderr_truncated"] is False
    assert failed["stdout_truncated"] is False
    assert failed["scene_revision"] == 1
    assert failed["scene_effect"] == "partial_possible"
    assert recovered["executed"] is True
    assert recovered["stdout"] == "still alive\n"


@pytest.mark.parametrize(
    ("source", "exception_type", "message"),
    [
        ("if True print('bad')", "SyntaxError", "SyntaxError: invalid syntax"),
        ("raise SystemExit(9)", "SystemExit", "SystemExit: 9"),
        ("raise KeyboardInterrupt()", "KeyboardInterrupt", "KeyboardInterrupt"),
    ],
)
def test_execute_code_contains_compile_and_base_exceptions(
    runtime_module, source: str, exception_type: str, message: str
) -> None:
    result = runtime_module.BlenderRuntime().execute_code(source, filename="case.py")

    assert result["executed"] is False
    assert result["exception_type"] == exception_type
    assert "Traceback (most recent call last):" in result["stderr"]
    assert message in result["stderr"]


def _document_runtime(runtime_module, tmp_path: Path):
    state = {"value": "before"}
    snapshots: dict[str, str] = {}
    calls: list[tuple[str, str]] = []

    def save_as_mainfile(*, filepath: str, **_kwargs):
        calls.append(("save", filepath))
        snapshots[filepath] = state["value"]
        Path(filepath).write_bytes(b"BLENDER-test-checkpoint")
        return {"FINISHED"}

    def open_mainfile(*, filepath: str, **_kwargs):
        calls.append(("open", filepath))
        state["value"] = snapshots[filepath]
        runtime_module.bpy.data.filepath = filepath
        return {"FINISHED"}

    runtime_module.bpy.data = types.SimpleNamespace(
        filepath="", file_path_foreach=lambda _visit: None
    )
    runtime_module.bpy.utils = types.SimpleNamespace(blend_paths=lambda **_kwargs: [])
    runtime_module.bpy.state = state
    runtime_module.bpy.ops = types.SimpleNamespace(
        wm=types.SimpleNamespace(
            save_as_mainfile=save_as_mainfile,
            open_mainfile=open_mainfile,
        )
    )
    runtime = runtime_module.BlenderRuntime(code_error_recovery="document", checkpoint_dir=tmp_path)
    return runtime, state, calls


def test_document_recovery_requires_valid_policy_and_checkpoint_directory(
    runtime_module, tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match="must be 'document' or 'none'"):
        runtime_module.BlenderRuntime(code_error_recovery="invalid")
    with pytest.raises(ValueError, match="requires a checkpoint directory"):
        runtime_module.BlenderRuntime(code_error_recovery="document")

    missing = tmp_path / "missing"
    runtime = runtime_module.BlenderRuntime(code_error_recovery="document", checkpoint_dir=missing)
    with pytest.raises(RuntimeError, match="checkpoint directory is unavailable"):
        runtime.execute_code("pass")


def test_document_recovery_commits_success_and_removes_transient_checkpoint(
    runtime_module, tmp_path: Path
) -> None:
    runtime, state, calls = _document_runtime(runtime_module, tmp_path)

    result = runtime.execute_code("bpy.state['value'] = 'after'")

    assert result["executed"] is True
    assert result["scene_effect"] == "committed"
    assert result["scene_revision"] == 1
    assert result["recovery"]["policy"] == "document"
    assert result["recovery"]["checkpoint_bytes"] == len(b"BLENDER-test-checkpoint")
    assert result["recovery"]["save_ms"] >= 0
    assert result["recovery"]["restore_ms"] is None
    assert result["recovery"]["cleanup_pending"] is False
    assert result["recovery"]["active_file_is_checkpoint"] is False
    assert state["value"] == "after"
    assert [name for name, _path in calls] == ["save"]
    assert list(tmp_path.iterdir()) == []


def test_document_recovery_rolls_back_invalid_relative_path_created_by_successful_code(
    runtime_module, tmp_path: Path
) -> None:
    runtime, state, calls = _document_runtime(runtime_module, tmp_path)
    runtime_module.bpy.utils.blend_paths = lambda **_kwargs: (
        ["//.././private/cache"] if state["value"] == "invalid-path" else []
    )

    result = runtime.execute_code("bpy.state['value'] = 'invalid-path'")

    assert result["executed"] is False
    assert result["exception_type"] == "RuntimeError"
    assert "cannot mirror a relative Blender path" in result["stderr"]
    assert result["scene_effect"] == "rolled_back"
    assert result["scene_revision"] == 0
    assert state["value"] == "before"
    assert [name for name, _path in calls] == ["save", "open"]

    repaired = runtime.execute_code("bpy.state['value'] = 'workspace-cache'")
    assert repaired["executed"] is True
    assert repaired["scene_effect"] == "committed"
    assert repaired["scene_revision"] == 1


def test_document_recovery_restores_successful_isolated_execution(
    runtime_module, tmp_path: Path
) -> None:
    runtime, state, calls = _document_runtime(runtime_module, tmp_path)

    result = runtime.execute_code(
        "bpy.state['value'] = 'temporary'\nprint(bpy.state['value'])",
        restore_after_execution=True,
    )

    assert result["executed"] is True
    assert result["stdout"] == "temporary\n"
    assert result["scene_effect"] == "restored"
    assert result["scene_revision"] == 0
    assert result["recovery"]["restore_ms"] >= 0
    assert result["recovery"]["active_file_is_checkpoint"] is True
    assert result["paths"] == {
        "workspace_root": "/tmp/blender-runtime-test",
        "current_document": str(tmp_path / "execute-0.blend"),
        "document_root": str(tmp_path),
        "active_file_is_checkpoint": True,
    }
    assert state["value"] == "before"
    assert [name for name, _path in calls] == ["save", "open"]


def test_isolated_execution_requires_document_recovery_and_fresh_namespace(
    runtime_module, tmp_path: Path
) -> None:
    runtime = runtime_module.BlenderRuntime(code_error_recovery="none")
    with pytest.raises(RuntimeError, match="requires document recovery"):
        runtime.execute_code("pass", restore_after_execution=True)

    document_runtime, _state, _calls = _document_runtime(runtime_module, tmp_path)
    with pytest.raises(ValueError, match="does not support namespace_id"):
        document_runtime.execute_code("pass", namespace_id="scorer", restore_after_execution=True)


def test_document_recovery_restores_failed_mutation_and_runtime_bookkeeping(
    runtime_module, tmp_path: Path
) -> None:
    runtime, state, calls = _document_runtime(runtime_module, tmp_path)
    runtime.render_observations["stale"] = {"scene_revision": 0}

    result = runtime.execute_code(
        "bpy.state['value'] = 'partial'\nraise ValueError('undo me')",
        filename="failed-document.py",
    )

    assert result["executed"] is False
    assert result["scene_effect"] == "rolled_back"
    assert result["scene_revision"] == 0
    assert result["exception_type"] == "ValueError"
    assert 'File "failed-document.py", line 2' in result["stderr"]
    assert result["stderr"].endswith("ValueError: undo me\n")
    assert result["recovery"]["restore_ms"] >= 0
    assert result["recovery"]["cleanup_pending"] is False
    assert result["recovery"]["active_file_is_checkpoint"] is True
    assert state["value"] == "before"
    assert [name for name, _path in calls] == ["save", "open"]
    assert runtime.render_observations == {}
    checkpoint = Path(calls[-1][1])
    assert checkpoint.is_file()
    assert checkpoint.stat().st_mode & 0o777 == 0o600


def test_document_rollback_resets_every_explicit_namespace(runtime_module, tmp_path: Path) -> None:
    runtime, state, _calls = _document_runtime(runtime_module, tmp_path)
    runtime.execute_code("model_value = 7", namespace_id="modeling", mutates_scene=False)
    runtime.execute_code("material_value = 9", namespace_id="materials", mutates_scene=False)

    failed = runtime.execute_code("bpy.state['value'] = 'partial'\nraise ValueError('rollback')")
    modeling = runtime.execute_code(
        "print('model_value' in globals())", namespace_id="modeling", mutates_scene=False
    )
    materials = runtime.execute_code(
        "print('material_value' in globals())", namespace_id="materials", mutates_scene=False
    )

    assert failed["scene_effect"] == "rolled_back"
    assert failed["recovery"]["namespaces_reset"] == 2
    assert state["value"] == "before"
    assert modeling["stdout"] == "False\n"
    assert materials["stdout"] == "False\n"
    assert modeling["namespace"]["generation"] == 1
    assert materials["namespace"]["generation"] == 1


def test_named_mutating_failure_rolls_back_and_resets_each_namespace_once(
    runtime_module, tmp_path: Path
) -> None:
    runtime, state, _calls = _document_runtime(runtime_module, tmp_path)
    runtime.execute_code("model_value = 7", namespace_id="modeling", mutates_scene=False)
    runtime.execute_code("material_value = 9", namespace_id="materials", mutates_scene=False)

    failed = runtime.execute_code(
        "model_value = 99\nbpy.state['value'] = 'partial'\nraise ValueError('rollback')",
        namespace_id="modeling",
    )

    assert failed["scene_effect"] == "rolled_back"
    assert failed["namespace"] == {
        "id": "modeling",
        "revision": 0,
        "generation": 1,
        "effect": "reset",
    }
    assert failed["recovery"]["namespaces_reset"] == 2
    assert runtime.execution_namespaces["modeling"].generation == 1
    assert runtime.execution_namespaces["materials"].generation == 1
    assert state["value"] == "before"


def test_named_mutating_failure_without_document_recovery_is_partial_and_resets_only_used(
    runtime_module,
) -> None:
    runtime = runtime_module.BlenderRuntime(code_error_recovery="none")
    runtime.execute_code("value = 7", namespace_id="modeling", mutates_scene=False)
    runtime.execute_code("other = 9", namespace_id="materials", mutates_scene=False)

    failed = runtime.execute_code(
        "value = 99\nraise ValueError('partial')", namespace_id="modeling"
    )

    assert failed["scene_effect"] == "partial_possible"
    assert failed["scene_revision"] == 1
    assert failed["recovery"]["namespaces_reset"] == 1
    assert failed["namespace"]["effect"] == "reset"
    assert runtime.execution_namespaces["modeling"].generation == 1
    assert runtime.execution_namespaces["materials"].generation == 0


def test_document_recovery_does_not_checkpoint_compile_or_read_only_code(
    runtime_module, tmp_path: Path
) -> None:
    runtime, _state, calls = _document_runtime(runtime_module, tmp_path)

    syntax = runtime.execute_code("if True print('bad')")
    read_only = runtime.execute_code("print('observed')", mutates_scene=False)

    assert syntax["scene_effect"] == "none"
    assert syntax["scene_revision"] == 0
    assert syntax["recovery"]["checkpoint_bytes"] == 0
    assert read_only["executed"] is True
    assert read_only["scene_effect"] == "none"
    assert calls == []


def test_document_checkpoint_failure_prevents_user_code_execution(
    runtime_module, tmp_path: Path
) -> None:
    runtime, state, _calls = _document_runtime(runtime_module, tmp_path)
    runtime_module.bpy.ops.wm.save_as_mainfile = lambda **_kwargs: {"CANCELLED"}

    with pytest.raises(RuntimeError, match="refused the document checkpoint"):
        runtime.execute_code("bpy.state['value'] = 'must-not-run'")

    assert state["value"] == "before"
    assert runtime.scene_revision == 0
    assert list(tmp_path.iterdir()) == []


def test_document_checkpoint_failure_preserves_explicit_namespace(
    runtime_module, tmp_path: Path
) -> None:
    runtime, state, _calls = _document_runtime(runtime_module, tmp_path)
    runtime.execute_code("value = 7", namespace_id="modeling", mutates_scene=False)
    runtime_module.bpy.ops.wm.save_as_mainfile = lambda **_kwargs: {"CANCELLED"}

    with pytest.raises(RuntimeError, match="refused the document checkpoint"):
        runtime.execute_code("bpy.state['value'] = 'must-not-run'", namespace_id="modeling")

    recovered = runtime.execute_code("print(value)", namespace_id="modeling", mutates_scene=False)
    assert state["value"] == "before"
    assert recovered["stdout"] == "7\n"
    assert recovered["namespace"]["generation"] == 0


def test_document_checkpoint_preserves_absolute_resource_paths(
    runtime_module, tmp_path: Path
) -> None:
    runtime, _state, _calls = _document_runtime(runtime_module, tmp_path)
    original = runtime_module.bpy.ops.wm.save_as_mainfile

    def save_with_assertion(**kwargs):
        assert kwargs["copy"] is True
        assert kwargs["relative_remap"] is False
        return original(**kwargs)

    runtime_module.bpy.ops.wm.save_as_mainfile = save_with_assertion

    assert runtime.execute_code("pass")["executed"] is True


def test_document_rollback_can_checkpoint_again_without_self_created_relative_paths(
    runtime_module, tmp_path: Path
) -> None:
    runtime, state, _calls = _document_runtime(runtime_module, tmp_path)
    absolute_resource = "/opt/blender/essentials_brushes.blend"
    resource_path = {"value": absolute_resource}
    runtime_module.bpy.utils.blend_paths = lambda **_kwargs: [resource_path["value"]]
    original_save = runtime_module.bpy.ops.wm.save_as_mainfile

    def save_preserving_paths(**kwargs):
        if kwargs["relative_remap"]:
            resource_path["value"] = "//essentials_brushes.blend"
        return original_save(**kwargs)

    runtime_module.bpy.ops.wm.save_as_mainfile = save_preserving_paths

    failed = runtime.execute_code("bpy.state['value'] = 'partial'\nraise ValueError('rollback')")
    retried = runtime.execute_code("bpy.state['value'] = 'committed'")

    assert failed["scene_effect"] == "rolled_back"
    assert retried["executed"] is True
    assert state["value"] == "committed"
    assert resource_path["value"] == absolute_resource


def test_document_checkpoint_mirrors_relative_external_resources(
    runtime_module, tmp_path: Path
) -> None:
    runtime, state, calls = _document_runtime(runtime_module, tmp_path)
    source_root = tmp_path.parent / "workspace" / "textures"
    source_root.mkdir(parents=True, exist_ok=True)
    blend_path_arguments = {}

    def blend_paths(**kwargs):
        blend_path_arguments.update(kwargs)
        return ["//textures/albedo.png", "/absolute/cache.vdb"]

    runtime_module.bpy.utils.blend_paths = blend_paths
    runtime_module.bpy.path = types.SimpleNamespace(
        abspath=lambda value: str(source_root / "albedo.png") if value.startswith("//") else value
    )

    result = runtime.execute_code("bpy.state['value'] = 'committed'")

    assert result["executed"] is True
    assert state["value"] == "committed"
    assert [name for name, _path in calls] == ["save"]
    assert blend_path_arguments == {"absolute": False, "packed": False, "local": True}
    assert (tmp_path / "textures").is_symlink()
    assert (tmp_path / "textures").resolve() == source_root


def test_document_checkpoint_mirrors_single_segment_relative_resource(
    runtime_module, tmp_path: Path
) -> None:
    runtime, _state, _calls = _document_runtime(runtime_module, tmp_path)
    source = tmp_path.parent / "workspace" / "cache"
    source.mkdir(parents=True)
    runtime_module.bpy.utils.blend_paths = lambda **_kwargs: ["//cache/"]
    runtime_module.bpy.path = types.SimpleNamespace(abspath=lambda _value: str(source))

    result = runtime.execute_code("pass")

    assert result["executed"] is True
    assert (tmp_path / "cache").resolve() == source


def test_document_checkpoint_preserves_symlinks_inside_relative_root(
    runtime_module, tmp_path: Path
) -> None:
    runtime, _state, _calls = _document_runtime(runtime_module, tmp_path)
    source_root = tmp_path.parent / "workspace-symlink" / "textures"
    target_root = tmp_path.parent / "content-addressed"
    source_root.mkdir(parents=True, exist_ok=True)
    target_root.mkdir(exist_ok=True)
    target = target_root / "hash-123.png"
    target.write_bytes(b"pixels")
    leaf = source_root / "albedo.png"
    leaf.unlink(missing_ok=True)
    leaf.symlink_to(target)
    dangling = source_root / "missing.png"
    dangling.unlink(missing_ok=True)
    dangling.symlink_to(target_root / "not-created.png")
    runtime_module.bpy.utils.blend_paths = lambda **_kwargs: [
        "//textures/albedo.png",
        "//textures/missing.png",
    ]
    runtime_module.bpy.path = types.SimpleNamespace(
        abspath=lambda value: str(source_root / Path(value).name)
    )

    result = runtime.execute_code("pass")

    assert result["executed"] is True
    mirror = tmp_path / "textures"
    assert mirror.resolve() == source_root
    assert (mirror / "albedo.png").resolve() == target
    assert (mirror / "missing.png").is_symlink()
    assert (mirror / "missing.png").readlink() == target_root / "not-created.png"


@pytest.mark.parametrize(
    "relative_path",
    ["//./cache", "///absolute/cache"],
)
def test_document_checkpoint_rejects_escaping_relative_resource_paths(
    runtime_module, tmp_path: Path, relative_path: str
) -> None:
    runtime, state, calls = _document_runtime(runtime_module, tmp_path)
    runtime_module.bpy.utils.blend_paths = lambda **_kwargs: [relative_path]
    runtime_module.bpy.path = types.SimpleNamespace(abspath=lambda _value: "/shared/cache")

    with pytest.raises(RuntimeError, match="cannot mirror a relative Blender path"):
        runtime.execute_code("bpy.state['value'] = 'must-not-run'")

    assert state["value"] == "before"
    assert calls == []
    assert runtime.scene_revision == 0


def test_document_checkpoint_rejects_relative_resource_resolving_into_checkpoint(
    runtime_module, tmp_path: Path
) -> None:
    runtime, state, calls = _document_runtime(runtime_module, tmp_path)
    runtime_module.bpy.utils.blend_paths = lambda **_kwargs: ["//cache/file.bin"]
    runtime_module.bpy.path = types.SimpleNamespace(
        abspath=lambda _value: str(tmp_path / "cache/file.bin")
    )

    with pytest.raises(RuntimeError, match="resolves inside checkpoint storage"):
        runtime.execute_code("bpy.state['value'] = 'must-not-run'")

    assert state["value"] == "before"
    assert calls == []


def test_document_checkpoint_rejects_conflicting_relative_resource_roots(
    runtime_module, tmp_path: Path
) -> None:
    runtime, state, calls = _document_runtime(runtime_module, tmp_path)
    runtime_module.bpy.utils.blend_paths = lambda **_kwargs: [
        "//cache/first.bin",
        "//cache/second.bin",
    ]
    resolutions = iter(["/workspace-a/cache/first.bin", "/workspace-b/cache/second.bin"])
    runtime_module.bpy.path = types.SimpleNamespace(abspath=lambda _value: next(resolutions))

    with pytest.raises(RuntimeError, match="one checkpoint root to multiple locations"):
        runtime.execute_code("bpy.state['value'] = 'must-not-run'")

    assert state["value"] == "before"
    assert calls == []
    assert runtime.scene_revision == 0


def test_document_checkpoint_refreshes_relative_mirror_after_save_as(
    runtime_module, tmp_path: Path
) -> None:
    runtime, _state, _calls = _document_runtime(runtime_module, tmp_path)
    first_document = tmp_path.parent / "workspace-a" / "model.blend"
    second_document = tmp_path.parent / "workspace-b" / "model.blend"
    first_document.parent.joinpath("cache").mkdir(parents=True, exist_ok=True)
    second_document.parent.joinpath("cache").mkdir(parents=True, exist_ok=True)
    runtime_module.bpy.data.filepath = str(first_document)
    runtime_module.bpy.utils.blend_paths = lambda **_kwargs: ["//cache/file.bin"]
    runtime_module.bpy.path = types.SimpleNamespace(
        abspath=lambda _value: str(Path(runtime_module.bpy.data.filepath).parent / "cache/file.bin")
    )

    failed = runtime.execute_code("raise ValueError('rollback before Save As')")
    assert failed["scene_effect"] == "rolled_back"
    assert (tmp_path / "cache").resolve() == first_document.parent / "cache"

    runtime.execute_code(f"bpy.data.filepath = {str(second_document)!r}")
    runtime.execute_code("pass")

    assert (tmp_path / "cache").resolve() == second_document.parent / "cache"


def test_document_checkpoint_preserves_mirror_for_active_rollback_document(
    runtime_module, tmp_path: Path
) -> None:
    runtime, _state, calls = _document_runtime(runtime_module, tmp_path)
    source = {"root": tmp_path.parent / "workspace-a" / "cache"}
    source["root"].mkdir(parents=True, exist_ok=True)
    runtime_module.bpy.utils.blend_paths = lambda **_kwargs: ["//cache/file.bin"]
    runtime_module.bpy.path = types.SimpleNamespace(
        abspath=lambda _value: str(source["root"] / "file.bin")
    )
    failed = runtime.execute_code("raise ValueError('rollback')")
    assert failed["scene_effect"] == "rolled_back"
    assert runtime_module.bpy.data.filepath == calls[-1][1]

    source["root"] = tmp_path.parent / "workspace-b" / "cache"
    source["root"].mkdir(parents=True, exist_ok=True)
    with pytest.raises(RuntimeError, match="active checkpoint mirror"):
        runtime.execute_code("pass")

    assert (tmp_path / "cache").resolve() == tmp_path.parent / "workspace-a" / "cache"


@pytest.mark.parametrize("relative_path", ["//execute-0.blend", "//execute-1.blend/data"])
def test_document_checkpoint_rejects_reserved_relative_resource_roots(
    runtime_module, tmp_path: Path, relative_path: str
) -> None:
    runtime, _state, calls = _document_runtime(runtime_module, tmp_path)
    runtime_module.bpy.utils.blend_paths = lambda **_kwargs: [relative_path]
    runtime_module.bpy.path = types.SimpleNamespace(abspath=lambda value: "/workspace/" + value[2:])

    with pytest.raises(RuntimeError, match="conflicts with checkpoint storage"):
        runtime.execute_code("pass")

    assert calls == []


def test_document_checkpoint_relative_mirror_survives_restore_and_slot_alternation(
    runtime_module, tmp_path: Path
) -> None:
    runtime, _state, calls = _document_runtime(runtime_module, tmp_path)
    document = tmp_path.parent / "workspace-restore" / "model.blend"
    cache = document.parent / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    resource = cache / "file.bin"
    resource.write_bytes(b"cache")
    runtime_module.bpy.data.filepath = str(document)
    runtime_module.bpy.utils.blend_paths = lambda **_kwargs: ["//cache/file.bin"]
    runtime_module.bpy.path = types.SimpleNamespace(
        abspath=lambda value: str(Path(runtime_module.bpy.data.filepath).parent / value[2:])
    )

    first = runtime.execute_code("raise ValueError('first')")
    first_checkpoint = Path(calls[-1][1])
    assert first["scene_effect"] == "rolled_back"
    assert Path(runtime_module.bpy.path.abspath("//cache/file.bin")).resolve() == resource

    second = runtime.execute_code("raise ValueError('second')")
    second_checkpoint = Path(calls[-1][1])
    assert second["scene_effect"] == "rolled_back"
    assert second_checkpoint != first_checkpoint
    assert Path(runtime_module.bpy.path.abspath("//cache/file.bin")).resolve() == resource


def test_document_checkpoint_mirrors_implicit_blend_cache_across_slots(
    runtime_module, tmp_path: Path
) -> None:
    runtime, _state, calls = _document_runtime(runtime_module, tmp_path)
    document = tmp_path.parent / "workspace-point-cache" / "model.blend"
    implicit_cache = document.parent / "blendcache_model"
    implicit_cache.mkdir(parents=True)
    implicit_cache.joinpath("softbody_000001_00.bphys").write_bytes(b"cache")
    runtime_module.bpy.data.filepath = str(document)

    first = runtime.execute_code("raise ValueError('first')")
    first_checkpoint = Path(calls[-1][1])
    first_mirror = tmp_path / f"blendcache_{first_checkpoint.stem}"
    assert first["scene_effect"] == "rolled_back"
    assert first_mirror.is_symlink()
    assert first_mirror.resolve() == implicit_cache

    second = runtime.execute_code("raise ValueError('second')")
    second_checkpoint = Path(calls[-1][1])
    second_mirror = tmp_path / f"blendcache_{second_checkpoint.stem}"
    assert second["scene_effect"] == "rolled_back"
    assert second_checkpoint != first_checkpoint
    assert second_mirror.is_symlink()
    assert second_mirror.resolve() == implicit_cache


def test_active_checkpoint_ignores_its_own_unmaterialized_implicit_cache(
    runtime_module, tmp_path: Path
) -> None:
    runtime, _state, calls = _document_runtime(runtime_module, tmp_path)
    document = tmp_path.parent / "workspace-unbaked" / "model.blend"
    document.parent.mkdir(parents=True)
    runtime_module.bpy.data.filepath = str(document)
    runtime_module.bpy.utils.blend_paths = lambda **_kwargs: [
        f"//blendcache_{Path(runtime_module.bpy.data.filepath).stem}/"
    ]
    runtime_module.bpy.path = types.SimpleNamespace(
        abspath=lambda value: str(Path(runtime_module.bpy.data.filepath).parent / value[2:])
    )

    first = runtime.execute_code("raise ValueError('first')")
    second = runtime.execute_code("raise ValueError('second')")

    assert first["scene_effect"] == "rolled_back"
    assert second["scene_effect"] == "rolled_back"
    assert [name for name, _path in calls] == ["save", "open", "save", "open"]


def test_materialized_checkpoint_cache_survives_slot_alternation(
    runtime_module, tmp_path: Path
) -> None:
    runtime, _state, calls = _document_runtime(runtime_module, tmp_path)
    document = tmp_path.parent / "workspace-materialized" / "model.blend"
    document.parent.mkdir(parents=True)
    runtime_module.bpy.data.filepath = str(document)

    first = runtime.execute_code("raise ValueError('first')")
    first_checkpoint = Path(calls[-1][1])
    materialized = tmp_path / f"blendcache_{first_checkpoint.stem}"
    materialized.mkdir()
    materialized.joinpath("softbody_000001_00.bphys").write_bytes(b"cache")

    second = runtime.execute_code("raise ValueError('second')")
    second_checkpoint = Path(calls[-1][1])
    second_mirror = tmp_path / f"blendcache_{second_checkpoint.stem}"
    third = runtime.execute_code("raise ValueError('third')")

    assert first["scene_effect"] == "rolled_back"
    assert second["scene_effect"] == "rolled_back"
    assert third["scene_effect"] == "rolled_back"
    assert second_mirror.is_symlink()
    assert second_mirror.resolve() == materialized
    assert [name for name, _path in calls] == [
        "save",
        "open",
        "save",
        "open",
        "save",
        "open",
    ]


def test_active_checkpoint_refreshes_inactive_implicit_cache_slot(
    runtime_module, tmp_path: Path
) -> None:
    runtime, _state, _calls = _document_runtime(runtime_module, tmp_path)
    active_checkpoint = tmp_path / "execute-0.blend"
    inactive_checkpoint = tmp_path / "execute-1.blend"
    previous_cache = tmp_path.parent / f"{tmp_path.name}-previous-cache"
    current_cache = tmp_path.parent / f"{tmp_path.name}-current-cache"
    previous_cache.mkdir()
    current_cache.mkdir()
    active_mirror = tmp_path / "blendcache_execute-0"
    inactive_mirror = tmp_path / "blendcache_execute-1"
    active_mirror.symlink_to(current_cache, target_is_directory=True)
    inactive_mirror.symlink_to(previous_cache, target_is_directory=True)
    runtime._active_recovery_checkpoint = active_checkpoint
    runtime_module.bpy.data.filepath = str(active_checkpoint)

    runtime._mirror_implicit_blend_cache(inactive_checkpoint)

    assert active_mirror.resolve() == current_cache
    assert inactive_mirror.resolve() == current_cache


def test_active_checkpoint_replaces_materialized_inactive_cache_slot(
    runtime_module, tmp_path: Path
) -> None:
    runtime, _state, _calls = _document_runtime(runtime_module, tmp_path)
    active_checkpoint = tmp_path / "execute-0.blend"
    inactive_checkpoint = tmp_path / "execute-1.blend"
    active_cache = tmp_path / "blendcache_execute-0"
    inactive_cache = tmp_path / "blendcache_execute-1"
    active_cache.mkdir()
    active_cache.joinpath("current.bphys").write_bytes(b"current")
    inactive_cache.mkdir()
    inactive_cache.joinpath("stale.bphys").write_bytes(b"stale")
    runtime._active_recovery_checkpoint = active_checkpoint
    runtime_module.bpy.data.filepath = str(active_checkpoint)

    runtime._mirror_implicit_blend_cache(inactive_checkpoint)

    assert active_cache.is_dir()
    assert active_cache.joinpath("current.bphys").read_bytes() == b"current"
    assert inactive_cache.is_symlink()
    assert inactive_cache.resolve() == active_cache
    assert not list(tmp_path.glob(".blendcache_execute-1-*.stale"))


def test_materialized_inactive_cache_slot_is_restored_when_mirror_creation_fails(
    runtime_module, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, _state, _calls = _document_runtime(runtime_module, tmp_path)
    active_checkpoint = tmp_path / "execute-0.blend"
    inactive_checkpoint = tmp_path / "execute-1.blend"
    active_cache = tmp_path / "blendcache_execute-0"
    inactive_cache = tmp_path / "blendcache_execute-1"
    active_cache.mkdir()
    inactive_cache.mkdir()
    inactive_cache.joinpath("stale.bphys").write_bytes(b"stale")
    runtime._active_recovery_checkpoint = active_checkpoint
    runtime_module.bpy.data.filepath = str(active_checkpoint)
    original_symlink_to = Path.symlink_to

    def fail_inactive_mirror(
        path: Path, target: Path, target_is_directory: bool = False
    ) -> None:
        if path == inactive_cache:
            raise OSError("injected symlink failure")
        original_symlink_to(path, target, target_is_directory=target_is_directory)

    monkeypatch.setattr(Path, "symlink_to", fail_inactive_mirror)

    with pytest.raises(OSError, match="injected symlink failure"):
        runtime._mirror_implicit_blend_cache(inactive_checkpoint)

    assert inactive_cache.is_dir()
    assert inactive_cache.joinpath("stale.bphys").read_bytes() == b"stale"
    assert not list(tmp_path.glob(".blendcache_execute-1-*.stale"))


def test_relative_resource_rejects_reserved_implicit_cache_root(
    runtime_module, tmp_path: Path
) -> None:
    runtime, _state, calls = _document_runtime(runtime_module, tmp_path)
    runtime_module.bpy.utils.blend_paths = lambda **_kwargs: ["//blendcache_execute-0/albedo.png"]

    with pytest.raises(RuntimeError, match="conflicts with checkpoint storage"):
        runtime.execute_code("pass")

    assert calls == []


def test_implicit_blend_cache_removes_stale_mirror_after_save_as(
    runtime_module, tmp_path: Path
) -> None:
    runtime, _state, _calls = _document_runtime(runtime_module, tmp_path)
    original = tmp_path.parent / "workspace-with-cache" / "model.blend"
    original_cache = original.parent / "blendcache_model"
    original_cache.mkdir(parents=True)
    runtime_module.bpy.data.filepath = str(original)
    checkpoint = tmp_path / "execute-0.blend"

    runtime._mirror_implicit_blend_cache(checkpoint)
    mirror = tmp_path / "blendcache_execute-0"
    assert mirror.resolve() == original_cache

    saved_as = tmp_path.parent / "workspace-without-cache" / "renamed.blend"
    saved_as.parent.mkdir(parents=True)
    runtime_module.bpy.data.filepath = str(saved_as)
    runtime._mirror_implicit_blend_cache(checkpoint)

    assert not mirror.exists()
    assert not mirror.is_symlink()


def test_implicit_blend_cache_refresh_restores_previous_link_on_failure(
    runtime_module, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, _state, _calls = _document_runtime(runtime_module, tmp_path)
    previous_cache = tmp_path.parent / f"{tmp_path.name}-previous-cache"
    previous_cache.mkdir()
    mirror = tmp_path / "blendcache_execute-0"
    mirror.symlink_to(previous_cache, target_is_directory=True)
    document = tmp_path.parent / f"{tmp_path.name}-workspace-new-cache" / "model.blend"
    current_cache = document.parent / "blendcache_model"
    current_cache.mkdir(parents=True)
    runtime_module.bpy.data.filepath = str(document)
    original_symlink_to = Path.symlink_to
    attempts = 0

    def fail_refresh_once(path: Path, target, *args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("injected implicit mirror failure")
        return original_symlink_to(path, target, *args, **kwargs)

    monkeypatch.setattr(Path, "symlink_to", fail_refresh_once)

    with pytest.raises(OSError, match="injected implicit mirror failure"):
        runtime._mirror_implicit_blend_cache(tmp_path / "execute-0.blend")

    assert mirror.is_symlink()
    assert mirror.resolve() == previous_cache


def test_document_checkpoint_mirror_creation_is_failure_atomic(
    runtime_module, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, _state, calls = _document_runtime(runtime_module, tmp_path)
    source = tmp_path.parent / "workspace-atomic"
    source.joinpath("first").mkdir(parents=True, exist_ok=True)
    source.joinpath("second").mkdir(exist_ok=True)
    runtime_module.bpy.utils.blend_paths = lambda **_kwargs: [
        "//first/a.bin",
        "//second/b.bin",
    ]
    runtime_module.bpy.path = types.SimpleNamespace(abspath=lambda value: str(source / value[2:]))
    original = Path.symlink_to
    attempts = 0

    def fail_second(path: Path, target, *args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise OSError("injected symlink failure")
        return original(path, target, *args, **kwargs)

    monkeypatch.setattr(Path, "symlink_to", fail_second)

    with pytest.raises(OSError, match="injected symlink failure"):
        runtime.execute_code("pass")

    assert calls == []
    assert not (tmp_path / "first").exists()
    assert not (tmp_path / "first").is_symlink()
    assert not (tmp_path / "second").exists()
    assert not (tmp_path / "second").is_symlink()


def test_document_recovery_suspends_and_restores_blender_handlers(
    runtime_module, tmp_path: Path
) -> None:
    runtime, state, _calls = _document_runtime(runtime_module, tmp_path)

    def baseline_save(_unused=None):
        state["value"] = "save-handler-ran"

    def baseline_load(_unused=None):
        state["value"] = "load-handler-ran"

    handlers = types.SimpleNamespace(
        save_pre=[baseline_save],
        save_post=[],
        load_pre=[],
        load_post=[baseline_load],
    )
    runtime_module.bpy.app.handlers = handlers
    original_save = runtime_module.bpy.ops.wm.save_as_mainfile
    original_open = runtime_module.bpy.ops.wm.open_mainfile

    def save_without_callbacks(**kwargs):
        assert handlers.save_pre == []
        return original_save(**kwargs)

    def open_without_callbacks(**kwargs):
        assert handlers.load_post == []
        return original_open(**kwargs)

    runtime_module.bpy.ops.wm.save_as_mainfile = save_without_callbacks
    runtime_module.bpy.ops.wm.open_mainfile = open_without_callbacks

    result = runtime.execute_code(
        "bpy.app.handlers.load_post.append(lambda _: bpy.state.update(value='new-handler'))\n"
        "bpy.state['value'] = 'partial'\n"
        "raise ValueError('rollback')"
    )

    assert result["scene_effect"] == "rolled_back"
    assert state["value"] == "before"
    assert handlers.save_pre == [baseline_save]
    assert handlers.load_post == [baseline_load]


def test_invalid_document_checkpoint_is_rejected_and_removed(
    runtime_module, tmp_path: Path
) -> None:
    runtime, state, _calls = _document_runtime(runtime_module, tmp_path)

    def save_invalid(*, filepath: str, **_kwargs):
        Path(filepath).write_bytes(b"not-a-blend")
        return {"FINISHED"}

    runtime_module.bpy.ops.wm.save_as_mainfile = save_invalid

    with pytest.raises(RuntimeError, match="invalid document checkpoint"):
        runtime.execute_code("bpy.state['value'] = 'must-not-run'")

    assert state["value"] == "before"
    assert list(tmp_path.iterdir()) == []


def test_checkpoint_cleanup_failure_does_not_mask_save_failure(
    runtime_module, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, state, _calls = _document_runtime(runtime_module, tmp_path)

    def save_invalid(*, filepath: str, **_kwargs):
        Path(filepath).write_bytes(b"not-a-blend")
        return {"FINISHED"}

    original_unlink = Path.unlink

    def fail_checkpoint_cleanup(path: Path, *, missing_ok: bool = False) -> None:
        if path.name.startswith("execute-") and path.exists():
            raise OSError("checkpoint cleanup failed")
        original_unlink(path, missing_ok=missing_ok)

    runtime_module.bpy.ops.wm.save_as_mainfile = save_invalid
    monkeypatch.setattr(Path, "unlink", fail_checkpoint_cleanup)

    with pytest.raises(RuntimeError, match="invalid document checkpoint"):
        runtime.execute_code("bpy.state['value'] = 'must-not-run'")

    assert state["value"] == "before"


def test_document_restore_failure_is_a_fatal_runtime_error(runtime_module, tmp_path: Path) -> None:
    runtime, state, _calls = _document_runtime(runtime_module, tmp_path)
    runtime.execute_code("value = 'before'", namespace_id="modeling", mutates_scene=False)
    runtime_module.bpy.ops.wm.open_mainfile = lambda **_kwargs: {"CANCELLED"}

    with pytest.raises(runtime_module.BlenderDocumentRollbackError, match="failed to restore"):
        runtime.execute_code(
            "value = 'partial'\nbpy.state['value'] = 'partial'\nraise RuntimeError('bad')",
            namespace_id="modeling",
        )

    assert state["value"] == "partial"
    assert runtime.scene_revision == 0
    assert runtime.execution_namespaces["modeling"].generation == 0
    assert runtime.execution_namespaces["modeling"].values["value"] == "partial"


def test_document_recovery_alternates_active_checkpoint_slots(
    runtime_module, tmp_path: Path
) -> None:
    runtime, state, calls = _document_runtime(runtime_module, tmp_path)

    first = runtime.execute_code("bpy.state['value'] = 'one'\nraise ValueError('first')")
    first_checkpoint = Path(calls[-1][1])
    state["value"] = "between"
    second = runtime.execute_code("bpy.state['value'] = 'two'\nraise ValueError('second')")
    second_checkpoint = Path(calls[-1][1])

    assert first["scene_effect"] == second["scene_effect"] == "rolled_back"
    assert first_checkpoint.name == "execute-0.blend"
    assert second_checkpoint.name == "execute-1.blend"
    assert first_checkpoint.exists() is False
    assert second_checkpoint.is_file()
    assert state["value"] == "between"


def test_successful_save_as_releases_loaded_recovery_checkpoint(
    runtime_module, tmp_path: Path
) -> None:
    runtime, _state, calls = _document_runtime(runtime_module, tmp_path)
    runtime.execute_code("raise ValueError('rollback')")
    active_checkpoint = Path(calls[-1][1])
    assert active_checkpoint.is_file()

    result = runtime.execute_code(
        "bpy.data.filepath = '/workspace/user-save.blend'", mutates_scene=False
    )

    assert result["executed"] is True
    assert runtime._active_recovery_checkpoint is None
    assert active_checkpoint.exists() is False
    assert result["recovery"]["active_file_is_checkpoint"] is False


def test_committed_code_reports_checkpoint_cleanup_failure_without_losing_result(
    runtime_module, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, state, _calls = _document_runtime(runtime_module, tmp_path)
    monkeypatch.setattr(runtime, "_discard_checkpoint", lambda _path: False)

    result = runtime.execute_code("bpy.state['value'] = 'committed'")

    assert result["executed"] is True
    assert result["scene_effect"] == "committed"
    assert result["scene_revision"] == 1
    assert result["recovery"]["cleanup_pending"] is True
    assert state["value"] == "committed"


def test_failed_second_checkpoint_preserves_active_rollback_document(
    runtime_module, tmp_path: Path
) -> None:
    runtime, state, calls = _document_runtime(runtime_module, tmp_path)
    runtime.execute_code("raise ValueError('first')")
    active = Path(calls[-1][1])
    runtime_module.bpy.ops.wm.save_as_mainfile = lambda **_kwargs: {"CANCELLED"}

    with pytest.raises(RuntimeError, match="refused the document checkpoint"):
        runtime.execute_code("bpy.state['value'] = 'must-not-run'")

    assert active.is_file()
    assert runtime._active_recovery_checkpoint == active
    assert state["value"] == "before"


def test_execute_code_survives_executed_code_closing_capture_streams(runtime_module) -> None:
    runtime = runtime_module.BlenderRuntime()

    failed = runtime.execute_code(
        "import sys\nsys.stdout.close()\nsys.stderr.close()\nraise ValueError('after close')"
    )
    recovered = runtime.execute_code("print('recovered')", mutates_scene=False)

    assert failed["executed"] is False
    assert failed["exception_type"] == "ValueError"
    assert "Traceback (most recent call last):" in failed["stderr"]
    assert "ValueError: after close" in failed["stderr"]
    assert recovered["stdout"] == "recovered\n"


def test_capture_buffer_caps_many_chunked_writes_by_utf8_bytes(runtime_module) -> None:
    runtime = runtime_module.BlenderRuntime()
    chunk = "0123456789abcdef" * 64
    repeats = runtime_module.MAX_CAPTURE_BYTES // len(chunk) + 20

    result = runtime.execute_code(
        f"import sys\nfor _ in range({repeats}): sys.stdout.write({chunk!r})",
        mutates_scene=False,
    )

    expected_bytes = repeats * len(chunk.encode("utf-8"))
    assert result["executed"] is True
    assert result["stdout_bytes"] == expected_bytes
    assert len(result["stdout"].encode("utf-8")) == runtime_module.MAX_CAPTURE_BYTES
    assert result["stdout"] == (chunk * repeats)[: runtime_module.MAX_CAPTURE_BYTES]
    assert result["stdout_truncated"] is True
    assert result["stderr_bytes"] == 0
    assert result["stderr_truncated"] is False


def test_capture_buffer_never_splits_utf8_code_points(runtime_module) -> None:
    capture = runtime_module.CaptureBuffer(4)

    assert capture.write("abc") == 3
    assert capture.write("\U0001f642") == 1
    assert capture.write("z") == 1

    assert capture.getvalue() == "abc"
    assert capture.stored_bytes == 3
    assert capture.total_bytes == 8
    assert capture.truncated is True


def test_head_tail_capture_with_zero_budget_retains_no_content(runtime_module) -> None:
    capture = runtime_module.HeadTailCaptureBuffer(0)

    assert capture.write("x" * 10_000) == 10_000
    assert capture.total_bytes == 10_000
    assert capture.getvalue() == ""
    assert capture._prefix == bytearray()
    assert capture._suffix == bytearray()


@pytest.mark.parametrize(
    ("operation", "arguments"),
    [("seek", "2_000_000"), ("truncate", "2_000_000")],
)
def test_execute_code_capture_exposes_no_resizable_stringio_operations(
    runtime_module, operation: str, arguments: str
) -> None:
    runtime = runtime_module.BlenderRuntime()
    source = f"""
import sys
try:
    getattr(sys.stdout, {operation!r})({arguments})
except AttributeError:
    pass
print("bounded")
""".strip()

    result = runtime.execute_code(source, mutates_scene=False)

    assert result["executed"] is True
    assert result["stdout"] == "bounded\n"
    assert result["stdout_bytes"] == 8
    assert result["stdout_truncated"] is False
    assert not hasattr(runtime_module.CaptureBuffer(1), operation)


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_execute_code_escapes_lone_surrogates_in_streams(runtime_module, stream: str) -> None:
    destination = "" if stream == "stdout" else ", file=sys.stderr"
    source = f"import sys\nprint('\\ud800'{destination})"

    result = runtime_module.BlenderRuntime().execute_code(source, mutates_scene=False)

    expected = "\\ud800\n"
    assert result["executed"] is True
    assert result[stream] == expected
    assert result[f"{stream}_bytes"] == len(expected.encode("utf-8"))
    assert result[f"{stream}_truncated"] is False
    result[stream].encode("utf-8")


def test_execute_code_escapes_lone_surrogate_in_exception_message(
    runtime_module,
) -> None:
    runtime = runtime_module.BlenderRuntime()

    failed = runtime.execute_code("raise ValueError('\\ud800')", mutates_scene=False)
    recovered = runtime.execute_code("print('recovered')", mutates_scene=False)

    assert failed["executed"] is False
    assert failed["exception_type"] == "ValueError"
    assert "Traceback (most recent call last):" in failed["stderr"]
    assert failed["stderr"].endswith("ValueError: \\ud800\n")
    assert failed["stderr_bytes"] == len(failed["stderr"].encode("utf-8"))
    assert failed["stderr_truncated"] is False
    assert recovered["executed"] is True
    assert recovered["stdout"] == "recovered\n"


def test_execute_code_caps_large_stderr_but_preserves_traceback(
    runtime_module, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime_module, "MAX_CAPTURE_BYTES", 2048)
    runtime = runtime_module.BlenderRuntime()
    line = "warning:" + "x" * 120
    repeats = 200
    source = f"""
import sys
for _ in range({repeats}):
    print({line!r}, file=sys.stderr)
def nested_failure():
    raise RuntimeError("bounded failure")
nested_failure()
""".strip()

    result = runtime.execute_code(source, filename="/workspace/work/large-stderr.py")

    emitted_stderr_bytes = repeats * len((line + "\n").encode("utf-8"))
    assert result["executed"] is False
    assert result["exception_type"] == "RuntimeError"
    assert result["stderr_bytes"] > emitted_stderr_bytes
    assert len(result["stderr"].encode("utf-8")) <= 2048
    assert result["stderr_truncated"] is True
    assert "Traceback (most recent call last):" in result["stderr"]
    assert 'File "/workspace/work/large-stderr.py", line 5, in nested_failure' in result["stderr"]
    assert result["stderr"].endswith("RuntimeError: bounded failure\n")


def test_execute_code_retains_traceback_head_tail_and_summary_when_traceback_is_large(
    runtime_module, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime_module, "MAX_CAPTURE_BYTES", 2048)
    runtime = runtime_module.BlenderRuntime()
    functions = [f"def frame_{index}():\n    return frame_{index + 1}()" for index in range(80)]
    source = "\n".join(
        functions + ["def frame_80():\n    raise RuntimeError('deep bounded failure')", "frame_0()"]
    )

    result = runtime.execute_code(source, filename="/workspace/work/deep.py")

    assert result["executed"] is False
    assert result["exception_type"] == "RuntimeError"
    assert result["stderr_bytes"] > 2048
    assert len(result["stderr"].encode("utf-8")) <= 2048
    assert result["stderr_truncated"] is True
    assert result["stderr"].startswith("Traceback (most recent call last):")
    assert "... [traceback truncated] ..." in result["stderr"]
    assert result["stderr"].endswith("RuntimeError: deep bounded failure\n")


def test_execute_code_bounds_huge_exception_message_and_retains_type_and_message_ends(
    runtime_module, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime_module, "MAX_CAPTURE_BYTES", 4096)
    runtime = runtime_module.BlenderRuntime()
    message = "message-start-" + "x" * 300_000 + "-message-end"

    result = runtime.execute_code(
        f"raise LookupError({message!r})", filename="/workspace/work/huge-message.py"
    )

    assert result["executed"] is False
    assert result["exception_type"] == "LookupError"
    assert result["stderr_bytes"] > 300_000
    assert len(result["stderr"].encode("utf-8")) <= 4096
    assert result["stderr_truncated"] is True
    assert "Traceback (most recent call last):" in result["stderr"]
    assert "... [traceback truncated] ..." in result["stderr"]
    assert "LookupError: message-start-" in result["stderr"]
    assert "... [exception message truncated] ..." in result["stderr"]
    assert result["stderr"].endswith("-message-end\n")


def test_get_revision_is_lightweight(runtime_module) -> None:
    runtime = runtime_module.BlenderRuntime()
    runtime.scene_revision = 7

    assert runtime.dispatch("get_revision", {}) == {"scene_revision": 7}


def test_external_desktop_mutation_invalidates_observations(runtime_module) -> None:
    runtime = runtime_module.BlenderRuntime()
    runtime.render_observations["before-xtest"] = {
        "width": 10,
        "height": 8,
        "scene_revision": 0,
        "camera": {"camera_type": "PERSP"},
        "_camera": {},
    }

    result = runtime.dispatch("mark_desktop_mutation", {})

    assert result == {"accepted": True, "scene_revision": 1}
    assert runtime.probe("before-xtest", 0.5, 0.5)["stale"] is True


def test_dispatch_rejects_unknown_method(runtime_module) -> None:
    with pytest.raises(ValueError, match="Unknown Runtime Bridge method"):
        runtime_module.BlenderRuntime().dispatch("not-a-method", {})


def test_cancelled_pending_command_is_drained_without_dispatch(runtime_module) -> None:
    dispatched: list[tuple[str, dict[str, Any]]] = []
    runtime_module.COMMAND_QUEUE = queue.Queue(maxsize=16)
    runtime_module.RUNTIME = types.SimpleNamespace(
        dispatch=lambda method, params: dispatched.append((method, params))
    )
    command = runtime_module.PendingCommand("req-timeout", "execute_code", {"code": "bad"})
    runtime_module.COMMAND_QUEUE.put(command)

    assert command.cancel() is True
    assert command.cancel() is False
    assert runtime_module.drain_commands() == 0.01

    assert dispatched == []
    assert command.state == "cancelled"
    assert command.done.is_set()
    assert runtime_module.COMMAND_QUEUE.unfinished_tasks == 0


def test_running_command_cannot_be_cancelled(runtime_module) -> None:
    command = runtime_module.PendingCommand("req-running", "render", {})

    assert command.start() is True
    assert command.cancel() is False
    command.finish()

    assert command.state == "done"
    assert command.done.is_set()


def test_document_rollback_failure_is_marked_fatal_by_command_drain(runtime_module) -> None:
    runtime_module.COMMAND_QUEUE = queue.Queue(maxsize=16)
    runtime_module.RUNTIME = types.SimpleNamespace(
        dispatch=lambda _method, _params: (_ for _ in ()).throw(
            runtime_module.BlenderDocumentRollbackError("restore failed")
        )
    )
    command = runtime_module.PendingCommand("req-fatal", "execute_code", {"code": "bad"})
    runtime_module.COMMAND_QUEUE.put(command)

    assert runtime_module.drain_commands() == 0.01

    assert command.fatal is True
    assert "BlenderDocumentRollbackError: restore failed" in command.error
    assert command.state == "done"


class ImmediateCommandQueue:
    def __init__(
        self,
        *,
        result=None,
        error: str | None = None,
        fatal: bool = False,
        full: bool = False,
    ) -> None:
        self.result = result
        self.error = error
        self.fatal = fatal
        self.full = full
        self.commands = []

    def put(self, command, timeout: float) -> None:
        if self.full:
            raise queue.Full
        self.commands.append(command)
        command.result = self.result
        command.error = self.error
        command.fatal = self.fatal
        command.done.set()


def runtime_request(runtime_module, *, path: str = "/command", body: bytes = b"{}", auth=True):
    replies: list[tuple[int, dict[str, Any]]] = []
    request = types.SimpleNamespace(
        path=path,
        headers={"Content-Length": str(len(body))},
        rfile=io.BytesIO(body),
        _authorized=lambda: auth,
        _json=lambda status, payload: replies.append((status, payload)),
    )
    return request, replies


def test_runtime_http_get_health_and_not_found(runtime_module) -> None:
    replies: list[tuple[int, dict[str, Any]]] = []
    request = types.SimpleNamespace(
        path="/health", _json=lambda status, body: replies.append((status, body))
    )
    runtime_module.RuntimeRequestHandler.do_GET(request)
    assert replies[-1][0] == 200
    assert replies[-1][1]["status"] == "ok"

    request.path = "/missing"
    runtime_module.RuntimeRequestHandler.do_GET(request)
    assert replies[-1] == (404, {"error": "not found"})


@pytest.mark.parametrize(
    ("path", "auth", "content_length", "body", "expected"),
    [
        ("/missing", True, "2", b"{}", 404),
        ("/command", True, "bad", b"{}", 400),
        ("/command", True, "0", b"", 413),
        ("/command", True, str(2 * 1024 * 1024 + 1), b"{}", 413),
        ("/command", True, "1", b"{", 400),
        ("/command", True, "2", b"{}", 400),
    ],
)
def test_runtime_http_rejects_invalid_requests(
    runtime_module,
    path: str,
    auth: bool,
    content_length: str,
    body: bytes,
    expected: int,
) -> None:
    request, replies = runtime_request(runtime_module, path=path, body=body, auth=auth)
    request.headers["Content-Length"] = content_length

    runtime_module.RuntimeRequestHandler.do_POST(request)

    assert replies[-1][0] == expected


@pytest.mark.parametrize(
    ("queue_kwargs", "expected"),
    [
        ({"result": {"scene_revision": 3}}, 200),
        ({"error": "Traceback: bad bpy"}, 422),
        ({"error": "rollback failed", "fatal": True}, 500),
        ({"full": True}, 503),
    ],
)
def test_runtime_http_command_result_classification(
    runtime_module, queue_kwargs: dict[str, Any], expected: int
) -> None:
    body = json.dumps({"id": "req-1", "method": "probe", "params": {}}).encode()
    request, replies = runtime_request(runtime_module, body=body)
    runtime_module.COMMAND_QUEUE = ImmediateCommandQueue(**queue_kwargs)

    runtime_module.RuntimeRequestHandler.do_POST(request)

    assert replies[-1][0] == expected
    if expected == 200:
        assert replies[-1][1]["result"] == {"scene_revision": 3}


def test_runtime_http_timeout_cancels_queued_command(runtime_module) -> None:
    body = json.dumps({"id": "req-timeout", "method": "render", "params": {}}).encode()
    request, replies = runtime_request(runtime_module, body=body)
    runtime_module.COMMAND_QUEUE = queue.Queue(maxsize=16)
    runtime_module.COMMAND_WAIT_SECONDS = 0

    runtime_module.RuntimeRequestHandler.do_POST(request)
    command = runtime_module.COMMAND_QUEUE.get_nowait()
    runtime_module.COMMAND_QUEUE.task_done()

    assert replies[-1][0] == 504
    assert command.state == "cancelled"


def test_runtime_http_json_response_writes_headers_and_body(runtime_module) -> None:
    statuses: list[int] = []
    headers: list[tuple[str, str]] = []
    output = io.BytesIO()
    handler = types.SimpleNamespace(
        send_response=lambda status: statuses.append(status),
        send_header=lambda name, value: headers.append((name, value)),
        end_headers=lambda: None,
        wfile=output,
    )

    runtime_module.RuntimeRequestHandler._json(handler, 200, {"ok": True})

    assert statuses == [200]
    assert ("Content-Type", "application/json") in headers
    assert json.loads(output.getvalue()) == {"ok": True}


def test_scene_info_reports_camera_empty_and_render_configuration(runtime_module) -> None:
    camera = types.SimpleNamespace(
        name="Camera",
        type="CAMERA",
        location=(1, 2, 3),
        rotation_euler=(0.1, 0.2, 0.3),
        scale=(1, 1, 1),
        dimensions=(0.5, 0.5, 0.5),
        visible_get=lambda: True,
        material_slots=[],
        data=types.SimpleNamespace(type="PERSP", lens=50, clip_start=0.1, clip_end=1000),
    )
    empty = types.SimpleNamespace(
        name="Guide",
        type="EMPTY",
        location=(0, 0, 0),
        rotation_euler=(0, 0, 0),
        scale=(1, 1, 1),
        dimensions=(0, 0, 0),
        visible_get=lambda: False,
        material_slots=[types.SimpleNamespace(material=types.SimpleNamespace(name="Marker"))],
        data=None,
    )
    scene = types.SimpleNamespace(
        name="Scene",
        objects=[camera, empty],
        camera=camera,
        render=types.SimpleNamespace(
            engine="BLENDER_EEVEE_NEXT",
            resolution_x=640,
            resolution_y=480,
            resolution_percentage=75,
        ),
        frame_current=12,
    )
    runtime_module.bpy.context.scene = scene
    runtime_module.bpy.data = types.SimpleNamespace(
        materials=[types.SimpleNamespace(name="Marker")],
        collections=[types.SimpleNamespace(name="Collection")],
    )

    result = runtime_module.BlenderRuntime().get_scene_info()

    assert result["active_camera"] == "Camera"
    assert result["object_type_counts"] == {"CAMERA": 1, "EMPTY": 1}
    assert result["objects"][0]["camera"]["lens"] == 50.0
    assert result["objects"][1]["visible"] is False
    assert result["render"]["resolution"] == [640, 480, 75]
    assert result["paths"] == {
        "workspace_root": "/tmp/blender-runtime-test",
        "current_document": None,
        "document_root": None,
        "active_file_is_checkpoint": False,
    }


class ObjectStore(dict):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.removed = []

    def remove(self, value, *, do_unlink: bool) -> None:
        self.removed.append((value, do_unlink))


class CameraStore:
    def __init__(self) -> None:
        self.removed = []

    def remove(self, value) -> None:
        self.removed.append(value)


@pytest.mark.parametrize("mode", ["engine", "viewport"])
@pytest.mark.parametrize("format", ["png", "jpeg"])
@pytest.mark.parametrize("render_fails", [False, True])
def test_render_restores_scene_and_records_probeable_observation(
    runtime_module, tmp_path: Path, mode: str, format: str, render_fails: bool
) -> None:
    runtime_module.WORKSPACE = tmp_path
    path = tmp_path / f"{mode}.{format}"
    camera_data = types.SimpleNamespace(type="PERSP", users=1)
    camera = types.SimpleNamespace(name="Camera", type="CAMERA", data=camera_data)
    old_camera = object()
    image_settings = types.SimpleNamespace(file_format="PNG", color_mode="RGBA", quality=75)
    render_settings = types.SimpleNamespace(
        filepath="old-path", image_settings=image_settings, fps=24, fps_base=1.001
    )
    scene = types.SimpleNamespace(camera=old_camera, render=render_settings, frame_current=37)
    objects = ObjectStore({"Camera": camera})
    cameras = CameraStore()
    calls: list[str] = []

    def write_render(kind: str) -> None:
        calls.append(kind)
        assert image_settings.file_format == format.upper()
        assert image_settings.color_mode == ("RGB" if format == "jpeg" else "RGBA")
        assert image_settings.quality == (92 if format == "jpeg" else 75)
        if render_fails:
            raise RuntimeError("render failed")
        Path(scene.render.filepath).write_bytes(b"image")

    runtime_module.bpy.context.scene = scene
    runtime_module.bpy.data = types.SimpleNamespace(objects=objects, cameras=cameras)
    runtime_module.bpy.ops = types.SimpleNamespace(
        render=types.SimpleNamespace(
            render=lambda **kwargs: write_render("engine"),
            opengl=lambda **kwargs: write_render("viewport"),
        )
    )
    runtime_module.BlenderRuntime._camera_observation = staticmethod(
        lambda camera, scene: (
            {"camera_id": "Camera", "camera_type": "PERSP", "clip_start": 0.1, "clip_end": 100},
            {"matrix_world": object(), "frame_local": []},
        )
    )
    runtime_module._image_size = lambda value: (320, 200)

    runtime = runtime_module.BlenderRuntime()
    if render_fails:
        with pytest.raises(RuntimeError, match="render failed"):
            runtime.render("Camera", mode=mode, filepath=str(path), format=format)
        assert scene.camera is old_camera
        assert scene.render.filepath == "old-path"
        assert vars(image_settings) == {"file_format": "PNG", "color_mode": "RGBA", "quality": 75}
        return
    result = runtime.render("Camera", mode=mode, filepath=str(path), format=format)

    assert result["format"] == format
    assert calls == [mode]
    assert result["resolution"] == [320, 200]
    assert result["camera_destroyed"] is False
    assert result["frame"] == 37
    assert result["fps"] == pytest.approx(24 / 1.001)
    assert result["render_id"] in runtime.render_observations
    assert scene.camera is old_camera
    assert scene.render.filepath == "old-path"
    assert vars(image_settings) == {"file_format": "PNG", "color_mode": "RGBA", "quality": 75}


def test_render_destroys_preview_camera_and_evicts_old_observation(
    runtime_module, tmp_path: Path
) -> None:
    runtime_module.WORKSPACE = tmp_path
    path = tmp_path / "preview.png"
    camera_data = types.SimpleNamespace(type="PERSP", users=0)
    camera = types.SimpleNamespace(name="Preview", type="CAMERA", data=camera_data)
    scene = types.SimpleNamespace(
        camera=None,
        render=types.SimpleNamespace(
            filepath="",
            image_settings=types.SimpleNamespace(file_format="PNG"),
            fps=24,
            fps_base=1.0,
        ),
        frame_current=1,
    )
    objects = ObjectStore({"Preview": camera})
    cameras = CameraStore()
    runtime_module.bpy.context.scene = scene
    runtime_module.bpy.data = types.SimpleNamespace(objects=objects, cameras=cameras)
    runtime_module.bpy.ops = types.SimpleNamespace(
        render=types.SimpleNamespace(render=lambda **kwargs: path.write_bytes(b"png"))
    )
    runtime_module.BlenderRuntime._camera_observation = staticmethod(
        lambda camera, scene: (
            {"camera_id": "Preview", "camera_type": "PERSP", "clip_start": 0.1, "clip_end": 100},
            {"matrix_world": object(), "frame_local": []},
        )
    )
    runtime_module._image_size = lambda value: (64, 64)
    runtime = runtime_module.BlenderRuntime()
    runtime.render_observations = {f"old-{index}": {} for index in range(64)}

    result = runtime.render("Preview", destroy_after_preview=True, filepath=str(path))

    assert result["camera_destroyed"] is True
    assert runtime.scene_revision == 1
    assert objects.removed == [(camera, True)]
    assert cameras.removed == [camera_data]
    assert len(runtime.render_observations) == 64
    assert "old-0" not in runtime.render_observations


def test_render_animation_frame_sets_and_restores_timeline(runtime_module) -> None:
    frames: list[int] = []
    render_arguments: dict[str, object] = {}

    class Scene:
        frame_current = 9
        render = types.SimpleNamespace(
            resolution_x=64,
            resolution_y=64,
            resolution_percentage=100,
        )

        def frame_set(self, frame: int) -> None:
            self.frame_current = frame
            frames.append(frame)

    runtime_module.bpy.context.scene = Scene()
    runtime = runtime_module.BlenderRuntime()
    runtime.animation_render_original_frame = 9

    def render(*args, **kwargs):
        render_arguments.update(kwargs)
        return {
            "scene_revision": 3,
            "frame": runtime_module.bpy.context.scene.frame_current,
            "fps": 24.0,
            "resolution": [64, 64],
        }

    runtime.render = render  # type: ignore[method-assign]

    result = runtime.render_animation_frame("Camera", frame=42, filepath="unused.png")

    assert frames == [42]
    assert runtime_module.bpy.context.scene.frame_current == 42
    assert result["frame"] == 42
    assert "render_id" not in result
    assert render_arguments["retain_observation"] is False
    assert runtime.render_observations == {}

    restored = runtime.end_animation_render()
    assert restored["restored"] is True
    assert frames == [42, 9]
    assert runtime_module.bpy.context.scene.frame_current == 9


def test_render_animation_frame_restores_timeline_after_render_error(runtime_module) -> None:
    frames: list[int] = []

    class Scene:
        frame_current = 7
        render = types.SimpleNamespace(
            resolution_x=64,
            resolution_y=64,
            resolution_percentage=100,
        )

        def frame_set(self, frame: int) -> None:
            self.frame_current = frame
            frames.append(frame)

    runtime_module.bpy.context.scene = Scene()
    runtime = runtime_module.BlenderRuntime()
    runtime.animation_render_original_frame = 7

    def fail_render(*args, **kwargs):
        raise RuntimeError("render failed")

    runtime.render = fail_render  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="render failed"):
        runtime.render_animation_frame("Camera", frame=21, filepath="unused.png")

    assert frames == [21]
    assert runtime_module.bpy.context.scene.frame_current == 21
    runtime.end_animation_render()
    assert frames == [21, 7]
    assert runtime_module.bpy.context.scene.frame_current == 7


def test_render_animation_frame_rejects_frame_evaluated_oversized_resolution(
    runtime_module,
) -> None:
    rendered = False

    class Scene:
        frame_current = 7
        render = types.SimpleNamespace(
            resolution_x=10,
            resolution_y=10,
            resolution_percentage=100,
        )

        def frame_set(self, frame: int) -> None:
            self.frame_current = frame
            self.render.resolution_x = 8192
            self.render.resolution_y = 8192

    runtime_module.bpy.context.scene = Scene()
    runtime = runtime_module.BlenderRuntime()
    runtime.animation_render_original_frame = 7

    def render(*args, **kwargs):
        nonlocal rendered
        rendered = True

    runtime.render = render  # type: ignore[method-assign]

    with pytest.raises(ValueError, match="pixel limit"):
        runtime.render_animation_frame(
            "Camera",
            frame=21,
            filepath="unused.png",
            max_pixels=8192 * 8192 - 1,
        )

    assert rendered is False
    assert runtime.animation_render_last_frame is None


def test_end_animation_render_preserves_restore_state_after_frame_set_error(
    runtime_module,
) -> None:
    class Scene:
        frame_current = 21
        should_fail = True

        def frame_set(self, frame: int) -> None:
            if self.should_fail:
                self.should_fail = False
                raise RuntimeError("depsgraph restore failed")
            self.frame_current = frame

    scene = Scene()
    runtime_module.bpy.context.scene = scene
    runtime = runtime_module.BlenderRuntime()
    runtime.animation_render_original_frame = 7
    runtime.animation_render_last_frame = 21

    with pytest.raises(RuntimeError, match="depsgraph restore failed"):
        runtime.end_animation_render()

    assert runtime.animation_render_original_frame == 7
    assert runtime.animation_render_last_frame == 21
    assert runtime.end_animation_render()["restored"] is True
    assert scene.frame_current == 7


@pytest.mark.parametrize("frame", [True, 1.5, "2"])
def test_render_animation_frame_rejects_non_integer_frame(runtime_module, frame: object) -> None:
    with pytest.raises(TypeError, match="frame must be an integer"):
        runtime_module.BlenderRuntime().render_animation_frame(
            "Camera",
            frame=frame,
            filepath="unused.png",  # type: ignore[arg-type]
        )


def test_animation_render_sequence_advances_monotonically_and_restores_once(
    runtime_module,
) -> None:
    frames: list[int] = []

    class Scene:
        frame_current = 12
        render = types.SimpleNamespace(
            resolution_x=320,
            resolution_y=240,
            resolution_percentage=50,
            fps=24,
            fps_base=1.001,
        )

        def frame_set(self, frame: int) -> None:
            self.frame_current = frame
            frames.append(frame)

    runtime_module.bpy.context.scene = Scene()
    runtime = runtime_module.BlenderRuntime()
    rendered: list[int] = []

    def render(*args, **kwargs):
        rendered.append(runtime_module.bpy.context.scene.frame_current)
        return {
            "scene_revision": 0,
            "frame": runtime_module.bpy.context.scene.frame_current,
            "fps": 24.0,
            "resolution": [160, 120],
        }

    runtime.render = render  # type: ignore[method-assign]
    context = runtime.begin_animation_render()
    assert context["original_frame"] == 12
    assert context["resolution"] == [160, 120]
    assert context["fps"] == pytest.approx(24 / 1.001)

    runtime.render_animation_frame("Camera", 1, filepath="unused.png")
    runtime.render_animation_frame("Camera", 2, filepath="unused.png")
    runtime.render_animation_frame("Camera", 3, filepath="unused.png")
    with pytest.raises(ValueError, match="monotonically"):
        runtime.render_animation_frame("Camera", 3, filepath="unused.png")

    assert rendered == [1, 2, 3]
    assert frames == [1, 2, 3]
    runtime.end_animation_render()
    assert frames == [1, 2, 3, 12]
    assert runtime.animation_render_original_frame is None
    assert runtime.end_animation_render()["restored"] is False


def test_render_animation_frame_requires_begin(runtime_module) -> None:
    with pytest.raises(RuntimeError, match="has not begun"):
        runtime_module.BlenderRuntime().render_animation_frame(
            "Camera", frame=1, filepath="unused.png"
        )


def test_render_rejects_mode_missing_camera_and_missing_file(
    runtime_module, tmp_path: Path
) -> None:
    runtime_module.WORKSPACE = tmp_path
    runtime_module.bpy.data = types.SimpleNamespace(objects=ObjectStore(), cameras=CameraStore())
    runtime = runtime_module.BlenderRuntime()
    with pytest.raises(ValueError, match="mode"):
        runtime.render("Camera", mode="bad", filepath=str(tmp_path / "bad.png"))
    with pytest.raises(ValueError, match="Camera object not found"):
        runtime.render("Camera", filepath=str(tmp_path / "missing.png"))


def test_cycles_only_render_policy_rejects_eevee_and_viewport(
    runtime_module,
) -> None:
    scene = types.SimpleNamespace(
        render=types.SimpleNamespace(engine="BLENDER_EEVEE_NEXT"),
    )
    runtime = runtime_module.BlenderRuntime(render_policy="cycles_only")

    with pytest.raises(ValueError, match="requires scene render engine CYCLES"):
        runtime._validate_render_policy("engine", scene)

    scene.render.engine = "CYCLES"
    assert runtime._validate_render_policy("engine", scene) == {
        "policy": "cycles_only",
        "engine": "CYCLES",
    }

    with pytest.raises(ValueError, match="rejects viewport"):
        runtime._validate_render_policy("viewport", scene)


def test_render_rejects_unprobeable_camera_and_border(runtime_module, tmp_path: Path) -> None:
    runtime_module.WORKSPACE = tmp_path
    camera = types.SimpleNamespace(
        name="Camera", type="CAMERA", data=types.SimpleNamespace(type="PANO")
    )
    runtime_module.bpy.data = types.SimpleNamespace(
        objects=ObjectStore({"Camera": camera}), cameras=CameraStore()
    )
    runtime = runtime_module.BlenderRuntime()

    with pytest.raises(ValueError, match="PERSP and ORTHO"):
        runtime.render("Camera", filepath=str(tmp_path / "pano.png"))

    camera.data.type = "PERSP"
    runtime_module.bpy.context.scene = types.SimpleNamespace(
        render=types.SimpleNamespace(use_border=True)
    )
    with pytest.raises(ValueError, match="border rendering"):
        runtime.render("Camera", filepath=str(tmp_path / "border.png"))


@pytest.mark.parametrize("coordinate", [-1, 2, float("nan"), float("inf")])
def test_probe_rejects_invalid_coordinates(runtime_module, coordinate: float) -> None:
    with pytest.raises(ValueError, match="normalized"):
        runtime_module.BlenderRuntime().probe("render", coordinate, 0.5)


def test_probe_unknown_and_stale_observations(runtime_module) -> None:
    runtime = runtime_module.BlenderRuntime()
    with pytest.raises(ValueError, match="Unknown or expired"):
        runtime.probe("missing", 0.5, 0.5)

    runtime.scene_revision = 2
    runtime.render_observations["old"] = {
        "width": 10,
        "height": 8,
        "scene_revision": 1,
        "camera": {"camera_type": "PERSP"},
        "_camera": {},
    }
    result = runtime.probe("old", 1.0, 1.0)

    assert result["stale"] is True
    assert result["hit"] is False
    assert result["source_pixel"] == [9, 7]


def test_probe_rejects_observation_from_another_scene_frame(runtime_module) -> None:
    runtime = runtime_module.BlenderRuntime()
    runtime_module.bpy.context.scene = types.SimpleNamespace(frame_current=12)
    runtime.render_observations["other-frame"] = {
        "width": 10,
        "height": 8,
        "scene_revision": 0,
        "frame": 11,
        "fps": 24.0,
        "camera": {"camera_type": "PERSP"},
        "_camera": {},
    }

    result = runtime.probe("other-frame", 0.5, 0.5)

    assert result["stale"] is True
    assert result["hit"] is False
    assert result["source_frame"] == 11
    assert result["source_fps"] == 24.0
    assert result["error"] == "Scene frame changed after render; render again before probing"


def test_document_restore_detaches_native_resource_paths(runtime_module, tmp_path: Path) -> None:
    runtime, _state, _calls = _document_runtime(runtime_module, tmp_path)
    source = tmp_path.parent / "assets"
    source.mkdir(exist_ok=True)
    (tmp_path / "assets").symlink_to(source, target_is_directory=True)
    local = types.SimpleNamespace(library=None)
    linked = types.SimpleNamespace(library=object())
    writable = types.SimpleNamespace(is_readonly=False)
    readonly = types.SimpleNamespace(is_readonly=True)
    paths = [
        (local, "//assets/image.png", writable),
        (local, "//assets/font.ttf", writable),
        (local, "//assets/library.blend", writable),
        (linked, "//textures/library-image.png", writable),
        (local, "//blendcache_execute-0/", readonly),
        (local, "/original/absolute.png", writable),
        (local, "<builtin>", writable),
    ]
    replacements = []
    runtime_module.bpy.path.abspath = lambda raw: str(tmp_path / raw[2:])
    runtime_module.bpy.data.file_path_foreach = lambda visit: replacements.extend(
        visit(owner, raw, metadata) for owner, raw, metadata in paths
    )

    runtime._detach_checkpoint_resource_paths()

    assert replacements == [
        str(source / "image.png"),
        str(source / "font.ttf"),
        str(source / "library.blend"),
        None,
        None,
        None,
        None,
    ]


def test_document_restore_rejects_path_rewrite_failure(runtime_module, tmp_path: Path) -> None:
    runtime, _state, _calls = _document_runtime(runtime_module, tmp_path)

    def fail_visitor(_visit):
        raise ValueError("native path traversal failed")

    runtime_module.bpy.data.file_path_foreach = fail_visitor
    with pytest.raises(runtime_module.BlenderDocumentRollbackError, match="native path traversal"):
        runtime.execute_code("raise ValueError('intentional')")


@pytest.mark.parametrize("isolated", [False, True])
def test_parent_relative_dependencies_preserve_targets_through_checkpoint_and_recovery(
    runtime_module, tmp_path: Path, isolated: bool,
) -> None:
    checkpoint_root = tmp_path / "private" / "checkpoints"
    checkpoint_root.mkdir(parents=True)
    runtime, state, calls = _document_runtime(runtime_module, checkpoint_root)
    document = tmp_path / "workspace" / "work" / "scene.blend"
    document.parent.mkdir(parents=True)
    resource = tmp_path / "workspace" / "textures" / "albedo.png"
    resource.parent.mkdir()
    resource.write_bytes(b"unchanged pixels")
    library = tmp_path / "installation" / "brushes.blend"
    library.parent.mkdir()
    library.write_bytes(b"unchanged library")
    resources = ["//../textures/albedo.png", "//../../installation/brushes.blend"]
    original_resources = list(resources)
    runtime_module.bpy.data.filepath = str(document)
    runtime_module.bpy.utils.blend_paths = lambda **_kwargs: list(resources)
    runtime_module.bpy.path = types.SimpleNamespace(
        abspath=lambda value: str(Path(runtime_module.bpy.data.filepath).parent / value[2:])
        if value.startswith("//") else value,
    )
    original_save = runtime_module.bpy.ops.wm.save_as_mainfile
    original_open = runtime_module.bpy.ops.wm.open_mainfile
    snapshots = {}

    def save_as_mainfile(**kwargs):
        before = (runtime_module.bpy.data.filepath, list(resources))
        targets = [Path(runtime_module.bpy.path.abspath(raw)).resolve() for raw in resources]
        snapshots[kwargs["filepath"]] = [
            "//" + os.path.relpath(target, Path(kwargs["filepath"]).parent)
            if kwargs["relative_remap"] else raw
            for raw, target in zip(resources, targets)
        ]
        outcome = original_save(**kwargs)
        assert before == (runtime_module.bpy.data.filepath, resources)
        return outcome

    def open_mainfile(**kwargs):
        outcome = original_open(**kwargs)
        resources[:] = snapshots[kwargs["filepath"]]
        return outcome

    runtime_module.bpy.ops.wm.save_as_mainfile = save_as_mainfile
    runtime_module.bpy.ops.wm.open_mainfile = open_mainfile
    # A successful checkpoint must not modify the live document's RNA paths.
    committed = runtime.execute_code("bpy.state['value'] = 'committed'")
    assert committed["executed"] is True
    assert runtime_module.bpy.data.filepath == str(document)
    assert resources == original_resources
    for turn in range(2):
        code = "bpy.state['value'] = 'partial'"
        if not isolated:
            code += "\nraise ValueError('rollback')"
        result = runtime.execute_code(code, restore_after_execution=isolated)
        assert result["executed"] is isolated
        assert result["scene_effect"] == ("restored" if isolated else "rolled_back")
        assert state["value"] == "committed"
        assert [Path(runtime_module.bpy.path.abspath(raw)).resolve() for raw in resources] == [
            resource, library,
        ]
        assert resource.read_bytes() == b"unchanged pixels"
        assert library.read_bytes() == b"unchanged library"
    restored = [path for action, path in calls if action == "open"]
    assert Path(restored[0]).name != Path(restored[1]).name
    assert all(path.parent == checkpoint_root for path in checkpoint_root.iterdir())
    assert list(resource.parent.iterdir()) == [resource]
    assert list(library.parent.iterdir()) == [library]


def test_save_as_parent_dependency_commits_and_is_remapped_on_next_checkpoint(
    runtime_module, tmp_path: Path,
) -> None:
    checkpoint_root = tmp_path / "private"
    checkpoint_root.mkdir()
    runtime, _state, _calls = _document_runtime(runtime_module, checkpoint_root)
    old_document = tmp_path / "work" / "scene.blend"
    new_document = tmp_path / "output" / "scene.blend"
    old_document.parent.mkdir()
    new_document.parent.mkdir()
    texture = tmp_path / "textures" / "color.png"
    texture.parent.mkdir()
    texture.write_bytes(b"pixels")
    runtime_module.bpy.data.filepath = str(old_document)
    resource = {"path": str(texture)}
    snapshots = {}
    original_save = runtime_module.bpy.ops.wm.save_as_mainfile
    original_open = runtime_module.bpy.ops.wm.open_mainfile
    runtime_module.bpy.utils.blend_paths = lambda **_kwargs: [resource["path"]]
    runtime_module.bpy.path = types.SimpleNamespace(
        abspath=lambda value: str(Path(runtime_module.bpy.data.filepath).parent / value[2:])
        if value.startswith("//") else value,
    )

    def save_as_mainfile(**kwargs):
        target = Path(runtime_module.bpy.path.abspath(resource["path"])).resolve()
        saved_resource = ("//" + os.path.relpath(target, Path(kwargs["filepath"]).parent)
                          if kwargs.get("relative_remap", True) else resource["path"])
        snapshots[kwargs["filepath"]] = saved_resource
        outcome = original_save(**kwargs)
        if not kwargs.get("copy", False):
            runtime_module.bpy.data.filepath = kwargs["filepath"]
            resource["path"] = saved_resource
        return outcome

    def open_mainfile(**kwargs):
        outcome = original_open(**kwargs)
        resource["path"] = snapshots[kwargs["filepath"]]
        return outcome

    runtime_module.bpy.ops.wm.save_as_mainfile = save_as_mainfile
    runtime_module.bpy.ops.wm.open_mainfile = open_mainfile
    saved = runtime.execute_code(
        f"bpy.ops.wm.save_as_mainfile(filepath={str(new_document)!r}, relative_remap=True)"
    )
    assert saved["executed"] is True
    assert saved["scene_effect"] == "committed"
    assert resource["path"] == "//../textures/color.png"
    rolled_back = runtime.execute_code("raise ValueError('after Save As')")
    assert rolled_back["scene_effect"] == "rolled_back"
    assert Path(runtime_module.bpy.path.abspath(resource["path"])).resolve() == texture
    assert texture.read_bytes() == b"pixels"


def test_parent_dependency_inside_checkpoint_storage_is_still_rejected(
    runtime_module, tmp_path: Path,
) -> None:
    runtime, state, calls = _document_runtime(runtime_module, tmp_path)
    runtime_module.bpy.utils.blend_paths = lambda **_kwargs: ["//../private/cache"]
    runtime_module.bpy.path = types.SimpleNamespace(abspath=lambda _value: str(tmp_path / "cache"))
    with pytest.raises(RuntimeError, match="resolves inside checkpoint storage"):
        runtime.execute_code("bpy.state['value'] = 'must-not-run'")
    assert state["value"] == "before"
    assert calls == []
