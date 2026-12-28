"""P6-09 exact fault injection over real three-device services and Gateway."""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import pytest

from tests.support.phase6_site import start_phase6_site
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.fault


def _read_json(path: Path) -> dict[str, object]:
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return cast(dict[str, object], raw)


def _mapping(value: object, *, label: str) -> dict[str, object]:
    assert isinstance(value, dict), f"{label} must be a JSON object"
    return cast(dict[str, object], value)


def _dict_items(report: dict[str, object], key: str) -> list[dict[str, object]]:
    raw = report.get(key)
    assert isinstance(raw, list), f"{key} must be a list"
    items = cast(list[object], raw)
    assert all(isinstance(item, dict) for item in items)
    return [cast(dict[str, object], item) for item in items]


def _require_report(value: dict[str, object] | None, label: str) -> dict[str, object]:
    assert value is not None, f"{label} report was not written"
    return value


def _events_for_task(
    resource_report: dict[str, object],
    *,
    task_id: str,
    operation: str,
) -> list[dict[str, object]]:
    return [
        event
        for event in _dict_items(resource_report, "events")
        if event.get("task_id") == task_id and event.get("operation") == operation
    ]


def _commands_by_task(device_report: dict[str, object]) -> dict[str, dict[str, object]]:
    return {
        cast(str, command["task_id"]): command for command in _dict_items(device_report, "commands")
    }


@pytest.mark.asyncio
async def test_p609_reply_truncation_stop_unconfirmed_and_post_auth_frame_change(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
    built_web: Path,
) -> None:
    """P6-09 W04/W07/W10: exact claims, zero duplicate enqueue, and independent release."""
    assert built_web.is_file()
    e2e_path = tmp_path / "normal-faults-e2e.json"
    with start_phase6_site(
        endpoint=isolated_router.endpoint,
        tmp_path=tmp_path,
        device_faults=True,
    ) as site:
        devices = site.get_json("/api/v1/devices")
        assert len(cast(list[object], devices["devices"])) == 3
        site.run_browser_spec("e2e-real/fault-normal.spec.ts", e2e_path)

    resource_report = _require_report(site.resource_report, "resource manager")
    device_report = _require_report(site.device_report, "device manager")
    e2e = _read_json(e2e_path)
    assert e2e["scenario"] == "normal_faults"

    truncated = _mapping(e2e["truncated_http"], label="truncated_http")
    truncated_task = cast(str, truncated["task_id"])
    assert truncated["post_attempts"] == 2
    assert truncated["upstream_status"] == 202
    assert truncated["conflict_status"] == 409

    stop = _mapping(e2e["stop_unconfirmed"], label="stop_unconfirmed")
    stop_task = cast(str, stop["task_id"])
    competitor_task = cast(str, stop["competitor_task_id"])
    recovered_task = cast(str, stop["recovered_task_id"])
    confirm = _mapping(stop["confirm_result"], label="confirm_result")
    pending_before = [
        _mapping(item, label="pending_before")
        for item in cast(list[object], confirm["pending_before"])
    ]
    assert any(
        item["task_id"] == stop_task and item["reason"] == "STOP_UNCONFIRMED"
        for item in pending_before
    )
    resolutions = [
        _mapping(item, label="resolution") for item in cast(list[object], confirm["resolutions"])
    ]
    assert any(
        item["task_id"] == stop_task and item["resolution"] == "RELEASED" for item in resolutions
    )

    post_auth = _mapping(e2e["post_auth_frame"], label="post_auth_frame")
    post_auth_task = cast(str, post_auth["task_id"])
    assert post_auth["enqueued"] is False
    assert post_auth["final_resource"] == "FREE"

    by_task = _commands_by_task(device_report)
    assert set(by_task) == {truncated_task, stop_task, recovered_task}
    assert competitor_task not in by_task
    assert post_auth_task not in by_task
    assert by_task[truncated_task]["status"] == "SUCCEEDED"
    assert by_task[stop_task]["error"] == "MockNavigationSessionError"
    assert by_task[recovered_task]["status"] == "SUCCEEDED"
    assert len(_dict_items(device_report, "commands")) == 3

    for task_id in (truncated_task, recovered_task):
        acquired = _events_for_task(resource_report, task_id=task_id, operation="acquire")
        released = _events_for_task(resource_report, task_id=task_id, operation="release")
        assert len(acquired) == 1 and acquired[0]["status"] == "GRANTED"
        assert len(released) == 1 and released[0]["status"] == "RELEASED"

    stop_acquired = _events_for_task(resource_report, task_id=stop_task, operation="acquire")
    stop_released = _events_for_task(resource_report, task_id=stop_task, operation="release")
    competitor_acquired = _events_for_task(
        resource_report,
        task_id=competitor_task,
        operation="acquire",
    )
    assert len(stop_acquired) == 1 and stop_acquired[0]["status"] == "GRANTED"
    assert len(stop_released) == 1 and stop_released[0]["status"] == "RELEASED"
    assert len(competitor_acquired) == 1 and competitor_acquired[0]["status"] == "BUSY"
    assert cast(int, competitor_acquired[0]["sequence"]) < cast(
        int,
        stop_released[0]["sequence"],
    )

    post_auth_acquired = _events_for_task(
        resource_report,
        task_id=post_auth_task,
        operation="acquire",
    )
    post_auth_released = _events_for_task(
        resource_report,
        task_id=post_auth_task,
        operation="release",
    )
    assert len(post_auth_acquired) == 1 and post_auth_acquired[0]["status"] == "GRANTED"
    assert len(post_auth_released) == 1 and post_auth_released[0]["status"] == "RELEASED"
    assert resource_report["active"] == []
    assert device_report["pending_claims_before_close"] == []


