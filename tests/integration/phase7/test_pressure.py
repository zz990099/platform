"""P7-04 A7-06 capacity pressure and A7-07 slow-connection isolation tests."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx
import pytest

from tests.integration.phase7.observations import RunObservations, TaskControlObservations
from tests.integration.phase7.site_driver import (
    SiteFactory,
    advance_device,
    advance_task_clock,
    mapping,
    move_payload,
    read_json,
    require_report,
    response_object,
    start_task,
    submit_payload,
    task_id,
    task_summary,
    wait_file,
    wait_resource,
    wait_task_status,
    wake_device,
    write_signal,
)
from tests.support.observability import assert_sanitized
from tests.support.phase6_site import Phase6Site

pytestmark = pytest.mark.integration


@dataclass(slots=True)
class _PressureRun:
    stop: asyncio.Event
    attempts: int = 0
    response_counts: dict[int, int] = field(default_factory=dict[int, int])
    accepted_task_ids: list[str] = field(default_factory=list[str])
    errors: list[str] = field(default_factory=list[str])
    started_at: float | None = None
    last_attempt_at: float | None = None
    stopped_at: float | None = None


async def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float,
    label: str,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError(f"timed out waiting for {label}")
        await asyncio.sleep(0.01)


async def _complete_close_move(
    site: Phase6Site,
    client: httpx.AsyncClient,
    *,
    device_id: str,
    frame_id: str,
    x: float,
    y: float,
) -> str:
    payload = move_payload(
        request_id=str(uuid4()),
        speed_mps=2.0,
        device_id=device_id,
        frame_id=frame_id,
        x=x,
        y=y,
    )
    task = task_id(await submit_payload(client, payload))
    await wait_file(site.control_dir / f"enqueued-{task}.json")
    await start_task(site, task)
    await advance_device(site, 0.2)
    await wait_file(site.control_dir / f"finished-{task}.json")
    await wait_task_status(client, task, status="SUCCEEDED")
    await wait_resource(client, device_id, status="FREE")
    return task


async def _start_held_task(
    site: Phase6Site,
    client: httpx.AsyncClient,
    payload: Mapping[str, object],
) -> str:
    task = task_id(await submit_payload(client, payload))
    await wait_file(site.control_dir / f"enqueued-{task}.json")
    await start_task(site, task)
    await wait_task_status(client, task, status="RUNNING")
    await wait_resource(
        client,
        "UAV-001",
        status="OCCUPIED",
        owner_task_id=task,
        ref_count=1,
    )
    return task


async def _fill_completed_records(
    site: Phase6Site,
    client: httpx.AsyncClient,
) -> list[str]:
    tasks: list[str] = []
    for index in range(3):
        tasks.append(
            await _complete_close_move(
                site,
                client,
                device_id="ROBOT-001",
                frame_id="map1",
                x=10.2 + index * 0.2,
                y=10.0,
            )
        )
    return tasks


async def _pressure_worker(
    *,
    client: httpx.AsyncClient,
    make_payload: Callable[[], dict[str, object]],
    pressure: _PressureRun,
) -> None:
    while not pressure.stop.is_set():
        payload = make_payload()
        try:
            response = await client.post("/api/v1/tasks", json=payload)
        except Exception as exc:
            pressure.errors.append(f"{type(exc).__name__}: {exc}")
            pressure.stop.set()
            return
        pressure.attempts += 1
        attempted_at = time.monotonic()
        if pressure.started_at is None:
            pressure.started_at = attempted_at
        pressure.last_attempt_at = attempted_at
        status = response.status_code
        pressure.response_counts[status] = pressure.response_counts.get(status, 0) + 1
        if status == 202:
            pressure.accepted_task_ids.append(task_id(response_object(response)))
        elif status == 503:
            body = response_object(response)
            if body.get("code") != "BUSY":
                pressure.errors.append(f"unexpected 503 body: {body!r}")
                pressure.stop.set()
                return
        else:
            pressure.errors.append(f"unexpected pressure response {status}: {response.text[:400]}")
            pressure.stop.set()
            return
        await asyncio.sleep(0.02)


def _start_pressure(
    client: httpx.AsyncClient,
    *,
    make_payload: Callable[[], dict[str, object]],
    workers: int = 2,
) -> tuple[_PressureRun, list[asyncio.Task[None]]]:
    pressure = _PressureRun(stop=asyncio.Event())
    tasks = [
        asyncio.create_task(
            _pressure_worker(
                client=client,
                make_payload=make_payload,
                pressure=pressure,
            )
        )
        for _ in range(workers)
    ]
    return pressure, tasks


async def _stop_pressure(
    pressure: _PressureRun,
    tasks: list[asyncio.Task[None]],
) -> None:
    pressure.stop.set()
    await asyncio.gather(*tasks)
    pressure.stopped_at = time.monotonic()
    assert pressure.errors == [], pressure.errors


def _timeline_ms(
    pressure: _PressureRun,
    marks: Mapping[str, float],
) -> dict[str, float]:
    assert pressure.started_at is not None
    assert pressure.stopped_at is not None
    relative = {
        key: round((value - pressure.started_at) * 1000.0, 2) for key, value in marks.items()
    }
    relative["pressure_stopped_at"] = round(
        (pressure.stopped_at - pressure.started_at) * 1000.0,
        2,
    )
    return relative


def _record_pressure_evidence(
    record_property: Callable[[str, object], None],
    *,
    scenario: str,
    pressure: _PressureRun,
    timeline: Mapping[str, object],
) -> None:
    summary = {
        "scenario": scenario,
        "pressure_attempts": pressure.attempts,
        "pressure_response_counts": {
            str(status): count for status, count in sorted(pressure.response_counts.items())
        },
        "pressure_accepted_tasks": len(pressure.accepted_task_ids),
        "timeline": dict(timeline),
    }
    rendered = json.dumps(summary, sort_keys=True, separators=(",", ":"))
    assert_sanitized(rendered)
    record_property("run_record_json", rendered)


async def _list_task_summaries(
    client: httpx.AsyncClient,
) -> dict[str, dict[str, object]]:
    response = await client.get("/api/v1/tasks")
    assert response.status_code == 200, response.text
    raw = response_object(response).get("tasks")
    assert isinstance(raw, list), "tasks must be a list"
    summaries: dict[str, dict[str, object]] = {}
    for index, item in enumerate(cast(list[object], raw)):
        summary = mapping(item, label=f"tasks[{index}]")
        summaries[cast(str, summary["task_id"])] = summary
    return summaries


async def _wait_pressure_task_outcomes(
    client: httpx.AsyncClient,
    task_ids: list[str],
    *,
    expected_status: str,
    expected_reason: str,
    timeout: float = 20.0,
) -> None:
    expected = set(task_ids)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last: dict[str, tuple[object, object]] = {}
    while True:
        summaries = await _list_task_summaries(client)
        last = {
            task_id: (
                summaries.get(task_id, {}).get("status"),
                summaries.get(task_id, {}).get("reason"),
            )
            for task_id in task_ids
        }
        mismatches = {
            task_id: state
            for task_id, state in last.items()
            if state != (expected_status, expected_reason)
            and state[0] not in ("PENDING", "RUNNING", "CANCELING")
        }
        if mismatches:
            raise AssertionError(
                f"pressure task outcomes did not match "
                f"{expected_status}/{expected_reason}: {mismatches!r}"
            )
        if expected and all(state == (expected_status, expected_reason) for state in last.values()):
            return
        if not expected:
            return
        if loop.time() >= deadline:
            raise AssertionError(
                f"timed out waiting for {len(expected)} pressure task outcomes; last={last!r}"
            )
        await asyncio.sleep(0.05)


def _final_task_map(report: Mapping[str, object]) -> dict[str, dict[str, object]]:
    raw = report.get("final_tasks")
    assert isinstance(raw, list), "final_tasks must be a list"
    result: dict[str, dict[str, object]] = {}
    for index, item in enumerate(cast(list[object], raw)):
        task = mapping(item, label=f"final_tasks[{index}]")
        result[cast(str, task["task_id"])] = task
    return result


@pytest.mark.asyncio
@pytest.mark.filterwarnings("ignore:record_property is incompatible with junit_family 'xunit2'")
async def test_a7_06_round1_task_capacity_keeps_control_available(
    phase7_site: SiteFactory,
    record_property: Callable[[str, object], None],
) -> None:
    with phase7_site(
        task_control_worker=True,
        task_control_max_tasks=4,
        task_control_result_timeout_s=60.0,
    ) as site:
        async with (
            httpx.AsyncClient(base_url=site.gateway_url, timeout=10.0) as client,
            httpx.AsyncClient(base_url=site.gateway_url, timeout=10.0) as pressure_client,
        ):
            await _fill_completed_records(site, client)
            payload_a = move_payload(
                request_id=str(uuid4()),
                speed_mps=0.5,
                y=65.0,
            )
            task_a = await _start_held_task(site, client, payload_a)
            assert len(await _list_task_summaries(client)) == 4

            marks: dict[str, float] = {}
            pressure, workers = _start_pressure(
                pressure_client,
                make_payload=lambda: move_payload(
                    request_id=str(uuid4()),
                    speed_mps=1.0,
                    y=60.0,
                ),
            )
            await _wait_until(
                lambda: pressure.response_counts.get(503, 0) >= 5,
                timeout=10.0,
                label="task capacity BUSY responses",
            )
            assert not pressure.stop.is_set()
            marks["query_a_at"] = time.monotonic()
            assert (await client.get(f"/api/v1/tasks/{task_a}")).status_code == 200
            marks["duplicate_a_at"] = time.monotonic()
            duplicate = await client.post("/api/v1/tasks", json=payload_a)
            assert duplicate.status_code == 202, duplicate.text
            assert task_id(response_object(duplicate)) == task_a
            denied_before_release = pressure.response_counts[503]

            cancel = await client.post(f"/api/v1/tasks/{task_a}/cancel")
            assert cancel.status_code == 200, cancel.text
            assert task_summary(response_object(cancel)).get("status") == "CANCELING"
            marks["cancel_requested_at"] = time.monotonic()
            await wait_file(site.control_dir / f"stop-requested-{task_a}.json")
            write_signal(
                site.control_dir,
                f"release-stop-{task_a}.json",
                {"task_id": task_a},
            )
            await wake_device(site)
            await wait_file(site.control_dir / f"finished-{task_a}.json")
            await wait_task_status(client, task_a, status="CANCELED")
            await wait_resource(client, "UAV-001", status="FREE")
            assert not pressure.stop.is_set()
            marks["device_release_observed_at"] = time.monotonic()
            await _wait_until(
                lambda: pressure.response_counts.get(503, 0) >= denied_before_release + 3,
                timeout=10.0,
                label="continued task capacity BUSY pressure",
            )

            await _stop_pressure(pressure, workers)
            assert pressure.accepted_task_ids == []
            assert pressure.response_counts == {503: pressure.attempts}
            release_before_pressure_stop = marks["device_release_observed_at"] <= cast(
                float, pressure.stopped_at
            )

            await advance_task_clock(site, sequence=1, value=1061.0)
            response = await client.get("/api/v1/tasks")
            assert response.status_code == 200
            assert response_object(response)["tasks"] == []

            recovery_task = await _complete_close_move(
                site,
                client,
                device_id="UAV-001",
                frame_id="map2",
                x=10.2,
                y=5.0,
            )

    observations = RunObservations.from_reports(
        resource_report=require_report(site.resource_report, "resource manager"),
        device_report=require_report(site.device_report, "device manager"),
    )
    task_control = TaskControlObservations.from_report(
        require_report(site.task_control_report, "task control")
    )
    task_a_command = observations.assert_single_enqueue(
        task_id=task_a,
        device_id="UAV-001",
    )
    assert task_a_command.status == "CANCELED"
    observations.assert_claim_lifecycle(
        task_id=task_a,
        device_id="UAV-001",
        expected_claim_ids=(task_a_command.claim_id,),
    )
    recovery_command = observations.assert_single_enqueue(
        task_id=recovery_task,
        device_id="UAV-001",
    )
    assert recovery_command.status == "SUCCEEDED"
    observations.assert_claim_lifecycle(
        task_id=recovery_task,
        device_id="UAV-001",
        expected_claim_ids=(recovery_command.claim_id,),
    )
    assert task_control.send_calls[task_a] == 1
    assert task_control.send_calls[recovery_task] == 1
    assert len(observations.enqueues) == 5
    task_control.assert_stopped()
    observations.assert_clean_teardown()
    _record_pressure_evidence(
        record_property,
        scenario="a7_06_round1_task_table",
        pressure=pressure,
        timeline={
            **_timeline_ms(pressure, marks),
            "release_before_pressure_stop": release_before_pressure_stop,
            "recovery_task_succeeded": True,
        },
    )


@pytest.mark.asyncio
@pytest.mark.filterwarnings("ignore:record_property is incompatible with junit_family 'xunit2'")
async def test_a7_06_round2_goal_capacity_rejects_after_task_registration(
    phase7_site: SiteFactory,
    record_property: Callable[[str, object], None],
) -> None:
    with phase7_site(
        task_control_worker=True,
        task_control_max_tasks=8192,
        task_control_result_timeout_s=60.0,
        action_clock=True,
        action_result_timeout_s=5.0,
        action_max_goals=4,
    ) as site:
        async with (
            httpx.AsyncClient(base_url=site.gateway_url, timeout=10.0) as client,
            httpx.AsyncClient(base_url=site.gateway_url, timeout=10.0) as pressure_client,
        ):
            await _fill_completed_records(site, client)
            payload_a = move_payload(
                request_id=str(uuid4()),
                speed_mps=0.5,
                y=65.0,
            )
            task_a = await _start_held_task(site, client, payload_a)

            marks: dict[str, float] = {}
            pressure, workers = _start_pressure(
                pressure_client,
                make_payload=lambda: move_payload(
                    request_id=str(uuid4()),
                    speed_mps=1.0,
                    y=60.0,
                ),
            )
            await _wait_until(
                lambda: len(pressure.accepted_task_ids) >= 5,
                timeout=10.0,
                label="goal capacity pressure acceptance",
            )
            await _wait_pressure_task_outcomes(
                client,
                pressure.accepted_task_ids[:3],
                expected_status="FAILED",
                expected_reason="CAPACITY_EXHAUSTED",
            )
            assert not pressure.stop.is_set()
            marks["query_a_at"] = time.monotonic()
            assert (await client.get(f"/api/v1/tasks/{task_a}")).status_code == 200
            marks["duplicate_a_at"] = time.monotonic()
            duplicate = await client.post("/api/v1/tasks", json=payload_a)
            assert duplicate.status_code == 202, duplicate.text
            assert task_id(response_object(duplicate)) == task_a

            cancel = await client.post(f"/api/v1/tasks/{task_a}/cancel")
            assert cancel.status_code == 200, cancel.text
            assert task_summary(response_object(cancel)).get("status") == "CANCELING"
            marks["cancel_requested_at"] = time.monotonic()
            await wait_file(site.control_dir / f"stop-requested-{task_a}.json")
            accepted_before_release = len(pressure.accepted_task_ids)
            write_signal(
                site.control_dir,
                f"release-stop-{task_a}.json",
                {"task_id": task_a},
            )
            await wake_device(site)
            await wait_file(site.control_dir / f"finished-{task_a}.json")
            await wait_task_status(client, task_a, status="CANCELED")
            await wait_resource(client, "UAV-001", status="FREE")
            assert not pressure.stop.is_set()
            marks["device_release_observed_at"] = time.monotonic()
            await _wait_until(
                lambda: len(pressure.accepted_task_ids) >= accepted_before_release + 3,
                timeout=10.0,
                label="continued goal capacity pressure",
            )

            await _stop_pressure(pressure, workers)
            assert pressure.response_counts == {202: pressure.attempts}
            release_before_pressure_stop = marks["device_release_observed_at"] <= cast(
                float, pressure.stopped_at
            )
            await _wait_pressure_task_outcomes(
                client,
                pressure.accepted_task_ids,
                expected_status="FAILED",
                expected_reason="CAPACITY_EXHAUSTED",
            )

            await advance_device(site, 5.5)
            recovery_task = await _complete_close_move(
                site,
                client,
                device_id="UAV-001",
                frame_id="map2",
                x=10.2,
                y=5.0,
            )

    observations = RunObservations.from_reports(
        resource_report=require_report(site.resource_report, "resource manager"),
        device_report=require_report(site.device_report, "device manager"),
    )
    task_control_report = require_report(site.task_control_report, "task control")
    task_control = TaskControlObservations.from_report(task_control_report)
    device_report = require_report(site.device_report, "device manager")
    assert device_report["action_max_goals"] == 4
    action_limits = mapping(
        device_report["action_server_limits"],
        label="action_server_limits",
    )
    assert action_limits["navigation/navigate"] == 4
    enqueued_ids = {item.task_id for item in observations.enqueues}
    resource_task_ids = {
        item.task_id for item in observations.resource_events if item.task_id is not None
    }
    assert set(pressure.accepted_task_ids).isdisjoint(enqueued_ids)
    assert set(pressure.accepted_task_ids).isdisjoint(resource_task_ids)
    final_tasks = _final_task_map(task_control_report)
    for task in pressure.accepted_task_ids:
        assert final_tasks[task]["status"] == "FAILED"
        assert final_tasks[task]["reason"] == "CAPACITY_EXHAUSTED"
        assert task_control.send_calls[task] == 1
    task_a_command = observations.assert_single_enqueue(
        task_id=task_a,
        device_id="UAV-001",
    )
    assert task_a_command.status == "CANCELED"
    observations.assert_claim_lifecycle(
        task_id=task_a,
        device_id="UAV-001",
        expected_claim_ids=(task_a_command.claim_id,),
    )
    recovery_command = observations.assert_single_enqueue(
        task_id=recovery_task,
        device_id="UAV-001",
    )
    assert recovery_command.status == "SUCCEEDED"
    observations.assert_claim_lifecycle(
        task_id=recovery_task,
        device_id="UAV-001",
        expected_claim_ids=(recovery_command.claim_id,),
    )
    assert len(observations.enqueues) == 5
    task_control.assert_stopped()
    observations.assert_clean_teardown()
    _record_pressure_evidence(
        record_property,
        scenario="a7_06_round2_goal_table",
        pressure=pressure,
        timeline={
            **_timeline_ms(pressure, marks),
            "action_max_goals": 4,
            "release_before_pressure_stop": release_before_pressure_stop,
            "recovery_task_succeeded": True,
        },
    )


@pytest.mark.asyncio
@pytest.mark.filterwarnings("ignore:record_property is incompatible with junit_family 'xunit2'")
async def test_a7_06_round3_device_conflict_has_zero_enqueue_and_release(
    phase7_site: SiteFactory,
    record_property: Callable[[str, object], None],
) -> None:
    with phase7_site(
        task_control_worker=True,
        task_control_max_tasks=8192,
        task_control_result_timeout_s=60.0,
        action_max_goals=64,
    ) as site:
        async with (
            httpx.AsyncClient(base_url=site.gateway_url, timeout=10.0) as client,
            httpx.AsyncClient(base_url=site.gateway_url, timeout=10.0) as pressure_client,
        ):
            await _fill_completed_records(site, client)
            payload_a = move_payload(
                request_id=str(uuid4()),
                speed_mps=0.5,
                y=65.0,
            )
            task_a = await _start_held_task(site, client, payload_a)

            marks: dict[str, float] = {}
            pressure, workers = _start_pressure(
                pressure_client,
                make_payload=lambda: move_payload(
                    request_id=str(uuid4()),
                    speed_mps=1.0,
                    y=60.0,
                ),
            )
            await _wait_until(
                lambda: len(pressure.accepted_task_ids) >= 5,
                timeout=10.0,
                label="device conflict pressure acceptance",
            )
            await _wait_pressure_task_outcomes(
                client,
                pressure.accepted_task_ids[:3],
                expected_status="FAILED",
                expected_reason="DEVICE_BUSY",
            )
            assert not pressure.stop.is_set()
            marks["query_a_at"] = time.monotonic()
            assert (await client.get(f"/api/v1/tasks/{task_a}")).status_code == 200
            marks["duplicate_a_at"] = time.monotonic()
            duplicate = await client.post("/api/v1/tasks", json=payload_a)
            assert duplicate.status_code == 202, duplicate.text
            assert task_id(response_object(duplicate)) == task_a

            cancel = await client.post(f"/api/v1/tasks/{task_a}/cancel")
            assert cancel.status_code == 200, cancel.text
            assert task_summary(response_object(cancel)).get("status") == "CANCELING"
            marks["cancel_requested_at"] = time.monotonic()
            await wait_file(site.control_dir / f"stop-requested-{task_a}.json")
            assert not pressure.stop.is_set()

            await _stop_pressure(pressure, workers)
            assert pressure.response_counts == {202: pressure.attempts}
            await _wait_pressure_task_outcomes(
                client,
                pressure.accepted_task_ids,
                expected_status="FAILED",
                expected_reason="DEVICE_BUSY",
            )
            write_signal(
                site.control_dir,
                f"release-stop-{task_a}.json",
                {"task_id": task_a},
            )
            await wake_device(site)
            await wait_file(site.control_dir / f"finished-{task_a}.json")
            await wait_task_status(client, task_a, status="CANCELED")
            await wait_resource(client, "UAV-001", status="FREE")
            marks["device_release_observed_at"] = time.monotonic()

            recovery_task = await _complete_close_move(
                site,
                client,
                device_id="UAV-001",
                frame_id="map2",
                x=10.2,
                y=5.0,
            )

    observations = RunObservations.from_reports(
        resource_report=require_report(site.resource_report, "resource manager"),
        device_report=require_report(site.device_report, "device manager"),
    )
    task_control_report = require_report(site.task_control_report, "task control")
    task_control = TaskControlObservations.from_report(task_control_report)
    device_report = require_report(site.device_report, "device manager")
    assert device_report["action_max_goals"] == 64
    action_limits = mapping(
        device_report["action_server_limits"],
        label="action_server_limits",
    )
    assert action_limits["navigation/navigate"] == 64

    pressure_ids = set(pressure.accepted_task_ids)
    assert pressure_ids
    pressure_events: dict[str, list[tuple[str, str]]] = {task: [] for task in pressure_ids}
    for event in observations.resource_events:
        if event.task_id in pressure_ids:
            pressure_events[event.task_id].append((event.operation, event.status))
    for task in pressure_ids:
        assert pressure_events[task] == [("acquire", "BUSY")]
    assert pressure_ids.isdisjoint({item.task_id for item in observations.enqueues})

    final_tasks = _final_task_map(task_control_report)
    for task in pressure_ids:
        assert final_tasks[task]["status"] == "FAILED"
        assert final_tasks[task]["reason"] == "DEVICE_BUSY"
        assert task_control.send_calls[task] == 1
    task_a_command = observations.assert_single_enqueue(
        task_id=task_a,
        device_id="UAV-001",
    )
    assert task_a_command.status == "CANCELED"
    observations.assert_claim_lifecycle(
        task_id=task_a,
        device_id="UAV-001",
        expected_claim_ids=(task_a_command.claim_id,),
    )
    recovery_command = observations.assert_single_enqueue(
        task_id=recovery_task,
        device_id="UAV-001",
    )
    assert recovery_command.status == "SUCCEEDED"
    observations.assert_claim_lifecycle(
        task_id=recovery_task,
        device_id="UAV-001",
        expected_claim_ids=(recovery_command.claim_id,),
    )
    assert len(observations.enqueues) == 5
    task_control.assert_stopped()
    observations.assert_clean_teardown()
    _record_pressure_evidence(
        record_property,
        scenario="a7_06_round3_device_conflict",
        pressure=pressure,
        timeline={
            **_timeline_ms(pressure, marks),
            "pressure_stopped_before_device_release": (
                cast(float, pressure.stopped_at) <= marks["device_release_observed_at"]
            ),
            "recovery_task_succeeded": True,
        },
    )


@pytest.mark.asyncio
async def test_a7_07_slow_connection_isolation_reconnect_and_stale_frame(
    phase7_site: SiteFactory,
    tmp_path: Path,
) -> None:
    report_path = tmp_path / "a7-07-slow.json"
    with phase7_site(
        device_faults=True,
        gateway_metrics=True,
        gateway_faults=True,
        queue_capacity=4,
    ) as site:
        site.run_browser_spec(
            "e2e-real/phase7-pressure.spec.ts",
            report_path,
            grep="A7-07 slow connection isolation and reconnect",
        )

    report = read_json(report_path)
    assert report["scenario"] == "a7_07_slow_connection"
    task = cast(str, report["task_id"])
    assert report["fast_snapshot_equals_slow"] is True
    assert report["stale_frame_ignored"] is True
    assert cast(int, report["blocked_reconnect_attempts"]) >= 1

    gateway = require_report(site.gateway_metrics, "gateway metrics")
    assert gateway["queue_capacity"] == 4
    assert cast(int, gateway["max_queue_depth"]) >= 4
    assert cast(int, gateway["overflow_connections"]) >= 1
    assert cast(int, gateway["slow_connections_opened"]) == 1
    assert cast(int, gateway["slow_connections_closed"]) >= 1
    assert cast(int, gateway["slow_sender_pause_events"]) >= 1
    assert 1013 in cast(list[object], gateway["slow_close_codes"])
    assert gateway["active_connections"] == 0
    assert gateway["open_sender_tasks"] == 0
    assert gateway["queued_frames"] == 0
    assert gateway["sdk_subscription_count"] == 2

    observations = RunObservations.from_reports(
        resource_report=require_report(site.resource_report, "resource manager"),
        device_report=require_report(site.device_report, "device manager"),
    )
    command = observations.assert_single_enqueue(task_id=task, device_id="UAV-001")
    assert command.status == "SUCCEEDED"
    observations.assert_claim_lifecycle(
        task_id=task,
        device_id="UAV-001",
        expected_claim_ids=(command.claim_id,),
    )
    assert len(observations.enqueues) == 1
    observations.assert_clean_teardown()


@pytest.mark.asyncio
async def test_a7_07_dropped_terminal_and_resource_query_recovery(
    phase7_site: SiteFactory,
    tmp_path: Path,
) -> None:
    report_path = tmp_path / "a7-07-recovery.json"
    with phase7_site(
        device_faults=True,
        gateway_metrics=True,
        gateway_faults=True,
        queue_capacity=128,
    ) as site:
        site.run_browser_spec(
            "e2e-real/phase7-pressure.spec.ts",
            report_path,
            grep="A7-07 dropped terminal and resource recovery",
        )

    report = read_json(report_path)
    assert report["scenario"] == "a7_07_snapshot_recovery"
    uav_task = cast(str, report["uav_task_id"])
    robot_task = cast(str, report["robot_task_id"])
    assert report["list_discovered_terminal"] is True
    assert report["detail_same_revision_result_filled"] is True
    assert report["stale_summary_ignored"] is True
    assert report["resource_unknown_after_failure"] is True
    assert report["other_resources_preserved"] is True
    assert report["resource_restored_after_success"] is True
    assert report["resource_final_free"] is True
    assert report["refresh_result_posts"] == 0

    gateway = require_report(site.gateway_metrics, "gateway metrics")
    assert gateway["dropped_terminal_task_ids"] == [uav_task]
    assert gateway["resource_failures"] == ["ROBOT-001"]
    assert gateway["sdk_subscription_count"] == 2
    assert gateway["active_connections"] == 0

    observations = RunObservations.from_reports(
        resource_report=require_report(site.resource_report, "resource manager"),
        device_report=require_report(site.device_report, "device manager"),
    )
    for task, device in ((uav_task, "UAV-001"), (robot_task, "ROBOT-001")):
        command = observations.assert_single_enqueue(task_id=task, device_id=device)
        assert command.status == "SUCCEEDED"
        observations.assert_claim_lifecycle(
            task_id=task,
            device_id=device,
            expected_claim_ids=(command.claim_id,),
        )
    assert len(observations.enqueues) == 2
    observations.assert_clean_teardown()
