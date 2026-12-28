"""P5-06 Task Control fault-injection and retention tests."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from tests.support.observability import assert_sanitized
from tests.support.router import RouterEndpoint
from tests.support.task_control_process import run_four_processes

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
def test_p506_submission_wait_cancel_and_event_faults(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
    record_property: Callable[[str, object], None],
) -> None:
    """A5-06..A5-09: cancellation races, submission unknown, explicit refresh, and event loss."""
    rm_report, dm_report, tc_report, probe_report = run_four_processes(
        endpoint=isolated_router.endpoint,
        tmp_path=tmp_path,
        scenario="faults",
    )
    pids = {
        int(cast(int, rm_report["pid"])),
        int(cast(int, dm_report["pid"])),
        int(cast(int, tc_report["pid"])),
        int(cast(int, probe_report["pid"])),
    }
    assert len(pids) == 4
    assert rm_report["runtime_closed"] is True
    assert rm_report["session_closed"] is True
    assert dm_report["runtime_closed"] is True
    assert dm_report["node_closed"] is True
    assert dm_report["session_open_after_runtime_close"] is True
    assert tc_report["runtime_closed"] is True
    assert tc_report["node_closed"] is True
    assert tc_report["session_closed"] is True
    assert tc_report["active_task_count"] == 0
    assert tc_report["background_task_count"] == 0
    assert tc_report["action_client_uids"] == ["navigation/navigate"]

    cases = _mapping(probe_report["cases"], label="cases")
    assert set(cases) == {"A5-06", "A5-07", "A5-08", "A5-09"}
    a506 = _mapping(cases["A5-06"], label="A5-06")
    a507 = _mapping(cases["A5-07"], label="A5-07")
    a508 = _mapping(cases["A5-08"], label="A5-08")
    a509 = _mapping(cases["A5-09"], label="A5-09")
    assert a506["stop_gate_status"] == "CANCELED"
    assert a506["late_cancel_status"] == "SUCCEEDED"
    assert _mapping(a506["late_cancel_reply"], label="late cancel reply")["decision"] == "DENIED"
    stop_unknown = _mapping(a506["stop_unknown"], label="stop unknown")
    assert stop_unknown["status"] == "FAILED"
    assert stop_unknown["reason"] == "EXECUTION_ERROR"
    assert (
        _mapping(a506["unknown_expired_after_retention"], label="unknown expired")["reason"]
        == "TASK_NOT_FOUND"
    )
    assert (
        _mapping(
            a506["stop_unknown_expired_after_retention"],
            label="stop unknown expired",
        )["reason"]
        == "TASK_NOT_FOUND"
    )

    assert a507["status"] == "UNKNOWN"
    assert a507["reason"] == "SUBMISSION_UNKNOWN"
    assert a507["has_finished_at"] is False
    assert a508["running_status"] == "SUCCEEDED"
    assert a508["canceling_status"] == "CANCELED"
    assert a508["canceling_status_after_timeout"] == "CANCELING"
    assert a508["canceling_status_before_final_refresh"] == "CANCELING"
    assert a509["terminal_event_dropped"] is True
    snapshot_revision = int(cast(int, a509["snapshot_revision"]))
    stale_revision = int(cast(int, a509["stale_event_revision"]))
    reducer_revision = int(cast(int, a509["reducer_revision"]))
    assert snapshot_revision > stale_revision
    assert reducer_revision == snapshot_revision

    send_calls = _mapping(tc_report["send_calls"], label="send calls")
    result_calls = _mapping(tc_report["result_calls"], label="result calls")
    cancel_calls = _mapping(tc_report["cancel_calls"], label="cancel calls")
    unknown_id = str(a507["task_id"])
    stop_gate_id = str(a506["stop_gate_task_id"])
    running_id = str(a508["running_task_id"])
    canceling_id = str(a508["canceling_task_id"])
    assert send_calls[unknown_id] == 1
    assert unknown_id not in result_calls
    assert unknown_id not in cancel_calls
    assert cancel_calls[stop_gate_id] == 1
    assert result_calls[running_id] == 2
    assert result_calls[canceling_id] == 3
    dropped = _list_of_mappings(tc_report["dropped_events"], label="dropped events")
    assert any(
        event["task_id"] == a509["task_id"] and event["revision"] == a509["snapshot_revision"]
        for event in dropped
    )

    active = _list_of_mappings(rm_report["active"], label="active resources")
    assert len(active) == 1
    held = active[0]
    assert held["owner_task_id"] == stop_unknown["task_id"]
    assert held["ref_count"] == 1
    events = _list_of_mappings(rm_report["events"], label="resource events")
    stop_unknown_events = [
        event
        for event in events
        if event.get("task_id") == stop_unknown["task_id"]
        and event["operation"] in {"acquire", "release"}
    ]
    assert len(stop_unknown_events) == 1
    assert stop_unknown_events[0]["operation"] == "acquire"
    assert stop_unknown_events[0]["status"] == "GRANTED"
    unknown_events = [
        event
        for event in events
        if event.get("task_id") == unknown_id and event["operation"] in {"acquire", "release"}
    ]
    assert [event["operation"] for event in unknown_events] == ["acquire", "release"]

    pending_claims = _list_of_mappings(
        dm_report["pending_claims_before_close"],
        label="pending claims",
    )
    assert len(pending_claims) == 1
    assert pending_claims[0]["task_id"] == stop_unknown["task_id"]
    assert pending_claims[0]["reason"] == "STOP_UNCONFIRMED"
    commands = _list_of_mappings(dm_report["commands"], label="device commands")
    stop_unknown_commands = [
        command for command in commands if command["task_id"] == stop_unknown["task_id"]
    ]
    assert len(stop_unknown_commands) == 1
    failed_session_id = stop_unknown_commands[0]["failed_session_id"]
    sessions = _mapping(dm_report["session_states_before_close"], label="session states")
    uav_session = _mapping(sessions["UAV-001"], label="UAV-001 session")
    assert uav_session["connected"] is True
    assert uav_session["session_id"] != failed_session_id

    summary = {
        "scenario": "p5-06-faults",
        "cases": cases,
        "resource_events": events,
        "device_commands": commands,
        "pending_claims": pending_claims,
        "task_snapshots": tc_report["snapshots"],
        "dropped_events": dropped,
        "versions": probe_report["versions"],
    }
    rendered = json.dumps(summary, sort_keys=True, separators=(",", ":"))
    assert_sanitized(rendered)
    record_property("run_record_json", rendered)