@pytest.mark.asyncio
async def test_p609_task_control_unknown_timeout_cancel_denied_and_dropped_terminal(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
    built_web: Path,
) -> None:
    """P6-09 W05/W09/W10: acceptance loss, result wait, cancel denial, and event loss."""
    assert built_web.is_file()
    e2e_path = tmp_path / "task-control-faults-e2e.json"
    with start_phase6_site(
        endpoint=isolated_router.endpoint,
        tmp_path=tmp_path,
        task_control_worker=True,
    ) as site:
        devices = site.get_json("/api/v1/devices")
        assert len(cast(list[object], devices["devices"])) == 3
        site.run_browser_spec("e2e-real/fault-task-control.spec.ts", e2e_path)

    resource_report = _require_report(site.resource_report, "resource manager")
    device_report = _require_report(site.device_report, "device manager")
    control_report = _require_report(site.task_control_report, "task control")
    e2e = _read_json(e2e_path)
    assert e2e["scenario"] == "task_control_faults"
    tasks = _mapping(e2e["tasks"], label="tasks")
    unknown_task = cast(str, tasks["submit_unknown"])
    timeout_task = cast(str, tasks["result_timeout"])
    cancel_task = cast(str, tasks["cancel_denied"])
    dropped_task = cast(str, tasks["dropped_terminal"])

    send_calls = _mapping(control_report["send_calls"], label="send_calls")
    result_calls = _mapping(control_report["result_calls"], label="result_calls")
    cancel_calls = _mapping(control_report["cancel_calls"], label="cancel_calls")
    for task_id in (unknown_task, timeout_task, cancel_task, dropped_task):
        assert send_calls[task_id] == 1
    assert unknown_task not in result_calls
    assert unknown_task not in cancel_calls
    assert result_calls[timeout_task] == 2
    assert cancel_task not in result_calls or result_calls[cancel_task] == 1
    assert cancel_calls[cancel_task] == 2
    assert result_calls[dropped_task] == 1
    assert e2e["refresh_result_posts"] == 2

    cancel_replies = _dict_items(control_report, "cancel_replies")
    denied = [item for item in cancel_replies if item["task_id"] == cancel_task]
    assert [item["decision"] for item in denied] == ["DENIED", "ACCEPTED"]

    dropped_events = _dict_items(control_report, "dropped_events")
    assert any(item["task_id"] == dropped_task for item in dropped_events)
    assert control_report["active_task_count"] == 0
    assert control_report["background_task_count"] == 0

    by_task = _commands_by_task(device_report)
    assert set(by_task) == {unknown_task, timeout_task, cancel_task, dropped_task}
    assert by_task[unknown_task]["status"] == "SUCCEEDED"
    assert by_task[timeout_task]["status"] == "SUCCEEDED"
    assert by_task[cancel_task]["status"] == "CANCELED"
    assert by_task[dropped_task]["status"] == "SUCCEEDED"

    for task_id in (unknown_task, timeout_task, cancel_task, dropped_task):
        acquired = _events_for_task(resource_report, task_id=task_id, operation="acquire")
        released = _events_for_task(resource_report, task_id=task_id, operation="release")
        assert len(acquired) == 1 and acquired[0]["status"] == "GRANTED"
        assert len(released) == 1 and released[0]["status"] == "RELEASED"
    assert resource_report["active"] == []
    assert device_report["pending_claims_before_close"] == []
