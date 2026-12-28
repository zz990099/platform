"""A4-03 cross-process Acquire reply loss through the production Device Manager."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from tests.support.device_actions_process import run_three_processes
from tests.support.observability import assert_sanitized
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.fault


def _mapping(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise AssertionError(f"{label} must be a JSON object")
    return cast(dict[str, object], value)


def _list_of_mappings(value: object, *, label: str) -> list[dict[str, object]]:
    if not isinstance(value, list):
        raise AssertionError(f"{label} must be a JSON list")
    return [_mapping(item, label=label) for item in cast(list[object], value)]


@pytest.mark.filterwarnings("ignore:record_property is incompatible with junit_family 'xunit2'")
def test_a403_cross_process_acquire_reply_loss_withdraws_once(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
    record_property: Callable[[str, object], None],
) -> None:
    """A4-03: a lost Acquire reply returns CLAIM_UNKNOWN, Withdraws once, and never enqueues."""
    rm_report, dm_report, client_report = run_three_processes(
        endpoint=isolated_router.endpoint,
        tmp_path=tmp_path,
        scenario="a4_03_fault",
        drop_acquire_task="fault-acquire",
    )

    assert rm_report["runtime_closed"] is True
    assert rm_report["session_open_after_runtime_close"] is True
    assert rm_report["session_closed"] is True
    assert dm_report["runtime_closed"] is True
    assert dm_report["node_closed"] is True
    assert dm_report["session_open_after_runtime_close"] is True
    assert dm_report["transport_closed"] is True
    assert dm_report["discovery_closed"] is True
    assert dm_report["active_sessions_after_close"] == 0
    assert dm_report["active_operations_before_close"] == {
        "UAV-001": 0,
        "UAV-002": 0,
    }

    rm_pid = int(cast(int, rm_report["pid"]))
    dm_pid = int(cast(int, dm_report["pid"]))
    client_pid = int(cast(int, client_report["pid"]))
    assert len({rm_pid, dm_pid, client_pid}) == 3

    fault = _mapping(client_report["a4_03_fault"], label="a4_03_fault")
    goals = _list_of_mappings(fault["goals"], label="fault goals")
    assert len(goals) == 1
    goal = goals[0]
    assert goal["task_id"] == "fault-acquire"
    assert goal["device_id"] == "UAV-001"
    assert goal["status"] == "ABORTED"
    assert goal["reason"] == "CLAIM_UNKNOWN"
    assert goal["claim_id"] == goal["goal_id"]
    assert fault["final_occupancy"] == {"status": "FREE"}
    assert fault["claim_status"] == "CLOSED"
    assert dm_report["commands"] == []

    assert rm_report["active"] == []
    events = _list_of_mappings(rm_report["events"], label="resource events")
    claim_id = str(goal["claim_id"])
    claim_events = [event for event in events if event.get("claim_id") == claim_id]
    acquires = [event for event in claim_events if event["operation"] == "acquire"]
    withdraws = [event for event in claim_events if event["operation"] == "withdraw"]
    releases = [event for event in claim_events if event["operation"] == "release"]
    get_claims = [event for event in claim_events if event["operation"] == "get_claim"]
    assert len(acquires) == 1
    assert acquires[0]["status"] == "GRANTED"
    assert acquires[0]["dropped_reply"] is True
    assert len(withdraws) == 1
    assert withdraws[0]["status"] == "CLOSED"
    assert releases == []
    assert len(get_claims) == 1
    assert get_claims[0]["status"] == "CLOSED"
    assert int(cast(int, acquires[0]["sequence"])) < int(cast(int, withdraws[0]["sequence"]))
    assert int(cast(int, withdraws[0]["sequence"])) < int(cast(int, get_claims[0]["sequence"]))

    recent = _list_of_mappings(rm_report["recent"], label="recent decisions")
    matching_recent = [row for row in recent if row["claim_id"] == claim_id]
    assert len(matching_recent) == 1
    assert matching_recent[0]["decision"] == "WITHDRAWN"

    summary = {
        "scenario": "a4_03_fault",
        "pids": {
            "client": client_pid,
            "device_manager": dm_pid,
            "resource_manager": rm_pid,
        },
        "goal": goal,
        "claim_events": claim_events,
        "command_count": len(_list_of_mappings(dm_report["commands"], label="commands")),
        "final_active": rm_report["active"],
        "versions": client_report["versions"],
    }
    rendered = json.dumps(summary, sort_keys=True, separators=(",", ":"))
    assert_sanitized(rendered)
    record_property("run_record_json", rendered)
