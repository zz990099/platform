"""Real SDK/Router/Mock process acceptance for the standalone inspection server."""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from tests.support.observability import assert_sanitized
from tests.support.router import RouterEndpoint
from tests.support.stage2_inspection_process import run_inspection_process_acceptance

pytestmark = pytest.mark.integration


def _mapping(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise AssertionError(f"{label} must be a JSON object")
    return cast(dict[str, object], value)


def _list_of_mappings(value: object, *, label: str) -> list[dict[str, object]]:
    if not isinstance(value, list):
        raise AssertionError(f"{label} must be a JSON list")
    result: list[dict[str, object]] = []
    for item in cast(list[object], value):
        result.append(_mapping(item, label=label))
    return result


def _assert_process_cleanup(
    *,
    rm_report: dict[str, object],
    dm_report: dict[str, object],
    inspection_start: dict[str, object],
    client_report: dict[str, object],
) -> None:
    pids = {
        int(cast(int, rm_report["pid"])),
        int(cast(int, dm_report["pid"])),
        int(cast(int, inspection_start["pid"])),
        int(cast(int, client_report["pid"])),
    }
    assert len(pids) == 4
    assert rm_report["runtime_closed"] is True
    assert rm_report["session_open_after_runtime_close"] is True
    assert rm_report["session_closed"] is True
    assert dm_report["runtime_closed"] is True
    assert dm_report["node_closed"] is True
    assert dm_report["session_open_after_runtime_close"] is True
    assert dm_report["transport_closed"] is True
    assert dm_report["discovery_closed"] is True
    assert dm_report["active_sessions_after_close"] == 0
    assert inspection_start["action_uid"] == "inspection/execute"
    assert inspection_start["role"] == "inspection_server"
    assert dm_report["active_operations_before_close"] == {
        "UAV-001": 0,
        "UAV-002": 0,
    }


def _assert_feedback(
    record: dict[str, object],
    *,
    frame_id: str,
    expected_xs: tuple[float, float],
) -> None:
    feedback = _list_of_mappings(record["feedback"], label="inspection feedback")
    assert feedback
    stages: list[int] = []
    for item in feedback:
        stage = int(cast(int, item["completed_legs"]))
        remaining = float(cast(float, item["remaining_distance_m"]))
        target = _mapping(item["active_target"], label="feedback target")
        assert stage in (0, 1)
        assert math.isfinite(remaining)
        assert remaining >= 0.0
        assert target["branch"] == "local"
        assert target["frame_id"] == frame_id
        assert float(cast(float, target["x"])) in expected_xs
        stages.append(stage)
    assert stages == sorted(stages)
    assert any(
        int(cast(int, item["completed_legs"])) == stage
        and float(cast(float, item["remaining_distance_m"])) > 0.0
        for stage in (0, 1)
        for item in feedback
    )


def _assert_result(
    record: dict[str, object],
    *,
    completed: bool,
    completed_legs: int,
    final_x: float | None,
    error_reason: str,
) -> None:
    result = _mapping(record["result"], label="inspection result")
    assert result["completed"] is completed
    assert result["completed_legs"] == completed_legs
    assert result["error_reason"] == error_reason
    final_position = _mapping(result["final_position"], label="final position")
    if final_x is None:
        assert final_position == {"branch": "unset"}
    else:
        assert final_position["branch"] == "local"
        assert final_position["frame_id"] in {"map1", "map2"}
        assert math.isclose(
            float(cast(float, final_position["x"])),
            final_x,
            abs_tol=1e-9,
        )
        assert math.isclose(
            float(cast(float, final_position["y"])),
            5.0 if final_position["frame_id"] == "map2" else 10.0,
            abs_tol=1e-9,
        )


def _event_sequence(
    events: list[dict[str, object]],
    *,
    operation: str,
    claim_id: str,
) -> int:
    matches = [
        int(cast(int, event["sequence"]))
        for event in events
        if event.get("operation") == operation and event.get("claim_id") == claim_id
    ]
    if len(matches) != 1:
        raise AssertionError(
            f"expected one {operation} event for claim {claim_id}, found {len(matches)}"
        )
    return matches[0]


@pytest.mark.filterwarnings("ignore:record_property is incompatible with junit_family 'xunit2'")
def test_inspection_two_leg_concurrency_conflict_and_atomic_path(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
    record_property: Callable[[str, object], None],
) -> None:
    """A2-1-16/17: real processes prove two legs, isolation, cancel, conflict, and claims."""
    rm_report, dm_report, inspection_start, client_report = run_inspection_process_acceptance(
        endpoint=isolated_router.endpoint,
        tmp_path=tmp_path,
    )
    _assert_process_cleanup(
        rm_report=rm_report,
        dm_report=dm_report,
        inspection_start=inspection_start,
        client_report=client_report,
    )

    happy = _mapping(client_report["happy"], label="happy root")
    assert happy["task_id"] == "inspection-happy"
    assert happy["status"] == "SUCCEEDED"
    assert happy["reason"] == ""
    assert happy["stop_reason"] is None
    _assert_result(
        happy,
        completed=True,
        completed_legs=2,
        final_x=10.5,
        error_reason="",
    )
    _assert_feedback(happy, frame_id="map2", expected_xs=(10.25, 10.5))

    concurrent = _mapping(client_report["concurrent"], label="concurrent roots")
    root_a = _mapping(concurrent["a"], label="concurrent root A")
    root_b = _mapping(concurrent["b"], label="concurrent root B")
    assert root_a["goal_id"] != root_b["goal_id"]
    assert root_a["task_id"] == "t1-inspection-a"
    assert root_b["task_id"] == "inspection-task-b"
    assert root_a["status"] == "CANCELED"
    assert root_a["reason"] == "USER_CANCEL"
    assert root_a["stop_reason"] == "USER_CANCEL"
    _assert_result(
        root_a,
        completed=False,
        completed_legs=0,
        final_x=None,
        error_reason="CANCELED",
    )
    assert root_b["status"] == "SUCCEEDED"
    assert root_b["reason"] == ""
    assert root_b["stop_reason"] is None
    _assert_result(
        root_b,
        completed=True,
        completed_legs=2,
        final_x=10.75,
        error_reason="",
    )
    _assert_feedback(root_b, frame_id="map1", expected_xs=(10.35, 10.75))
    assert concurrent["steps"] == [
        "a-entered-gated-child",
        "b-entered-first-leg",
        "a-cancel-accepted-while-b-running",
        "b-completed-while-a-cleanup-waited",
        "a-released-and-canceled",
    ]

    conflict = _mapping(client_report["conflict"], label="conflict and atomic")
    inspection_conflict = _mapping(conflict["conflict"], label="conflict inspection root")
    atomic = _mapping(conflict["atomic"], label="ordinary atomic task")
    assert inspection_conflict["status"] == "ABORTED"
    assert inspection_conflict["reason"] == "EXECUTION_ERROR"
    _assert_result(
        inspection_conflict,
        completed=False,
        completed_legs=0,
        final_x=None,
        error_reason="NAVIGATION_FAILED",
    )
    assert atomic["status"] == "SUCCEEDED"
    assert atomic["reason"] == ""
    atomic_result = _mapping(atomic["result"], label="atomic result")
    atomic_position = _mapping(atomic_result["final_position"], label="atomic final position")
    assert atomic_position["frame_id"] == "map2"
    assert math.isclose(float(cast(float, atomic_position["x"])), 10.05, abs_tol=1e-9)
    assert conflict["steps"] == [
        "ordinary-atomic-claimed-device",
        "inspection-conflict-aborted-without-dispatch",
        "ordinary-atomic-completed-after-release",
    ]

    commands = _list_of_mappings(dm_report["commands"], label="navigation commands")
    by_task: dict[str, list[dict[str, object]]] = {}
    for command in commands:
        by_task.setdefault(str(command["task_id"]), []).append(command)
    assert set(by_task) == {
        "inspection-happy",
        "t1-inspection-a",
        "inspection-task-b",
        "t1-inspection-atomic",
    }
    assert len(commands) == 6
    assert len({str(command["goal_id"]) for command in commands}) == 6
    assert len(by_task["inspection-happy"]) == 2
    assert len(by_task["inspection-task-b"]) == 2
    assert len(by_task["t1-inspection-a"]) == 1
    assert len(by_task["t1-inspection-atomic"]) == 1
    assert all(command["device_id"] == "UAV-001" for command in by_task["inspection-happy"])
    assert all(command["device_id"] == "UAV-002" for command in by_task["inspection-task-b"])
    assert all(
        command["status"] == "SUCCEEDED"
        for task_id in ("inspection-happy", "inspection-task-b", "t1-inspection-atomic")
        for command in by_task[task_id]
    )
    assert by_task["t1-inspection-a"][0]["status"] == "CANCELED"
    assert by_task["t1-inspection-a"][0]["reason"] == "USER_CANCEL"

    events = _list_of_mappings(rm_report["events"], label="resource events")
    assert rm_report["active"] == []
    for command in commands:
        claim_id = str(command["claim_id"])
        assert _event_sequence(events, operation="acquire", claim_id=claim_id) < (
            _event_sequence(events, operation="release", claim_id=claim_id)
        )
        acquire = next(
            event
            for event in events
            if event.get("claim_id") == claim_id and event.get("operation") == "acquire"
        )
        release = next(
            event
            for event in events
            if event.get("claim_id") == claim_id and event.get("operation") == "release"
        )
        assert acquire["status"] == "GRANTED"
        assert release["status"] == "RELEASED"

    conflict_events = [
        event
        for event in events
        if event.get("task_id") == "inspection-conflict" and event.get("operation") == "acquire"
    ]
    assert len(conflict_events) == 1
    assert conflict_events[0]["status"] == "BUSY"
    recent_busy = {
        str(row["claim_id"])
        for row in _list_of_mappings(rm_report["recent"], label="recent decisions")
        if row["decision"] == "BUSY"
    }
    assert str(conflict_events[0]["claim_id"]) in recent_busy

    summary = {
        "commands": commands,
        "concurrent": concurrent,
        "conflict": conflict,
        "happy": happy,
        "pids": {
            "client": client_report["pid"],
            "device_manager": dm_report["pid"],
            "inspection_server": inspection_start["pid"],
            "resource_manager": rm_report["pid"],
        },
        "versions": client_report["versions"],
    }
    rendered = json.dumps(summary, sort_keys=True, separators=(",", ":"))
    assert_sanitized(rendered)
    record_property("run_record_json", rendered)
