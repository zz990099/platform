"""P5-06 real four-process Task Control acceptance tests."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from tests.support.observability import assert_sanitized
from tests.support.router import RouterEndpoint
from tests.support.task_control_process import run_four_processes

pytestmark = pytest.mark.integration


def _mapping(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise AssertionError(f"{label} must be a JSON object")
    return cast(dict[str, object], value)


def _list_of_mappings(value: object, *, label: str) -> list[dict[str, object]]:
    if not isinstance(value, list):
        raise AssertionError(f"{label} must be a JSON list")
    return [_mapping(item, label=label) for item in cast(list[object], value)]


def _commands_by_task(report: dict[str, object]) -> dict[str, dict[str, object]]:
    commands = _list_of_mappings(report.get("commands"), label="commands")
    result = {str(command["task_id"]): command for command in commands}
    if len(result) != len(commands):
        raise AssertionError("Device Manager commands contain duplicate task ids")
    return result


def _assert_common_cleanup(
    *,
    rm_report: dict[str, object],
    dm_report: dict[str, object],
    tc_report: dict[str, object],
    probe_report: dict[str, object],
) -> None:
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
    assert dm_report["transport_closed"] is True
    assert dm_report["discovery_closed"] is True
    assert dm_report["active_sessions_after_close"] == 0
    assert tc_report["runtime_closed"] is True
    assert tc_report["node_closed"] is True
    assert tc_report["session_closed"] is True
    assert tc_report["active_task_count"] == 0
    assert tc_report["background_task_count"] == 0
    assert tc_report["action_client_uids"] == ["navigation/navigate"]


@pytest.mark.filterwarnings("ignore:record_property is incompatible with junit_family 'xunit2'")
def test_p506_real_multiprocess_move_control_and_shutdown(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
    record_property: Callable[[str, object], None],
) -> None:
    """A5-01..A5-05, A5-11, A5-12 run through four real application processes."""
    rm_report, dm_report, tc_report, probe_report = run_four_processes(
        endpoint=isolated_router.endpoint,
        tmp_path=tmp_path,
        scenario="main",
    )
    _assert_common_cleanup(
        rm_report=rm_report,
        dm_report=dm_report,
        tc_report=tc_report,
        probe_report=probe_report,
    )
    assert rm_report["active"] == []
    assert dm_report["pending_claims_before_close"] == []

    cases = _mapping(probe_report["cases"], label="cases")
    assert set(cases) == {"A5-01", "A5-02", "A5-03", "A5-04", "A5-05", "A5-11", "A5-12"}
    a501 = _mapping(cases["A5-01"], label="A5-01")
    a502 = _mapping(cases["A5-02"], label="A5-02")
    a503 = _mapping(cases["A5-03"], label="A5-03")
    a504 = _mapping(cases["A5-04"], label="A5-04")
    a505 = _mapping(cases["A5-05"], label="A5-05")
    a511 = _mapping(cases["A5-11"], label="A5-11")
    a512 = _mapping(cases["A5-12"], label="A5-12")
    assert a501["status"] == "SUCCEEDED"
    a501_result = _mapping(a501["result"], label="A5-01 result")
    assert a501_result["has_result"] is True
    assert a501_result["has_feedback"] is True
    assert a501_result["result_type"] == "command_platform.devices.v1.NavigateResult"
    assert a502["status"] == "SUCCEEDED"
    rejections = _mapping(a503["rejections"], label="A5-03 rejections")
    assert _mapping(rejections["changed_params"], label="changed params")["reason"] == (
        "REQUEST_CONFLICT"
    )
    assert _mapping(rejections["changed_type"], label="changed type")["reason"] == (
        "REQUEST_CONFLICT"
    )
    assert _mapping(rejections["missing_params"], label="missing params")["reason"] == (
        "INVALID_TASK_PARAMS"
    )
    assert _mapping(rejections["wrong_any"], label="wrong Any")["reason"] == ("INVALID_TASK_PARAMS")
    assert _mapping(rejections["missing_target"], label="missing target")["reason"] == (
        "INVALID_TASK_PARAMS"
    )
    assert _mapping(rejections["unknown_type"], label="unknown type")["reason"] == (
        "UNKNOWN_TASK_TYPE"
    )
    assert a503["params_unchanged"] is True
    assert a504["t2_status"] == "FAILED"
    assert a504["t2_reason"] == "DEVICE_BUSY"
    assert a504["t3_status"] == "SUCCEEDED"
    assert a504["t1_status"] == "SUCCEEDED"
    assert a505["accepted_status"] == "CANCELED"
    assert a505["rejected_status"] == "FAILED"
    assert a505["rejected_reason"] == "REJECTED"
    assert _mapping(a511["server_closing"], label="server closing")["reason"] == "SERVER_CLOSING"
    assert a511["status_before_cancel"] == "PENDING"
    assert a511["status_after_cancel"] == "CANCELING"
    assert a512["status"] == "SUCCEEDED"

    commands = _commands_by_task(dm_report)
    assert str(a501["task_id"]) in commands
    assert str(a502["task_id"]) in commands
    assert str(a504["t1_id"]) in commands
    assert str(a504["t3_id"]) in commands
    assert str(a504["t2_id"]) not in commands
    assert str(a505["accepted_task_id"]) in commands
    assert str(a505["rejected_task_id"]) not in commands
    assert str(a512["task_id"]) in commands
    assert commands[str(a502["task_id"])]["status"] == "SUCCEEDED"
    assert commands[str(a505["accepted_task_id"])]["status"] == "CANCELED"

    send_calls = _mapping(tc_report["send_calls"], label="send calls")
    assert send_calls[str(a501["task_id"])] == 1
    assert send_calls[str(a502["task_id"])] == 1
    assert send_calls[str(a504["t1_id"])] == 1
    assert send_calls[str(a504["t2_id"])] == 1
    assert send_calls[str(a504["t3_id"])] == 1
    assert send_calls[str(a505["accepted_task_id"])] == 1
    assert send_calls[str(a505["rejected_task_id"])] == 1
    assert send_calls[str(a511["task_id"])] == 1
    assert send_calls[str(a512["task_id"])] == 1
    cancel_calls = _mapping(tc_report["cancel_calls"], label="cancel calls")
    assert cancel_calls.get(str(a505["accepted_task_id"])) == 1
    assert str(a505["rejected_task_id"]) not in cancel_calls
    assert cancel_calls.get(str(a511["task_id"])) == 1
    final_tasks = {
        str(task["task_id"]): task
        for task in _list_of_mappings(tc_report["final_tasks"], label="final tasks")
    }
    assert final_tasks[str(a511["task_id"])]["status"] == "CANCELED"

    summary = {
        "scenario": "p5-06-main",
        "pids": {
            "resource_manager": rm_report["pid"],
            "device_manager": dm_report["pid"],
            "task_control": tc_report["pid"],
            "probe": probe_report["pid"],
        },
        "cases": cases,
        "steps": probe_report["steps"],
        "live_events": probe_report["events"],
        "device_commands": dm_report["commands"],
        "resource_events": rm_report["events"],
        "task_snapshots": tc_report["snapshots"],
        "versions": probe_report["versions"],
    }
    rendered = json.dumps(summary, sort_keys=True, separators=(",", ":"))
    assert_sanitized(rendered)
    record_property("run_record_json", rendered)


@pytest.mark.filterwarnings("ignore:record_property is incompatible with junit_family 'xunit2'")
def test_p506_capacity_retention_and_index_cleanup(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
    record_property: Callable[[str, object], None],
) -> None:
    """A5-10: capacity counts retained records, active tasks survive, expiry clears both indexes."""
    rm_report, dm_report, tc_report, probe_report = run_four_processes(
        endpoint=isolated_router.endpoint,
        tmp_path=tmp_path,
        scenario="capacity",
    )
    _assert_common_cleanup(
        rm_report=rm_report,
        dm_report=dm_report,
        tc_report=tc_report,
        probe_report=probe_report,
    )
    assert rm_report["active"] == []
    cases = _mapping(probe_report["cases"], label="cases")
    a510 = _mapping(cases["A5-10"], label="A5-10")
    assert _mapping(a510["busy_first"], label="busy first")["reason"] == "BUSY"
    assert _mapping(a510["busy_retained"], label="busy retained")["reason"] == "BUSY"
    assert _mapping(a510["expired_a"], label="expired A")["reason"] == "TASK_NOT_FOUND"
    assert _mapping(a510["expired_b"], label="expired B")["reason"] == "TASK_NOT_FOUND"
    assert _mapping(a510["clock_ack_1"], label="clock ack 1")["value"] == 1100.0
    assert _mapping(a510["clock_ack_2"], label="clock ack 2")["value"] == 1200.0
    assert a510["reused_request_new_task_id"] != a510["task_a_id"]
    assert a510["reused_status"] == "SUCCEEDED"
    assert tc_report["clock_value"] == 1200.0
    final_tasks = _list_of_mappings(tc_report["final_tasks"], label="final tasks")
    assert len(final_tasks) == 1
    assert final_tasks[0]["task_id"] == a510["reused_request_new_task_id"]
    assert final_tasks[0]["status"] == "SUCCEEDED"

    summary = {
        "scenario": "p5-06-capacity",
        "cases": cases,
        "steps": probe_report["steps"],
        "resource_events": rm_report["events"],
        "task_snapshots": tc_report["snapshots"],
        "versions": probe_report["versions"],
    }
    rendered = json.dumps(summary, sort_keys=True, separators=(",", ":"))
    assert_sanitized(rendered)
    record_property("run_record_json", rendered)
