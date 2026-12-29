"""A8-07 and A8-09 site admission, orderly stop, fault, log, and metric tests."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import cast

import httpx
import pytest

from command_platform_runtime.site_control import SiteState
from tests.integration.phase7.resource_probe import probe_resource_summary
from tests.support.phase8_site import (
    EXPECTED_PROGRAMS,
    SITE_ID,
    Phase8Site,
    start_phase8_site,
)

pytestmark = pytest.mark.integration

_RESOURCE_FREE = 1
_RESOURCE_OCCUPIED = 2
_METRIC_LINE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+([-+0-9.eE]+)$")


def _metric_value(
    text: str,
    name: str,
    *,
    labels: Mapping[str, str] | None = None,
    default: float | None = None,
) -> float:
    expected_labels: dict[str, str] = {} if labels is None else dict(labels)
    for line in text.splitlines():
        match = _METRIC_LINE.match(line)
        if match is None or match.group(1) != name:
            continue
        raw_labels = match.group(2)
        parsed: dict[str, str] = {}
        if raw_labels:
            for item in raw_labels[1:-1].split(","):
                key, value = item.split("=", 1)
                parsed[key] = value.strip('"').replace('\\"', '"').replace("\\\\", "\\")
        if parsed == expected_labels:
            return float(match.group(3))
    if default is not None:
        return default
    raise AssertionError(f"metric {name} with labels {expected_labels!r} was not found")


def _wait_condition(
    predicate: Callable[[], object | None],
    *,
    timeout_s: float = 10.0,
    label: str,
) -> object:
    deadline = time.monotonic() + timeout_s
    while True:
        result = predicate()
        if result:
            return result
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out waiting for {label}")
        time.sleep(0.02)


def _write_release(path: Path) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps({"released_at": time.monotonic()}), encoding="utf-8")
    temporary.replace(path)


def _task_id(payload: Mapping[str, object]) -> str:
    summary = mapping(payload.get("summary"), label="task summary")
    return require_str(summary.get("task_id"), "task_id")


def mapping(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise AssertionError(f"{label} must be a mapping")
    return dict(cast(Mapping[str, object], value))


def require_str(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise AssertionError(f"{label} must be a non-empty string")
    return value


def _read_delayed_result(path: Path) -> dict[str, object]:
    _wait_condition(path.is_file, timeout_s=10.0, label=f"{path.name} creation")
    return mapping(json.loads(path.read_text(encoding="utf-8")), label="delayed result")


def test_a8_07_stop_site_pauses_active_then_orders_shutdown_without_readmission(
    tmp_path: Path,
) -> None:
    """Active work pauses stop, draining persists, replay survives, then stop is ordered."""
    with start_phase8_site(tmp_path) as site:
        request_id, submitted = site.submit_move(
            device_id="UAV-001",
            frame_id="map2",
            x=100.0,
            y=5.0,
            speed_mps=0.1,
        )
        task_id = _task_id(submitted)
        site.wait_for_task(task_id, {"RUNNING"})
        site.wait_for_resource("UAV-001", status="OCCUPIED")

        paused = site.run_stop_site(timeout_s=8.0)
        assert paused.returncode == 1, paused.stdout + paused.stderr
        assert "not idle" in paused.stderr
        assert "RUNNING" in paused.stderr
        assert site.store.snapshot().state is SiteState.DRAINING
        assert site.store.read_fault() is None
        assert not site.poll_health_once()
        assert site.store.snapshot().state is SiteState.DRAINING
        statuses = site.program_statuses()
        assert all(status == "RUNNING" for status in statuses.values())
        assert (
            _metric_value(
                site.metrics("task-control"),
                "command_platform_active_tasks",
            )
            == 1.0
        )

        duplicate = site.request(
            "POST",
            "/api/v1/tasks",
            payload={
                "request_id": request_id,
                "task_type": "move_to",
                "params": {
                    "device_id": "UAV-001",
                    "target": {
                        "local": {
                            "frame_id": "map2",
                            "x": 100.0,
                            "y": 5.0,
                            "z": 0.0,
                        }
                    },
                    "speed_mps": 0.1,
                },
            },
        )
        assert duplicate.status_code == 202, duplicate.text
        assert _task_id(duplicate.json()) == task_id

        with pytest.raises(httpx.HTTPStatusError) as denied:
            site.submit_move(
                device_id="UAV-001",
                frame_id="map2",
                x=99.0,
                y=5.0,
                speed_mps=0.1,
            )
        assert denied.value.response.status_code == 503
        assert denied.value.response.json()["code"] == "SERVER_CLOSING"

        canceled = site.request("POST", f"/api/v1/tasks/{task_id}/cancel")
        assert canceled.status_code == 200, canceled.text
        site.wait_for_task(task_id, {"CANCELED"})
        site.wait_for_resource("UAV-001", status="FREE")
        _wait_condition(
            lambda: (
                status
                if (status := site.store.read_status("task-control", max_age_s=3.0)) is not None
                and status.get("active_tasks") == 0
                else None
            ),
            label="Task Control active task drain",
        )

        stopped = site.run_stop_site(timeout_s=10.0)
        assert stopped.returncode == 0, stopped.stdout + stopped.stderr
        assert "STOPPED" in stopped.stdout
        final_statuses = site.program_statuses()
        assert all(status in {"EXITED", "STOPPED"} for status in final_statuses.values())
        assert site.exit_codes() == {
            "resource-manager": 0,
            "device-manager": 0,
            "task-control": 0,
            "web-gateway": 0,
        }
        assert site.store.read_fault() is None
        assert site.store.read_draining() is not None


def test_a8_07_delayed_submission_before_device_stop_is_drained_before_exit(
    tmp_path: Path,
) -> None:
    """A delayed original Goal accepted before Device Manager stop is processed and cleaned."""
    with start_phase8_site(tmp_path, delayed_task_control=True) as site:
        _, submitted = site.submit_move(
            device_id="ROBOT-001",
            frame_id="map1",
            x=11.0,
            y=10.0,
            speed_mps=0.15,
        )
        task_id = _task_id(submitted)
        unknown = site.wait_for_task(task_id, {"UNKNOWN"})
        summary = mapping(unknown["summary"], label="task summary")
        assert summary.get("reason") == "SUBMISSION_UNKNOWN"
        queued = tmp_path / "worker-control" / f"delayed-submit-queued-{task_id}.json"
        assert queued.is_file()

        _write_release(tmp_path / "worker-control" / f"release-delayed-submit-{task_id}.json")
        delivered = _read_delayed_result(
            tmp_path / "worker-control" / f"delayed-submit-result-{task_id}.json"
        )
        assert delivered["accepted"] is True
        site.wait_for_resource("ROBOT-001", status="OCCUPIED")

        paused = site.run_stop_site(timeout_s=8.0)
        assert paused.returncode == 1, paused.stdout + paused.stderr
        assert "OCCUPIED" in paused.stderr
        assert site.store.snapshot().state is SiteState.DRAINING

        site.wait_for_resource("ROBOT-001", status="FREE", timeout_s=12.0)
        stopped = site.run_stop_site(timeout_s=10.0)
        assert stopped.returncode == 0, stopped.stdout + stopped.stderr
        assert site.store.read_fault() is None


def test_a8_07_delayed_submission_after_device_stop_creates_no_claim_or_enqueue(
    tmp_path: Path,
) -> None:
    """A delayed original Goal arriving after Device Manager closes admission has no effect."""
    with start_phase8_site(tmp_path, delayed_task_control=True) as site:
        _, submitted = site.submit_move(
            device_id="ROBOT-001",
            frame_id="map1",
            x=11.0,
            y=10.0,
            speed_mps=0.15,
        )
        task_id = _task_id(submitted)
        site.wait_for_task(task_id, {"UNKNOWN"})
        assert (tmp_path / "worker-control" / f"delayed-submit-queued-{task_id}.json").is_file()

        request = site.store.write_command("device-manager", "stop_accepting")
        _wait_condition(
            lambda: site.store.read_command_result(
                "device-manager",
                request_id=request.request_id,
            ),
            label="Device Manager stop_accepting result",
        )
        _wait_condition(
            lambda: (
                status
                if (status := site.store.read_status("device-manager", max_age_s=3.0)) is not None
                and status.get("accepting_goals") is False
                else None
            ),
            label="Device Manager admission closed",
        )
        before_enqueues = _metric_value(
            site.metrics("device-manager"),
            "command_platform_mock_enqueues_total",
            default=0.0,
        )
        before_claims = _metric_value(
            site.metrics("resource-manager"),
            "command_platform_active_claims",
        )
        assert before_claims == 0.0

        _write_release(tmp_path / "worker-control" / f"release-delayed-submit-{task_id}.json")
        delivered = _read_delayed_result(
            tmp_path / "worker-control" / f"delayed-submit-result-{task_id}.json"
        )
        assert delivered["accepted"] is False
        assert delivered["decision"] == "REJECTED"
        site.wait_for_resource("ROBOT-001", status="FREE")
        assert (
            _metric_value(
                site.metrics("device-manager"),
                "command_platform_mock_enqueues_total",
                default=0.0,
            )
            == before_enqueues
        )
        assert (
            _metric_value(
                site.metrics("resource-manager"),
                "command_platform_active_claims",
            )
            == 0.0
        )

        stopped = site.run_stop_site(timeout_s=10.0)
        assert stopped.returncode == 0, stopped.stdout + stopped.stderr


def _wait_for_new_fault(
    site: Phase8Site,
    *,
    victim: str,
    timeout_s: float = 3.0,
) -> float:
    started = time.monotonic()
    while site.store.snapshot().state is not SiteState.FAULT:
        site.poll_health_once()
        if time.monotonic() - started >= timeout_s:
            raise AssertionError(f"fault for {victim} was not detected within {timeout_s}s")
        time.sleep(0.02)
    return time.monotonic() - started


@pytest.mark.asyncio
@pytest.mark.parametrize("victim", EXPECTED_PROGRAMS)
async def test_a8_09_single_process_fault_stops_admission_without_restart(
    tmp_path: Path,
    victim: str,
) -> None:
    """Each managed process failure creates one durable fault and preserves the remaining pids."""
    with start_phase8_site(tmp_path / victim) as site:
        baseline_pids = site.program_pids()
        task_id: str | None = None
        if victim in {
            "resource-manager",
            "device-manager",
            "task-control",
            "web-gateway",
        }:
            _, submitted = site.submit_move(
                device_id="UAV-001",
                frame_id="map2",
                x=12.0 if victim in {"task-control", "web-gateway"} else 100.0,
                y=5.0,
                speed_mps=1.0 if victim in {"task-control", "web-gateway"} else 0.1,
            )
            task_id = _task_id(submitted)
            site.wait_for_resource("UAV-001", status="OCCUPIED")
        mock_enqueues_before_fault = _metric_value(
            site.metrics("device-manager"),
            "command_platform_mock_enqueues_total",
            default=0.0,
        )

        site.kill_program(victim)
        detection_window_s = _wait_for_new_fault(site, victim=victim)
        assert detection_window_s < 3.0
        fault = site.store.read_fault()
        assert fault is not None
        assert fault.get("program") == victim
        assert fault.get("reason") == "PROCESS_NOT_RUNNING"

        for _ in range(3):
            site.poll_health_once()
            time.sleep(0.03)
        assert site.store.read_fault() == fault
        statuses = site.program_statuses()
        assert statuses[victim] == "EXITED"
        for program in EXPECTED_PROGRAMS:
            if program != victim:
                assert statuses[program] == "RUNNING"
        pids = site.program_pids()
        assert pids[victim] == baseline_pids[victim]
        for program in EXPECTED_PROGRAMS:
            if program != victim:
                assert pids[program] == baseline_pids[program]

        if victim != "task-control":
            _wait_condition(
                lambda: (
                    confirmation
                    if (confirmation := site.store.read_admission_confirmation("task-control"))
                    is not None
                    and confirmation.get("accepting") is False
                    and confirmation.get("state") == "FAULT"
                    else None
                ),
                label="Task Control admission stop confirmation",
            )
        else:
            _wait_condition(
                lambda: (
                    status
                    if (status := site.store.read_status("web-gateway", max_age_s=3.0)) is not None
                    and status.get("site_state") == "FAULT"
                    else None
                ),
                label="Gateway fault observation",
            )

        if victim in {"resource-manager", "device-manager"}:
            with pytest.raises(httpx.HTTPStatusError) as rejected:
                site.submit_move(
                    device_id="ROBOT-001",
                    frame_id="map1",
                    x=11.0,
                    y=10.0,
                    speed_mps=0.2,
                )
            assert rejected.value.response.status_code == 503
            assert rejected.value.response.json()["code"] == "SITE_FAULT"
        elif victim == "task-control":
            response = site.request(
                "POST",
                "/api/v1/tasks",
                payload={
                    "request_id": "phase8-a8-09-task-control",
                    "task_type": "move_to",
                    "params": {
                        "device_id": "ROBOT-001",
                        "target": {
                            "local": {
                                "frame_id": "map1",
                                "x": 11.0,
                                "y": 10.0,
                                "z": 0.0,
                            }
                        },
                        "speed_mps": 0.2,
                    },
                },
            )
            assert response.status_code != 202

        if victim == "device-manager":
            assert task_id is not None
            probe = await probe_resource_summary(
                endpoint=site.endpoint,
                site_id=SITE_ID,
                device_id="UAV-001",
            )
            assert probe.summary_status == _RESOURCE_OCCUPIED
            assert probe.owner_task_id == task_id
            directory = site.request("GET", "/api/v1/devices")
            assert directory.status_code in {502, 503, 504}
            assert (
                _metric_value(
                    site.metrics("web-gateway"),
                    "command_platform_gateway_query_failures_total",
                    labels={"operation": "directory"},
                )
                >= 1.0
            )
        elif victim == "resource-manager":
            devices_response = site.request("GET", "/api/v1/devices")
            assert devices_response.status_code == 200, devices_response.text
            devices_payload = mapping(devices_response.json(), label="devices response")
            raw_devices = devices_payload.get("devices")
            assert isinstance(raw_devices, list)
            device_rows = cast(list[object], raw_devices)
            assert len(device_rows) == 3
            for raw_device in device_rows:
                device = mapping(raw_device, label="device snapshot")
                resource = mapping(device.get("resource"), label="resource snapshot")
                assert resource.get("status") == "UNKNOWN"
            assert (
                _metric_value(
                    site.metrics("web-gateway"),
                    "command_platform_gateway_query_failures_total",
                    labels={"operation": "resource"},
                )
                >= 3.0
            )
        elif victim == "task-control":
            time.sleep(2.5)
            probe = await probe_resource_summary(
                endpoint=site.endpoint,
                site_id=SITE_ID,
                device_id="UAV-001",
            )
            assert probe.summary_status == _RESOURCE_FREE
            metrics = site.metrics("device-manager")
            assert (
                _metric_value(
                    metrics,
                    "command_platform_mock_stops_total",
                    labels={"outcome": "succeeded"},
                )
                >= 1.0
            )
        elif victim == "web-gateway":
            probe = await probe_resource_summary(
                endpoint=site.endpoint,
                site_id=SITE_ID,
                device_id="UAV-001",
            )
            assert probe.summary_status == _RESOURCE_OCCUPIED
            deadline = time.monotonic() + 4.0
            while True:
                completed = await probe_resource_summary(
                    endpoint=site.endpoint,
                    site_id=SITE_ID,
                    device_id="UAV-001",
                )
                if completed.summary_status == _RESOURCE_FREE:
                    break
                if time.monotonic() >= deadline:
                    raise AssertionError("downstream operation did not finish after Gateway fault")
                await asyncio.sleep(0.05)

        if victim != "device-manager":
            assert (
                _metric_value(
                    site.metrics("device-manager"),
                    "command_platform_mock_enqueues_total",
                    default=0.0,
                )
                == mock_enqueues_before_fault
            )
        report = site.report()
        assert report["fault"] is not None
        assert cast(Mapping[str, object], report["pids"])[victim] == baseline_pids[victim]


def _json_log_events(text: str) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            raw: object = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(raw, dict):
            continue
        candidate = cast(dict[str, object], raw)
        if {"timestamp", "level", "service", "message"} <= set(candidate):
            events.append(candidate)
    return events


def test_p8_03_internal_metrics_and_correlated_logs_cover_success_and_conflict(
    tmp_path: Path,
) -> None:
    """One success and one device conflict correlate across REST, task, Goal, Claim, and Mock."""
    with start_phase8_site(tmp_path) as site:
        _, first_body = site.submit_move(
            device_id="UAV-001",
            frame_id="map2",
            x=10.5,
            y=5.0,
            speed_mps=1.0,
        )
        first_task_id = _task_id(first_body)
        site.wait_for_task(first_task_id, {"SUCCEEDED"})
        site.wait_for_resource("UAV-001", status="FREE")

        active_request_id, active_body = site.submit_move(
            device_id="UAV-001",
            frame_id="map2",
            x=100.0,
            y=5.0,
            speed_mps=0.1,
        )
        active_task_id = _task_id(active_body)
        site.wait_for_resource("UAV-001", status="OCCUPIED")
        duplicate = site.request(
            "POST",
            "/api/v1/tasks",
            payload={
                "request_id": active_request_id,
                "task_type": "move_to",
                "params": {
                    "device_id": "UAV-001",
                    "target": {
                        "local": {
                            "frame_id": "map2",
                            "x": 100.0,
                            "y": 5.0,
                            "z": 0.0,
                        }
                    },
                    "speed_mps": 0.1,
                },
            },
        )
        assert duplicate.status_code == 202
        assert _task_id(duplicate.json()) == active_task_id
        conflict = site.request(
            "POST",
            "/api/v1/tasks",
            payload={
                "request_id": active_request_id,
                "task_type": "move_to",
                "params": {
                    "device_id": "UAV-001",
                    "target": {
                        "local": {
                            "frame_id": "map2",
                            "x": 90.0,
                            "y": 5.0,
                            "z": 0.0,
                        }
                    },
                    "speed_mps": 0.1,
                },
            },
        )
        assert conflict.status_code == 409

        competing_request_id, competing_body = site.submit_move(
            device_id="UAV-001",
            frame_id="map2",
            x=50.0,
            y=5.0,
            speed_mps=1.0,
        )
        competing_task_id = _task_id(competing_body)
        failed = site.wait_for_task(competing_task_id, {"FAILED"})
        assert mapping(failed["summary"], label="competing summary").get("reason") == "DEVICE_BUSY"
        assert competing_request_id != active_request_id

        canceled = site.request(
            "POST",
            f"/api/v1/tasks/{active_task_id}/cancel",
        )
        assert canceled.status_code == 200
        site.wait_for_task(active_task_id, {"CANCELED"})
        site.wait_for_resource("UAV-001", status="FREE")

        task_control_metrics = site.metrics("task-control")
        assert (
            _metric_value(
                task_control_metrics,
                "command_platform_task_submissions_total",
                labels={"outcome": "registered"},
            )
            >= 3.0
        )
        assert (
            _metric_value(
                task_control_metrics,
                "command_platform_task_submissions_total",
                labels={"outcome": "duplicate"},
            )
            >= 1.0
        )
        assert (
            _metric_value(
                task_control_metrics,
                "command_platform_task_submissions_total",
                labels={"outcome": "conflict"},
            )
            >= 1.0
        )
        assert _metric_value(task_control_metrics, "command_platform_active_tasks") == 0.0

        resource_metrics = site.metrics("resource-manager")
        assert (
            _metric_value(
                resource_metrics,
                "command_platform_resource_operations_total",
                labels={"operation": "acquire", "outcome": "BUSY"},
            )
            >= 1.0
        )
        assert _metric_value(resource_metrics, "command_platform_active_claims") == 0.0

        device_metrics = site.metrics("device-manager")
        assert (
            _metric_value(
                device_metrics,
                "command_platform_mock_enqueues_total",
            )
            == 2.0
        )
        assert (
            _metric_value(
                device_metrics,
                "command_platform_mock_stops_total",
                labels={"outcome": "succeeded"},
            )
            >= 1.0
        )
        assert (
            _metric_value(
                device_metrics,
                "command_platform_mock_stops_total",
                labels={"outcome": "canceled"},
            )
            >= 1.0
        )

        gateway_metrics = site.metrics("web-gateway")
        assert (
            _metric_value(
                gateway_metrics,
                "command_platform_gateway_task_operations_total",
                labels={"operation": "submit", "outcome": "returned"},
            )
            >= 4.0
        )

        gateway_logs = _json_log_events(site.worker_log("web-gateway"))
        gateway_submit = next(
            event
            for event in gateway_logs
            if event.get("event") == "gateway_task_submit"
            and event.get("request_id") == active_request_id
            and event.get("task_id") == active_task_id
        )
        assert gateway_submit["outcome"] == "returned"

        task_logs = _json_log_events(site.worker_log("task-control"))
        registered = next(
            event
            for event in task_logs
            if event.get("event") == "task_registered"
            and event.get("request_id") == active_request_id
        )
        assert registered["task_id"] == active_task_id
        accepted = next(
            event
            for event in task_logs
            if event.get("event") == "task_goal_accepted" and event.get("task_id") == active_task_id
        )
        goal_id = require_str(accepted.get("goal_id"), "goal_id")
        terminal = next(
            event
            for event in task_logs
            if event.get("event") == "task_terminal" and event.get("task_id") == active_task_id
        )
        assert terminal["status"] == "CANCELED"

        device_logs = _json_log_events(site.worker_log("device-manager"))
        enqueued = next(
            event
            for event in device_logs
            if event.get("event") == "mock_enqueued" and event.get("task_id") == active_task_id
        )
        assert enqueued["goal_id"] == goal_id
        assert enqueued["claim_id"] == goal_id
        assert enqueued["device_id"] == "UAV-001"
        stopped = next(
            event
            for event in device_logs
            if event.get("event") == "mock_stop_confirmed" and event.get("goal_id") == goal_id
        )
        assert stopped["outcome"] == "canceled"

        resource_logs = _json_log_events(site.worker_log("resource-manager"))
        acquired = next(
            event
            for event in resource_logs
            if event.get("event") == "resource_operation"
            and event.get("operation") == "acquire"
            and event.get("outcome") == "GRANTED"
            and event.get("task_id") == active_task_id
        )
        assert acquired["claim_id"] == goal_id
        assert acquired["device_id"] == "UAV-001"
        released = next(
            event
            for event in resource_logs
            if event.get("event") == "resource_operation"
            and event.get("operation") == "release"
            and event.get("outcome") == "RELEASED"
            and event.get("task_id") == active_task_id
        )
        assert released["claim_id"] == goal_id

        for role in ("resource-manager", "task-control", "web-gateway"):
            log_text = site.worker_log(role)
            lowered = log_text.lower()
            assert "begin private key" not in lowered
            assert "begin rsa private key" not in lowered
            assert "authorization:" not in lowered
            assert "bearer " not in lowered
