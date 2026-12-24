import pytest

from blender_driver.state import EnvironmentLifecycle, InvalidTransition


def test_service_lifecycle_runs_and_stops_idempotently() -> None:
    state = EnvironmentLifecycle("env-test")
    state.mark_ready()
    state.require_running(action="execute")

    state.request_termination()
    state.request_termination()
    state.mark_terminated()
    state.request_termination()

    assert state.snapshot() == {
        "environment_id": "env-test",
        "state": "stopped",
        "failure": None,
    }


def test_service_rejects_operations_outside_running_state() -> None:
    state = EnvironmentLifecycle("env-test")
    with pytest.raises(InvalidTransition, match="cannot execute while service is starting"):
        state.require_running(action="execute")


def test_failure_is_visible_and_terminal() -> None:
    state = EnvironmentLifecycle("env-test")
    state.mark_ready()
    state.fail("Blender exited")
    state.request_termination()

    assert state.snapshot() == {
        "environment_id": "env-test",
        "state": "failed",
        "failure": "Blender exited",
    }
