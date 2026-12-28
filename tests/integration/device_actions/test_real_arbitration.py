"""A4-09 and A4-10 multi-process real-arbitration acceptance."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from tests.support.device_actions_process import run_three_processes
from tests.support.observability import assert_sanitized
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration

NAVIGATE_UID = "navigation/navigate"
ALT_NAVIGATE_UID = "test/navigate"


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


def _goals_by_label(
    client_report: dict[str, object],
) -> tuple[dict[str, object], dict[str, dict[str, object]]]:
    a409 = _mapping(client_report.get("a4_09"), label="a4_09")
    a410 = _mapping(client_report.get("a4_10"), label="a4_10")
    goals: dict[str, dict[str, object]] = {}
    for group in (
        _list_of_mappings(a409["goals"], label="a4_09 goals"),
        _list_of_mappings(a410["goals"], label="a4_10 goals"),
    ):
        for goal in group:
            label = str(goal["label"])
            if label in goals:
                raise AssertionError(f"duplicate goal label {label!r}")
            goals[label] = goal
    return a409, goals


def _event_id(event: dict[str, object]) -> tuple[str, str]:
    return (str(event["operation"]), str(event.get("claim_id", "")))


def _sequence_for(
    events: list[dict[str, object]],
    *,
    operation: str,
    claim_id: str,
) -> int:
    matches = [
        int(cast(int, event["sequence"]))
        for event in events
        if _event_id(event) == (operation, claim_id)
    ]
    if len(matches) != 1:
        raise AssertionError(
            f"expected one {operation} event for claim {claim_id}, found {len(matches)}"
        )
    return matches[0]


def _assert_process_cleanup(
    *,
    rm_report: dict[str, object],
    dm_report: dict[str, object],
) -> None:
    assert rm_report["runtime_closed"] is True
    assert rm_report["session_open_after_runtime_close"] is True
    assert rm_report["session_closed"] is True
    assert dm_report["runtime_closed"] is True
    assert dm_report["node_closed"] is True
    assert dm_report["session_open_after_runtime_close"] is True
    assert dm_report["transport_closed"] is True
    assert dm_report["discovery_closed"] is True
    assert dm_report["active_sessions_after_close"] == 0


@pytest.mark.filterwarnings("ignore:record_property is incompatible with junit_family 'xunit2'")
def test_a409_a410_multiprocess_real_arbitration(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
    record_property: Callable[[str, object], None],
) -> None:
    """A4-09/A4-10: three processes exercise real claims, barriers, replay, and two devices."""
    rm_report, dm_report, client_report = run_three_processes(
        endpoint=isolated_router.endpoint,
        tmp_path=tmp_path,
        scenario="a4_09_a4_10",
    )
    _assert_process_cleanup(rm_report=rm_report, dm_report=dm_report)

    rm_pid = int(cast(int, rm_report["pid"]))
    dm_pid = int(cast(int, dm_report["pid"]))
    client_pid = int(cast(int, client_report["pid"]))
    assert len({rm_pid, dm_pid, client_pid}) == 3

    a409, goals = _goals_by_label(client_report)
    assert set(goals) == {
        "a-same",
        "b-same",
        "c-same-busy",
        "d-same-new-owner",
        "a-cross-parent-first",
        "b-cross-parent-first",
        "c-cross-busy",
        "d-cross-new-owner",
        "a-cross-children-first",
        "b-cross-children-first",
        "a-device-a",
        "b-device-b",
    }
    goal_ids = {str(goal["goal_id"]) for goal in goals.values()}
    assert len(goal_ids) == len(goals)
    for goal in goals.values():
        assert goal["claim_id"] == goal["goal_id"]

    assert goals["a-same"]["endpoint"] == NAVIGATE_UID
    assert goals["b-same"]["endpoint"] == NAVIGATE_UID
    assert goals["a-same"]["status"] == "CANCELED"
    assert goals["a-same"]["reason"] == "USER_CANCEL"
    assert goals["b-same"]["status"] == "SUCCEEDED"
    assert goals["c-same-busy"]["status"] == "ABORTED"
    assert goals["c-same-busy"]["reason"] == "DEVICE_BUSY"
    assert goals["d-same-new-owner"]["status"] == "SUCCEEDED"
    assert goals["a-cross-parent-first"]["endpoint"] == NAVIGATE_UID
    assert goals["b-cross-parent-first"]["endpoint"] == ALT_NAVIGATE_UID
    assert goals["a-cross-parent-first"]["status"] == "CANCELED"
    assert goals["b-cross-parent-first"]["status"] == "SUCCEEDED"
    assert goals["c-cross-busy"]["status"] == "ABORTED"
    assert goals["c-cross-busy"]["reason"] == "DEVICE_BUSY"
    assert goals["d-cross-new-owner"]["status"] == "SUCCEEDED"
    assert goals["a-cross-children-first"]["status"] == "CANCELED"
    assert goals["b-cross-children-first"]["status"] == "SUCCEEDED"
    assert goals["a-device-a"]["device_id"] == "UAV-001"
    assert goals["b-device-b"]["device_id"] == "UAV-002"
    assert goals["a-device-a"]["status"] == "SUCCEEDED"
    assert goals["b-device-b"]["status"] == "SUCCEEDED"

    assert a409["ref_counts"] == [
        1,
        2,
        2,
        1,
        0,
        1,
        3,
        2,
        1,
        0,
        1,
        3,
        2,
        1,
        0,
    ]
    assert a409["steps"] == [
        "a4-09-same-cancel-a-kept-b",
        "a4-09-same-replayed-c",
        "a4-09-same-new-owner-succeeded",
        "a4-09-cross-parent-first-complete",
        "a4-09-cross-children-first-complete",
    ]
    assert a409["same_endpoint_replay"] == {
        "submit_decision": "ACCEPTED",
        "submit_reason": "DUPLICATE",
        "result_status": "ABORTED",
        "result_reason": "DEVICE_BUSY",
    }
    assert a409["cross_endpoint_replay"] == {
        "submit_decision": "ACCEPTED",
        "submit_reason": "DUPLICATE",
        "result_status": "ABORTED",
        "result_reason": "DEVICE_BUSY",
    }
    parents = _list_of_mappings(a409["parents"], label="parents")
    assert [parent["label"] for parent in parents] == ["parent-one", "parent-two"]
    assert len({str(parent["claim_id"]) for parent in parents}) == 2

    a410 = _mapping(client_report["a4_10"], label="a4_10")
    assert a410["steps"] == [
        "a4-10-a-held",
        "a4-10-b-completed-while-a-held",
        "a4-10-a-completed",
    ]

    commands = _list_of_mappings(dm_report["commands"], label="commands")
    assert len(commands) == 10
    commands_by_goal = {str(command["goal_id"]): command for command in commands}
    assert len(commands_by_goal) == 10
    assert str(goals["c-same-busy"]["goal_id"]) not in commands_by_goal
    assert str(goals["c-cross-busy"]["goal_id"]) not in commands_by_goal
    for goal in goals.values():
        goal_id = str(goal["goal_id"])
        if goal["label"] in {"c-same-busy", "c-cross-busy"}:
            continue
        command = commands_by_goal[goal_id]
        assert command["claim_id"] == goal_id
        assert command["task_id"] == goal["task_id"]
        assert command["device_id"] == goal["device_id"]
        assert command["status"] == goal["status"]
        assert command["reason"] == goal["reason"]
        assert "exception_type" not in command
    assert dm_report["active_operations_before_close"] == {
        "UAV-001": 0,
        "UAV-002": 0,
    }

    events = _list_of_mappings(rm_report["events"], label="resource events")
    assert rm_report["active"] == []
    for command in commands:
        claim_id = str(command["claim_id"])
        acquires = [
            event
            for event in events
            if event["operation"] == "acquire" and event["claim_id"] == claim_id
        ]
        releases = [
            event
            for event in events
            if event["operation"] == "release" and event["claim_id"] == claim_id
        ]
        assert len(acquires) == 1
        assert acquires[0]["status"] == "GRANTED"
        assert len(releases) == 1
        assert releases[0]["status"] == "RELEASED"
        assert _sequence_for(events, operation="acquire", claim_id=claim_id) < _sequence_for(
            events,
            operation="release",
            claim_id=claim_id,
        )

    conflict_claims = [
        str(goals["c-same-busy"]["claim_id"]),
        str(goals["c-cross-busy"]["claim_id"]),
    ]
    for claim_id in conflict_claims:
        conflict_events = [
            event
            for event in events
            if event.get("claim_id") == claim_id and event["operation"] != "get_claim"
        ]
        assert len(conflict_events) == 1
        assert conflict_events[0]["operation"] == "acquire"
        assert conflict_events[0]["status"] == "BUSY"
    recent_busy = {
        str(row["claim_id"])
        for row in _list_of_mappings(rm_report["recent"], label="recent decisions")
        if row["decision"] == "BUSY"
    }
    assert set(conflict_claims) <= recent_busy

    # Same-endpoint round: A/B acquired before C BUSY, A released before B.
    same_a = str(goals["a-same"]["claim_id"])
    same_b = str(goals["b-same"]["claim_id"])
    same_c = str(goals["c-same-busy"]["claim_id"])
    same_a_acq = _sequence_for(events, operation="acquire", claim_id=same_a)
    same_b_acq = _sequence_for(events, operation="acquire", claim_id=same_b)
    same_c_acq = _sequence_for(events, operation="acquire", claim_id=same_c)
    same_a_rel = _sequence_for(events, operation="release", claim_id=same_a)
    same_b_rel = _sequence_for(events, operation="release", claim_id=same_b)
    assert same_a_acq < same_c_acq < same_a_rel < same_b_rel
    assert same_b_acq < same_c_acq

    # Parent-first cross-endpoint round.
    parent_one = str(parents[0]["claim_id"])
    cross_a = str(goals["a-cross-parent-first"]["claim_id"])
    cross_b = str(goals["b-cross-parent-first"]["claim_id"])
    cross_c = str(goals["c-cross-busy"]["claim_id"])
    cross_a_acq = _sequence_for(events, operation="acquire", claim_id=cross_a)
    cross_b_acq = _sequence_for(events, operation="acquire", claim_id=cross_b)
    cross_c_acq = _sequence_for(events, operation="acquire", claim_id=cross_c)
    cross_a_rel = _sequence_for(events, operation="release", claim_id=cross_a)
    cross_b_rel = _sequence_for(events, operation="release", claim_id=cross_b)
    parent_one_rel = _sequence_for(events, operation="release", claim_id=parent_one)
    assert max(cross_a_acq, cross_b_acq) < parent_one_rel < cross_c_acq
    assert cross_c_acq < cross_a_rel < cross_b_rel

    # Children-first cross-endpoint round.
    parent_two = str(parents[1]["claim_id"])
    child_a = str(goals["a-cross-children-first"]["claim_id"])
    child_b = str(goals["b-cross-children-first"]["claim_id"])
    child_a_acq = _sequence_for(events, operation="acquire", claim_id=child_a)
    child_b_acq = _sequence_for(events, operation="acquire", claim_id=child_b)
    child_a_rel = _sequence_for(events, operation="release", claim_id=child_a)
    child_b_rel = _sequence_for(events, operation="release", claim_id=child_b)
    parent_two_rel = _sequence_for(events, operation="release", claim_id=parent_two)
    assert max(child_a_acq, child_b_acq) < child_a_rel < child_b_rel < parent_two_rel

    # A4-10: B acquired and released on the second device before A released the first.
    device_a = str(goals["a-device-a"]["claim_id"])
    device_b = str(goals["b-device-b"]["claim_id"])
    device_a_acq = _sequence_for(events, operation="acquire", claim_id=device_a)
    device_a_rel = _sequence_for(events, operation="release", claim_id=device_a)
    device_b_acq = _sequence_for(events, operation="acquire", claim_id=device_b)
    device_b_rel = _sequence_for(events, operation="release", claim_id=device_b)
    assert device_a_acq < device_b_acq < device_b_rel < device_a_rel

    summary = {
        "scenario": "a4_09_a4_10",
        "pids": {
            "client": client_pid,
            "device_manager": dm_pid,
            "resource_manager": rm_pid,
        },
        "goals": list(goals.values()),
        "parents": parents,
        "ref_counts": a409["ref_counts"],
        "command_count": len(commands),
        "resource_events": events,
        "final_active": rm_report["active"],
        "conflict_replays": {
            "same_endpoint": a409["same_endpoint_replay"],
            "cross_endpoint": a409["cross_endpoint_replay"],
        },
        "versions": client_report["versions"],
    }
    rendered = json.dumps(summary, sort_keys=True, separators=(",", ":"))
    assert_sanitized(rendered)
    record_property("run_record_json", rendered)
