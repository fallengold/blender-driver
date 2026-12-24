from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


class WorkspaceViolation(ValueError):
    pass


@dataclass(frozen=True)
class Workspace:
    root: Path

    @classmethod
    def create(cls, root: str | Path) -> Workspace:
        resolved = Path(root).expanduser().resolve()
        resolved.mkdir(parents=True, exist_ok=True)
        for name in ("input", "work", "output", "trace"):
            (resolved / name).mkdir(exist_ok=True)
        (resolved / "trace" / "code").mkdir(exist_ok=True)
        (resolved / "trace" / "artifacts").mkdir(exist_ok=True)
        (resolved / "trace" / "process").mkdir(exist_ok=True)
        return cls(resolved)

    def resolve(self, relative_path: str, *, must_exist: bool = False) -> Path:
        supplied = Path(relative_path)
        if supplied.is_absolute():
            raise WorkspaceViolation("Workspace paths must be relative")
        candidate = (self.root / supplied).resolve(strict=False)
        if not candidate.is_relative_to(self.root):
            raise WorkspaceViolation("Path escapes the Workspace")
        if must_exist:
            try:
                candidate = candidate.resolve(strict=True)
            except FileNotFoundError as error:
                raise WorkspaceViolation("Workspace path does not exist") from error
            if not candidate.is_relative_to(self.root):
                raise WorkspaceViolation("Path escapes the Workspace")
        return candidate

    def read_script(self, relative_path: str, *, max_bytes: int = 1_048_576) -> tuple[str, Path]:
        path = self.resolve(relative_path, must_exist=True)
        if not path.is_file():
            raise WorkspaceViolation("Script path is not a file")
        data = path.read_bytes()
        if len(data) > max_bytes:
            raise WorkspaceViolation(f"Script exceeds {max_bytes} bytes")
        try:
            source = data.decode("utf-8")
        except UnicodeDecodeError as error:
            raise WorkspaceViolation("Scripts must be UTF-8") from error
        return source, path

    def artifact_path(self, event_id: str, suffix: str) -> Path:
        safe_suffix = suffix if suffix.startswith(".") else f".{suffix}"
        return self.resolve(f"trace/artifacts/{event_id}{safe_suffix}")
