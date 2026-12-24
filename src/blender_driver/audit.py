from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


class AuditStream:
    RESERVED_FIELDS = {
        "schema",
        "timestamp",
        "event_id",
        "environment_id",
        "event",
    }

    def __init__(self, path: str | Path, *, environment_id: str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.environment_id = environment_id
        self._lock = threading.Lock()

    def write(self, event: str, **fields: Any) -> str:
        conflicts = self.RESERVED_FIELDS.intersection(fields)
        if conflicts:
            names = ", ".join(sorted(conflicts))
            raise ValueError(f"Audit fields cannot override reserved fields: {names}")
        event_id = f"evt_{uuid.uuid4().hex}"
        record = {
            "schema": "blender-driver-audit/v1",
            "timestamp": datetime.now(UTC).isoformat(),
            "event_id": event_id,
            "environment_id": self.environment_id,
            "event": event,
            **fields,
        }
        encoded = json.dumps(record, ensure_ascii=True, separators=(",", ":")) + "\n"
        with self._lock, self.path.open("a", encoding="utf-8") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        return event_id
