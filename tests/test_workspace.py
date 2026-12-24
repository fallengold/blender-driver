import json
from pathlib import Path

import pytest

from blender_driver.audit import AuditStream
from blender_driver.workspace import Workspace, WorkspaceViolation


def test_workspace_creates_contract(tmp_path: Path) -> None:
    workspace = Workspace.create(tmp_path / "case")

    assert {path.name for path in workspace.root.iterdir()} == {
        "input",
        "work",
        "output",
        "trace",
    }


def test_workspace_rejects_escape_and_absolute_path(tmp_path: Path) -> None:
    workspace = Workspace.create(tmp_path / "case")

    with pytest.raises(WorkspaceViolation):
        workspace.resolve("../outside.py")
    with pytest.raises(WorkspaceViolation):
        workspace.resolve("/tmp/outside.py")
    with pytest.raises(WorkspaceViolation, match="does not exist"):
        workspace.resolve("work/missing.py", must_exist=True)


def test_workspace_rejects_symlink_escape(tmp_path: Path) -> None:
    workspace = Workspace.create(tmp_path / "case")
    outside = tmp_path / "outside.py"
    outside.write_text("pass\n", encoding="utf-8")
    workspace.resolve("work/link.py").symlink_to(outside)

    with pytest.raises(WorkspaceViolation, match="escapes"):
        workspace.resolve("work/link.py", must_exist=True)


def test_workspace_reads_utf8_script(tmp_path: Path) -> None:
    workspace = Workspace.create(tmp_path / "case")
    script = workspace.resolve("work/model.py")
    script.write_text("print('ok')\n", encoding="utf-8")

    source, path = workspace.read_script("work/model.py")

    assert source == "print('ok')\n"
    assert path == script


def test_workspace_script_size_utf8_and_file_type_boundaries(tmp_path: Path) -> None:
    workspace = Workspace.create(tmp_path / "case")
    exact = workspace.resolve("work/exact.py")
    exact.write_bytes(b"x" * 1_048_576)
    assert len(workspace.read_script("work/exact.py")[0]) == 1_048_576

    exact.write_bytes(b"x" * 1_048_577)
    with pytest.raises(WorkspaceViolation, match="exceeds"):
        workspace.read_script("work/exact.py")

    workspace.resolve("work/binary.py").write_bytes(b"\xff\xfe")
    with pytest.raises(WorkspaceViolation, match="UTF-8"):
        workspace.read_script("work/binary.py")

    with pytest.raises(WorkspaceViolation, match="not a file"):
        workspace.read_script("work")


def test_artifact_path_normalizes_suffix_inside_trace(tmp_path: Path) -> None:
    workspace = Workspace.create(tmp_path / "case")

    assert workspace.artifact_path("evt_1", "png") == workspace.resolve(
        "trace/artifacts/evt_1.png"
    )


def test_audit_stream_is_append_only_jsonl(tmp_path: Path) -> None:
    path = tmp_path / "trace" / "environment.jsonl"
    audit = AuditStream(path, environment_id="env_1")

    event_id = audit.write("environment.created", state="starting")
    audit.write("environment.ready", state="producing")

    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert records[0]["event_id"] == event_id
    assert [record["event"] for record in records] == [
        "environment.created",
        "environment.ready",
    ]


@pytest.mark.parametrize(
    "reserved", ["schema", "timestamp", "event_id", "environment_id"]
)
def test_audit_stream_rejects_reserved_field_overrides(tmp_path: Path, reserved: str) -> None:
    audit = AuditStream(tmp_path / "audit.jsonl", environment_id="env")

    with pytest.raises(ValueError, match="reserved"):
        audit.write("safe.event", **{reserved: "forged"})

    assert not (tmp_path / "audit.jsonl").exists()


def test_audit_event_name_cannot_be_overridden_by_fields(tmp_path: Path) -> None:
    audit = AuditStream(tmp_path / "audit.jsonl", environment_id="env")

    with pytest.raises(TypeError, match="multiple values"):
        audit.write("safe.event", **{"event": "forged"})
