"""Delivered-bundle browser, stop, restart and process-exit acceptance."""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import cast

import httpx
import pytest

from tests.support.phase8_browser import compact_report, run_browser_acceptance
from tests.support.phase8_bundle import (
    EXPECTED_PROGRAMS,
    BundleAcceptanceError,
    ensure_bundle_image,
    load_bundle_metadata,
    parse_metric,
    require_success,
    run_command,
    start_bundle_site,
)

pytestmark = [pytest.mark.integration, pytest.mark.phase8_acceptance]


def _mapping(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise AssertionError(f"{label} must be a mapping")
    return dict(cast(Mapping[str, object], value))


def _combined_output(result: subprocess.CompletedProcess[str]) -> str:
    return result.stdout + "\n" + result.stderr


def _task_evidence(report: Mapping[str, object]) -> dict[str, dict[str, object]]:
    tasks = _mapping(report.get("tasks"), label="browser tasks")
    return {name: _mapping(value, label=f"browser tasks.{name}") for name, value in tasks.items()}


def _json_log_records(text: str) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for line in text.splitlines():
        start = line.find("{")
        if start < 0:
            continue
        try:
            raw: object = json.loads(line[start:])
        except json.JSONDecodeError:
            continue
        if isinstance(raw, Mapping):
            records.append(dict(cast(Mapping[str, object], raw)))
    return records


def _records_where(
    records: list[dict[str, object]],
    **expected: object,
) -> list[dict[str, object]]:
    return [
        record
        for record in records
        if all(record.get(key) == value for key, value in expected.items())
    ]


def _submission_payload(task_id: str) -> dict[str, object]:
    return {
        "request_id": task_id,
        "task_type": "move_to",
        "params": {
            "device_id": "UAV-001",
            "target": {"local": {"frame_id": "map2", "x": 35.0, "y": 35.0, "z": 0.0}},
            "speed_mps": 1.0,
        },
    }


@pytest.mark.filterwarnings("ignore:record_property is incompatible with junit_family 'xunit2'")
def test_a8_03_to_a8_06_delivered_bundle_browser_metrics_and_logs(
    phase8_bundle_dir: Path,
    tmp_path: Path,
    record_property: Callable[[str, object], None],
) -> None:
    """Run the external browser suite on a real bundle and verify internal evidence."""
    metadata = load_bundle_metadata(phase8_bundle_dir)
    ensure_bundle_image(metadata)
    with start_bundle_site(
        phase8_bundle_dir,
        tmp_path / "site",
        project_name="p8-a8-03",
    ) as site:
        assert site.container_state() == "running"
        statuses = site.supervisor_statuses()
        assert statuses == {program: "RUNNING" for program in EXPECTED_PROGRAMS}
        published = require_success(
            run_command(
                [
                    "docker",
                    "inspect",
                    "--format",
                    "{{json .NetworkSettings.Ports}}",
                    site.container_id(),
                ]
            ),
            label="published port map",
        )
        assert json.loads(published.stdout) == {
            "8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(site.port)}]
        }
        for path in (
            "/api/v1/frames",
            "/api/v1/devices",
            "/api/v1/task-types",
            "/api/v1/tasks",
        ):
            response = site.request("GET", path)
            assert response.status_code == 200, response.text

        device_manager_before = site.metrics("device-manager")
        task_control_before = site.metrics("task-control")
        resource_manager_before = site.metrics("resource-manager")
        enqueues_before = parse_metric(
            device_manager_before,
            "command_platform_mock_enqueues_total",
            default=0.0,
        )
        registered_before = parse_metric(
            task_control_before,
            "command_platform_task_submissions_total",
            labels={"outcome": "registered"},
            default=0.0,
        )
        granted_before = parse_metric(
            resource_manager_before,
            "command_platform_resource_operations_total",
            labels={"operation": "acquire", "outcome": "GRANTED"},
            default=0.0,
        )
        busy_before = parse_metric(
            resource_manager_before,
            "command_platform_resource_operations_total",
            labels={"operation": "acquire", "outcome": "BUSY"},
            default=0.0,
        )

        report = run_browser_acceptance(
            site.url,
            "local",
            report_path=tmp_path / "browser-report.json",
            junit_path=tmp_path / "browser-junit.xml",
            timeout_s=300.0,
        )
        assert report.get("scenario") == "delivered_bundle_browser_flow"
        assert report.get("expected_enqueues") == 4
        assert report.get("expected_registered_submissions") == 5
        assert report.get("external_requests") == []
        reconnect = _mapping(report.get("reconnect"), label="reconnect")
        assert reconnect.get("posts_after_reload") == 0
        assert reconnect.get("recovered") is True

        device_manager_after = site.metrics("device-manager")
        task_control_after = site.metrics("task-control")
        resource_manager_after = site.metrics("resource-manager")
        enqueues_delta = (
            parse_metric(
                device_manager_after,
                "command_platform_mock_enqueues_total",
                default=0.0,
            )
            - enqueues_before
        )
        registered_delta = (
            parse_metric(
                task_control_after,
                "command_platform_task_submissions_total",
                labels={"outcome": "registered"},
                default=0.0,
            )
            - registered_before
        )
        granted_delta = (
            parse_metric(
                resource_manager_after,
                "command_platform_resource_operations_total",
                labels={"operation": "acquire", "outcome": "GRANTED"},
                default=0.0,
            )
            - granted_before
        )
        busy_delta = (
            parse_metric(
                resource_manager_after,
                "command_platform_resource_operations_total",
                labels={"operation": "acquire", "outcome": "BUSY"},
                default=0.0,
            )
            - busy_before
        )
        assert enqueues_delta == 4
        assert registered_delta == 5
        assert granted_delta == 4
        assert busy_delta == 1
        assert (
            parse_metric(
                resource_manager_after,
                "command_platform_active_claims",
            )
            == 0.0
        )

        logs = site.logs()
        lowered = logs.lower()
        assert "-----begin" not in lowered
        assert "authorization:" not in lowered
        assert "bearer " not in lowered
        records = _json_log_records(logs)
        tasks = _task_evidence(report)
        assert len(tasks) == 4
        for name, task in tasks.items():
            task_id = cast(str, task["task_id"])
            request_id = cast(str, task["request_id"])
            registrations = _records_where(
                records,
                event="task_registered",
                task_id=task_id,
            )
            assert len(registrations) == 1, name
            assert registrations[0].get("request_id") == request_id

            enqueues = _records_where(
                records,
                event="mock_enqueued",
                task_id=task_id,
            )
            assert len(enqueues) == 1, name
            goal_id = cast(str, enqueues[0].get("goal_id"))
            claim_id = cast(str, enqueues[0].get("claim_id"))
            assert goal_id
            assert claim_id == goal_id
            assert (
                len(
                    _records_where(
                        records,
                        event="resource_operation",
                        operation="acquire",
                        outcome="GRANTED",
                        task_id=task_id,
                        claim_id=claim_id,
                    )
                )
                == 1
            )
            assert (
                len(
                    _records_where(
                        records,
                        event="resource_operation",
                        operation="release",
                        outcome="RELEASED",
                        task_id=task_id,
                        claim_id=claim_id,
                    )
                )
                == 1
            )
            stops = _records_where(
                records,
                event="mock_stop_confirmed",
                task_id=task_id,
            )
            assert len(stops) == 1, name
            expected_outcome = "canceled" if name == "cancel" else "succeeded"
            assert stops[0].get("outcome") == expected_outcome

        conflict = _mapping(tasks["cancel"].get("conflict"), label="conflict")
        conflict_task_id = cast(str, conflict["task_id"])
        conflict_request_id = cast(str, conflict["request_id"])
        conflict_registrations = _records_where(
            records,
            event="task_registered",
            task_id=conflict_task_id,
        )
        assert len(conflict_registrations) == 1
        assert conflict_registrations[0].get("request_id") == conflict_request_id
        assert (
            _records_where(
                records,
                event="mock_enqueued",
                task_id=conflict_task_id,
            )
            == []
        )
        assert (
            len(
                _records_where(
                    records,
                    event="resource_operation",
                    operation="acquire",
                    outcome="BUSY",
                    task_id=conflict_task_id,
                )
            )
            == 1
        )

        evidence = {
            "browser_report": compact_report(report),
            "metrics": {
                "enqueues_delta": enqueues_delta,
                "registered_delta": registered_delta,
                "acquire_granted_delta": granted_delta,
                "acquire_busy_delta": busy_delta,
                "active_claims": 0,
            },
            "log_records": len(records),
            "log_correlation": "all five registered tasks trace to terminal or BUSY outcome",
            "secret_markers_found": False,
        }
        record_property(
            "phase8_isolated_browser_evidence_json", json.dumps(evidence, sort_keys=True)
        )


def test_a8_07_delivered_bundle_active_stop_and_clean_restart(
    phase8_bundle_dir: Path,
    tmp_path: Path,
) -> None:
    """A8-07: draining blocks stop, cancellation drains, then restart is a new idle site."""
    metadata = load_bundle_metadata(phase8_bundle_dir)
    ensure_bundle_image(metadata)
    with start_bundle_site(
        phase8_bundle_dir,
        tmp_path / "site",
        project_name="p8-a8-07",
    ) as site:
        _, submitted = site.submit_move(
            device_id="UAV-001",
            frame_id="map2",
            x=30.0,
            y=5.0,
            speed_mps=0.1,
        )
        task_id = cast(str, _mapping(submitted.get("summary"), label="task summary")["task_id"])
        site.wait_for_task(task_id, "RUNNING")
        site.wait_for_resource(
            "UAV-001",
            status="OCCUPIED",
            owner_task_id=task_id,
            ref_count=1,
        )

        paused = site.stop_site(timeout=30.0)
        assert paused.returncode != 0
        paused_output = _combined_output(paused)
        assert "not idle" in paused_output
        assert "OCCUPIED" in paused_output or "RUNNING" in paused_output
        assert site.container_state() == "running"
        assert all(status == "RUNNING" for status in site.supervisor_statuses().values())

        draining = site.status(wait_seconds=0)
        assert draining.returncode != 0
        assert "DRAINING" in _combined_output(draining)
        with pytest.raises(httpx.HTTPStatusError) as closing:
            site.submit_move(
                device_id="UAV-001",
                frame_id="map2",
                x=31.0,
                y=5.0,
                speed_mps=0.1,
            )
        assert closing.value.response.status_code == 503
        assert closing.value.response.json().get("code") == "SERVER_CLOSING"

        canceled = site.request("POST", f"/api/v1/tasks/{task_id}/cancel")
        assert canceled.status_code == 200, canceled.text
        site.wait_for_task(task_id, "CANCELED", timeout_s=20.0)
        site.wait_for_resource("UAV-001", status="FREE")
        site.wait_until(
            lambda: (
                True
                if parse_metric(
                    site.metrics("task-control"),
                    "command_platform_active_tasks",
                    default=0.0,
                )
                == 0.0
                else None
            ),
            timeout_s=15.0,
            label="Task Control active task drain",
        )

        stopped = site.stop_site(timeout=150.0)
        require_success(stopped, label="orderly stop-site")
        assert "stop-site completed" in _combined_output(stopped)
        assert site.container_state() == "exited"
        site.compose_down()
        assert site.container_ids() == []

        site.start()
        tasks = _mapping(site.get_json("/api/v1/tasks"), label="empty tasks")
        assert tasks.get("tasks") == []
        devices = _mapping(site.get_json("/api/v1/devices"), label="fresh devices")
        raw_devices = cast(list[object], devices.get("devices"))
        assert len(raw_devices) == 3
        for raw_device in raw_devices:
            device = _mapping(raw_device, label="fresh device")
            assert device.get("resource") == {"status": "FREE"}


@pytest.mark.parametrize("program", EXPECTED_PROGRAMS)
@pytest.mark.filterwarnings("ignore:record_property is incompatible with junit_family 'xunit2'")
def test_a8_09_delivered_bundle_process_exit_variant(
    phase8_bundle_dir: Path,
    tmp_path: Path,
    program: str,
    record_property: Callable[[str, object], None],
) -> None:
    """A8-09: each core process exits once in its own bundle deployment."""
    metadata = load_bundle_metadata(phase8_bundle_dir)
    ensure_bundle_image(metadata)
    with start_bundle_site(
        phase8_bundle_dir,
        tmp_path / "site",
        project_name=f"p8-a8-09-{program}",
    ) as site:
        _, submitted = site.submit_move(
            device_id="UAV-001",
            frame_id="map2",
            x=30.0,
            y=5.0,
            speed_mps=0.1,
        )
        task_id = cast(str, _mapping(submitted.get("summary"), label="task summary")["task_id"])
        site.wait_for_task(task_id, "RUNNING")
        site.wait_for_resource(
            "UAV-001",
            status="OCCUPIED",
            owner_task_id=task_id,
            ref_count=1,
        )
        initial_pids = {name: site.supervisor_pid(name) for name in EXPECTED_PROGRAMS}
        assert (
            parse_metric(
                site.metrics("resource-manager"),
                "command_platform_active_claims",
            )
            == 1.0
        )
        assert (
            parse_metric(
                site.metrics("device-manager"),
                "command_platform_mock_enqueues_total",
                default=0.0,
            )
            == 1.0
        )

        site.kill_pid(initial_pids[program])
        exited_state = site.wait_for_program_state(
            program,
            {"EXITED", "STOPPED", "FATAL", "BACKOFF"},
            timeout_s=15.0,
        )
        statuses_after = site.supervisor_statuses()
        assert statuses_after[program] != "RUNNING"
        for other in EXPECTED_PROGRAMS:
            if other == program:
                continue
            assert statuses_after[other] == "RUNNING"
            assert site.supervisor_pid(other) == initial_pids[other]

        first_health = site.compose_exec(["/opt/platform/bin/check-site"])
        assert first_health.returncode != 0
        assert "site fault" in _combined_output(first_health).lower()
        second_health = site.compose_exec(["/opt/platform/bin/check-site"])
        assert second_health.returncode != 0
        assert "site fault already recorded" in _combined_output(second_health)
        fault_status = site.status(wait_seconds=0)
        assert fault_status.returncode != 0
        assert "FAULT" in _combined_output(fault_status)
        assert site.container_state() == "running"

        poll_deadline = time.monotonic() + 1.0
        while time.monotonic() < poll_deadline:
            observed = site.supervisor_statuses()
            assert observed[program] != "RUNNING"
            assert all(
                observed[other] == "RUNNING" for other in EXPECTED_PROGRAMS if other != program
            )
            time.sleep(0.05)

        request_id = "f0000000-0000-4000-8000-000000000000"
        response_status: int | None = None
        try:
            response = site.request(
                "POST",
                "/api/v1/tasks",
                payload=_submission_payload(request_id),
                timeout=3.0,
            )
        except httpx.HTTPError:
            pass
        else:
            response_status = response.status_code
            assert response_status != 202

        enqueues_after: float | None = None
        if program != "device-manager":
            enqueues_after = parse_metric(
                site.metrics("device-manager"),
                "command_platform_mock_enqueues_total",
                default=0.0,
            )
            assert enqueues_after == 1.0

        active_claims_after: float | None = None
        if program == "resource-manager":
            with pytest.raises(BundleAcceptanceError):
                site.metrics("resource-manager")
        else:
            active_claims_after = parse_metric(
                site.metrics("resource-manager"),
                "command_platform_active_claims",
            )
            assert active_claims_after == 1.0

        evidence = {
            "program": program,
            "killed_pid": initial_pids[program],
            "exited_state": exited_state,
            "remaining_processes_unchanged": True,
            "fault_persisted": True,
            "new_task_status_code": response_status,
            "new_enqueue_count": enqueues_after,
            "resource_manager_observable": program != "resource-manager",
            "active_claims_after": active_claims_after,
        }
        record_property("a8_09_variant_json", json.dumps(evidence, sort_keys=True))
