from __future__ import annotations

import threading
from dataclasses import dataclass, field
from enum import StrEnum


class EnvironmentState(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


class InvalidTransition(RuntimeError):
    pass


@dataclass
class EnvironmentLifecycle:
    environment_id: str
    state: EnvironmentState = EnvironmentState.STARTING
    failure: str | None = None
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def mark_ready(self) -> None:
        self._transition(EnvironmentState.STARTING, EnvironmentState.RUNNING)

    def require_running(self, *, action: str) -> None:
        with self._lock:
            if self.state is not EnvironmentState.RUNNING:
                raise InvalidTransition(f"cannot {action} while service is {self.state.value}")

    def request_termination(self) -> None:
        with self._lock:
            if self.state in {EnvironmentState.STOPPED, EnvironmentState.FAILED}:
                return
            self.state = EnvironmentState.STOPPING

    def mark_terminated(self) -> None:
        self._transition(EnvironmentState.STOPPING, EnvironmentState.STOPPED)

    def fail(self, reason: str) -> None:
        with self._lock:
            if self.state is EnvironmentState.STOPPED:
                return
            self.failure = reason
            self.state = EnvironmentState.FAILED

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return {
                "environment_id": self.environment_id,
                "state": self.state.value,
                "failure": self.failure,
            }

    def _transition(self, expected: EnvironmentState, target: EnvironmentState) -> None:
        with self._lock:
            if self.state is not expected:
                raise InvalidTransition(
                    f"cannot transition {self.state.value} to {target.value}; "
                    f"expected {expected.value}"
                )
            self.state = target
