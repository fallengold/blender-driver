"""Real Blender fixture used by test_document_resources_blender.py."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import shutil
import sys

import bpy

phase, root_arg, source_arg = sys.argv[sys.argv.index("--") + 1:]
root = Path(root_arg)
main = root / "main" / "scene.blend"
library = root / "library" / "asset.blend"
output = root / "output" / "submission.blend"
private = root / "private"


def image(name, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    value = bpy.data.images.new(name, width=2, height=2)
    value.pixels[:] = [0.2, 0.6, 0.9, 1.0] * 4
    value.filepath_raw = str(target)
    value.file_format = "PNG"
    value.save()
    value.use_fake_user = True
    return value


def inspect_resources():
    expected = {
        "child": main.parent / "textures" / "child.png",
        "parent": root / "shared" / "parent.png",
        "library-texture": library.parent / "texture.png",
    }
    for name, target in expected.items():
        value = bpy.data.images[name]
        resolved = Path(bpy.path.abspath(value.filepath, library=value.library)).resolve()
        assert resolved == target, (name, resolved, target)
        value.reload()
        assert len(value.pixels) == 16, name
        assert abs(value.pixels[2] - 0.9) < 0.01, (name, list(value.pixels))
    assert Path(bpy.path.abspath(bpy.data.libraries[0].filepath)).resolve() == library
    assert bpy.data.images["library-texture"].library is not None


if phase == "produce":
    for directory in (main.parent, library.parent, output.parent, private):
        directory.mkdir(parents=True, exist_ok=True)
    bpy.ops.wm.read_factory_settings(use_empty=True)
    linked = image("library-texture", library.parent / "texture.png")
    bpy.ops.mesh.primitive_cube_add()
    mat = bpy.data.materials.new("linked-material")
    mat.use_nodes = True
    texture = mat.node_tree.nodes.new("ShaderNodeTexImage")
    texture.image = linked
    mat.node_tree.links.new(
        texture.outputs["Color"], mat.node_tree.nodes.get("Principled BSDF").inputs["Base Color"]
    )
    bpy.context.object.data.materials.append(mat)
    bpy.ops.wm.save_as_mainfile(filepath=str(library))
    linked.filepath = "//texture.png"
    bpy.ops.wm.save_as_mainfile(filepath=str(library))
    bpy.ops.wm.read_factory_settings(use_empty=True)
    with bpy.data.libraries.load(str(library), link=True) as (_, destination):
        destination.objects = ["Cube"]
    bpy.context.scene.collection.objects.link(destination.objects[0])
    child = image("child", main.parent / "textures" / "child.png")
    parent = image("parent", root / "shared" / "parent.png")
    bpy.ops.wm.save_as_mainfile(filepath=str(main))
    child.filepath = "//textures/child.png"
    parent.filepath = "//../shared/parent.png"
    bpy.data.libraries[0].filepath = "//../library/asset.blend"
    bpy.ops.wm.save_as_mainfile(filepath=str(main), relative_remap=False)
    # Existing implicit filename-scoped cache must still get its slot mirrors.
    cache = main.parent / "blendcache_scene"
    cache.mkdir()
    (cache / "retained.txt").write_text("external cache stays unchanged")
    os.environ["BLENDER_DRIVER_BRIDGE_PORT"] = "12345"
    os.environ["BLENDER_DRIVER_WORKSPACE"] = str(root)
    spec = importlib.util.spec_from_file_location("recovery_runtime", source_arg)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    runtime = module.BlenderRuntime(code_error_recovery="document", checkpoint_dir=private)
    # Loading an editing input and Save As may introduce parent paths only after exec.
    bpy.ops.wm.read_factory_settings(use_empty=True)
    result = runtime.execute_code(
        f"bpy.ops.wm.open_mainfile(filepath={str(main)!r}, load_ui=False)"
    )
    assert result["executed"], result
    inspect_resources()
    before = (bpy.data.filepath, [(v.name, v.filepath) for v in bpy.data.images])
    result = runtime.execute_code("bpy.context.scene['retained'] = 7")
    assert result["executed"], result
    assert before == (bpy.data.filepath, [(v.name, v.filepath) for v in bpy.data.images])
    checkpoints = []
    for isolated in (False, True, False):
        code = "bpy.context.scene['retained'] = 99"
        if not isolated:
            code += "\nraise ValueError('intentional rollback')"
        result = runtime.execute_code(code, restore_after_execution=isolated)
        assert result["scene_effect"] == ("restored" if isolated else "rolled_back"), result
        assert bpy.context.scene["retained"] == 7
        checkpoints.append(bpy.data.filepath)
        inspect_resources()
    assert checkpoints[0] != checkpoints[1] and checkpoints[1] != checkpoints[2]
    assert all((private / f"blendcache_execute-{slot}").resolve() == cache for slot in (0, 1))
    result = runtime.execute_code(
        f"bpy.ops.wm.save_as_mainfile(filepath={str(output)!r}, relative_remap=True)"
    )
    assert result["executed"], result
    inspect_resources()
    result = runtime.execute_code("raise ValueError('after Save As')")
    assert result["scene_effect"] == "rolled_back", result
    inspect_resources()
    result = runtime.execute_code(
        f"bpy.ops.wm.save_as_mainfile(filepath={str(output)!r}, relative_remap=True)"
    )
    assert result["executed"], result
    # True dependencies on private storage remain invalid.
    bpy.data.images["parent"].filepath = str(private / "missing.png")
    bpy.data.images["parent"].filepath = "//" + os.path.relpath(
        private / "missing.png", Path(bpy.data.filepath).parent
    )
    try:
        runtime._mirror_relative_resource_roots()
    except RuntimeError as error:
        assert "inside checkpoint storage" in str(error), error
    else:
        raise AssertionError("accepted a private checkpoint dependency")
    shutil.rmtree(private)
    assert (cache / "retained.txt").read_text() == "external cache stays unchanged"
else:
    assert not private.exists()
    bpy.ops.wm.open_mainfile(filepath=str(output), load_ui=False)
    inspect_resources()
    assert bpy.context.scene["retained"] == 7
    bpy.ops.object.camera_add(location=(4, -4, 3))
    camera = bpy.context.object
    camera.rotation_euler = (-camera.location).to_track_quat("-Z", "Y").to_euler()
    scene = bpy.context.scene
    scene.camera = camera
    scene.world = bpy.data.worlds.new("test-world")
    scene.world.color = (0.8, 0.8, 0.8)
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = 1
    scene.render.resolution_x = scene.render.resolution_y = 32
    scene.render.resolution_percentage = 100
    scene.render.filepath = str(root / "reopened.png")
    bpy.ops.render.render(write_still=True)
    assert (root / "reopened.png").stat().st_size > 0
print(f"RESOURCE_RECOVERY_OK {phase}")
