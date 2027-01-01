"""P7-03 A7-04 and A7-05 ownership, cancellation, and precise-release tests."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx
import pytest

from tests.integration.phase7.observations import RunObservations, TaskControlObservations
from tests.integration.phase7.resource_probe import probe_resource_claim
from tests.integration.phase7.site_driver import CLAIM_CLOSED as _CLAIM_CLOSED
from tests.integration.phase7.site_driver import SUMMARY_FREE as _SUMMARY_FREE
from tests.integration.phase7.site_driver import (
    SiteFactory,
    advance_device,
    advance_task_clock,
    device_command,
    mapping,
    move_payload,
    read_json,
    require_report,
    start_task,
    submit_payload,
    task_id,
    wait_file,
    wait_resource,
    wait_task_not_found,
    wait_task_status,
)
from tests.support.device_actions_process import run_three_processes
from tests.support.observability import assert_sanitized
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration


def _list_of_mappings(value: object, *, label: str) -> list[dict[str, object]]:
    assert isinstance(value, list), f"{label} must be a JSON list"
    return [mapping(item, label=label) for item in cast(list[object], value)]


def _list_of_strings(value: object, *, label: str) -> list[str]:
    assert isinstance(value, list), f"{label} must be a JSON list"
    items = cast(list[object], value)
    assert all(isinstance(item, str) for item in items)
    return [cast(str, item) for item in items]


def _events_for_claim(
    events: list[dict[str, object]],
    *,
    claim_id: str,
    operation: str,
) -> list[dict[str, object]]:
    return [
        event
        for event in events
        if event.get("claim_id") == claim_id and event.get("operation") == operation
    ]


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


@pytest.mark.asyncio
async def test_a7_04_failed_handler_releases_claim_before_successor(
    phase7_site: SiteFactory,
) -> None:
    with phase7_site(
        task_control_worker=True,
        device_faults=True,
        task_control_result_timeout_s=5.0,
    ) as site:
        async with httpx.AsyncClient(base_url=site.gateway_url, timeout=10.0) as client:
            task_a = task_id(
                await submit_payload(
                    client,
                    move_payload(request_id=str(uuid4()), speed_mps=1.0),
                )
            )
            enqueued_a = site.control_dir / f"enqueued-{task_a}.json"
            await wait_file(enqueued_a)
            claim_a = cast(str, read_json(enqueued_a)["claim_id"])
            await start_task(site, task_a)

            await device_command(
                site,
                {"op": "inject-session-failure", "device_id": "UAV-001"},
            )
            await wait_task_status(
                client,
                task_a,
                status="FAILED",
                reason="EXECUTION_ERROR",
            )
            released = await probe_resource_claim(
                endpoint=site.endpoint,
                device_id="UAV-001",
                task_id=task_a,
                claim_id=claim_a,
            )
            assert released.summary_status == _SUMMARY_FREE
            assert released.owner_task_id is None
            assert released.ref_count is None
            assert released.claim_status == _CLAIM_CLOSED

            await advance_task_clock(site, sequence=1, value=1005.0)
            await wait_task_not_found(client, task_a)
            after_expiry = await probe_resource_claim(
                endpoint=site.endpoint,
                device_id="UAV-001",
                task_id=task_a,
                claim_id=claim_a,
            )
            assert after_expiry.summary_status == _SUMMARY_FREE
            assert after_expiry.claim_status == _CLAIM_CLOSED

            task_b = task_id(
                await submit_payload(
                    client,
                    move_payload(request_id=str(uuid4()), speed_mps=1.0),
                )
            )
            await wait_file(site.control_dir / f"enqueued-{task_b}.json")
            await start_task(site, task_b)
            await advance_device(site, 32.0)
            await wait_file(site.control_dir / f"finished-{task_b}.json")
            await wait_task_status(client, task_b, status="SUCCEEDED")
            await wait_resource(client, "UAV-001", status="FREE")

    observations = RunObservations.from_reports(
        resource_report=require_report(site.resource_report, "resource manager"),
        device_report=require_report(site.device_report, "device manager"),
    )
    task_control = TaskControlObservations.from_report(
        require_report(site.task_control_report, "task control")
    )
    observations.assert_claim_lifecycle(
        task_id=task_a,
        device_id="UAV-001",
        expected_claim_ids=(claim_a,),
    )
    command_b = observations.assert_single_enqueue(task_id=task_b, device_id="UAV-001")
    assert command_b.status == "SUCCEEDED"
    observations.assert_claim_lifecycle(
        task_id=task_b,
        device_id="UAV-001",
        expected_claim_ids=(command_b.claim_id,),
    )
    commands = _list_of_mappings(
        require_report(site.device_report, "device manager").get("commands"),
        label="device commands",
    )
    a_commands = [item for item in commands if item.get("task_id") == task_a]
    assert len(a_commands) == 1
    assert a_commands[0].get("error") == "MockNavigationSessionError"
    assert len(observations.enqueues) == 2
    assert task_control.send_calls[task_a] == 1
    assert task_control.send_calls[task_b] == 1
    task_control.assert_stopped()
    observations.assert_clean_teardown()


@pytest.mark.filterwarnings("ignore:record_property is incompatible with junit_family 'xunit2'")
def test_a7_05_same_task_dual_claims_and_late_release(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
    record_property: Callable[[str, object], None],
) -> None:
    rm_report, dm_report, client_report = run_three_processes(
        endpoint=isolated_router.endpoint,
        tmp_path=tmp_path,
        scenario="a7_05_dual_claims",
    )
    _assert_process_cleanup(rm_report=rm_report, dm_report=dm_report)
    assert rm_report["active"] == []

    report = mapping(client_report["a7_05"], label="a7_05")
    steps = _list_of_strings(report.get("steps"), label="a7_05 steps")
    assert steps == [
        "a7-05-dual-claims-held",
        "a7-05-conflict-busy",
        "a7-05-g1-canceled-g2-active",
        "a7-05-g2-completed-free",
        "a7-05-new-owner-granted",
        "a7-05-late-g1-release-preserved-owner",
        "a7-05-new-owner-released",
    ]
    assert report["ref_counts"] == [2, 1, 0, 1, 1, 0]
    assert report["g2_active_after_g1_cancel"] is True
    assert report["late_g1_release_status"] == "RELEASED"

    conflict = mapping(report["conflict"], label="a7_05 conflict")
    assert conflict["first_status"] == "BUSY"
    assert conflict["replay_status"] == "BUSY"
    new_owner = mapping(report["new_owner"], label="a7_05 new owner")
    assert new_owner["acquire_status"] == "GRANTED"
    assert new_owner["release_status"] == "RELEASED"

    goals = _list_of_mappings(report.get("goals"), label="a7_05 goals")
    by_label = {cast(str, goal["label"]): goal for goal in goals}
    assert set(by_label) == {"g1", "g2"}
    assert by_label["g1"]["status"] == "CANCELED"
    assert by_label["g2"]["status"] == "SUCCEEDED"
    assert by_label["g1"]["task_id"] == "t1-a705"
    assert by_label["g2"]["task_id"] == "t1-a705"
    assert by_label["g1"]["endpoint"] == "navigation/navigate"
    assert by_label["g2"]["endpoint"] == "test/navigate"
    assert by_label["g1"]["goal_id"] != by_label["g2"]["goal_id"]

    commands = _list_of_mappings(dm_report.get("commands"), label="device commands")
    assert len(commands) == 2
    assert {cast(str, command["goal_id"]) for command in commands} == {
        cast(str, by_label["g1"]["goal_id"]),
        cast(str, by_label["g2"]["goal_id"]),
    }
    assert {cast(str, command["status"]) for command in commands} == {
        "CANCELED",
        "SUCCEEDED",
    }

    events = _list_of_mappings(rm_report.get("events"), label="resource events")
    g1_claim = cast(str, by_label["g1"]["claim_id"])
    g2_claim = cast(str, by_label["g2"]["claim_id"])
    conflict_claim = cast(str, conflict["claim_id"])
    new_owner_claim = cast(str, new_owner["claim_id"])

    g1_acquires = _events_for_claim(events, claim_id=g1_claim, operation="acquire")
    g1_releases = _events_for_claim(events, claim_id=g1_claim, operation="release")
    assert len(g1_acquires) == 1 and g1_acquires[0]["status"] == "GRANTED"
    assert len(g1_releases) == 2
    assert all(item["status"] == "RELEASED" for item in g1_releases)

    g2_acquires = _events_for_claim(events, claim_id=g2_claim, operation="acquire")
    g2_releases = _events_for_claim(events, claim_id=g2_claim, operation="release")
    assert len(g2_acquires) == 1 and g2_acquires[0]["status"] == "GRANTED"
    assert len(g2_releases) == 1 and g2_releases[0]["status"] == "RELEASED"

    conflict_acquires = _events_for_claim(events, claim_id=conflict_claim, operation="acquire")
    conflict_releases = _events_for_claim(events, claim_id=conflict_claim, operation="release")
    assert len(conflict_acquires) == 2
    assert all(item["status"] == "BUSY" for item in conflict_acquires)
    assert conflict_releases == []

    new_acquires = _events_for_claim(events, claim_id=new_owner_claim, operation="acquire")
    new_releases = _events_for_claim(events, claim_id=new_owner_claim, operation="release")
    assert len(new_acquires) == 1 and new_acquires[0]["status"] == "GRANTED"
    assert len(new_releases) == 1 and new_releases[0]["status"] == "RELEASED"
    g1_release_sequences = [int(cast(int, item["sequence"])) for item in g1_releases]
    late_g1_release = max(g1_release_sequences)
    new_owner_acquire = int(cast(int, new_acquires[0]["sequence"]))
    new_owner_release = int(cast(int, new_releases[0]["sequence"]))
    assert new_owner_acquire < late_g1_release < new_owner_release

    summary = {
        "scenario": "a7_05_dual_claims",
        "goals": goals,
        "ref_counts": report["ref_counts"],
        "conflict": conflict,
        "new_owner": new_owner,
        "late_g1_release_status": report["late_g1_release_status"],
        "resource_events": events,
        "versions": client_report["versions"],
    }
    rendered = json.dumps(summary, sort_keys=True, separators=(",", ":"))
    assert_sanitized(rendered)
    record_property("run_record_json", rendered)
