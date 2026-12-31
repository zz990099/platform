"""A7-10 real-time soak against one delivered Mock site image."""

from __future__ import annotations

import asyncio
import contextlib
import csv
import hashlib
import json
import math
import os
import platform
import re
import signal
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from tests.integration.phase7 import test_mixed_run as phase7
from tests.integration.phase7.observations import collect_run_metadata, write_json_atomic
from tests.support.observability import assert_sanitized
from tests.support.phase8_bundle import (
    EXPECTED_PROGRAMS,
    BundleAcceptanceError,
    BundleMetadata,
    Phase8BundleSite,
    ensure_bundle_image,
    load_bundle_metadata,
    parse_metric,
    require_success,
    start_bundle_site,
)

ROOT = Path(__file__).resolve().parents[3]
pytestmark = [pytest.mark.integration, pytest.mark.phase8_acceptance]

SOAK_DURATION_S = phase7.SOAK_DURATION_S
SAMPLE_INTERVAL_S = phase7.SAMPLE_INTERVAL_S
SEGMENT_DURATION_S = phase7.SEGMENT_DURATION_S
SEGMENT_COUNT = phase7.SEGMENT_COUNT
TASK_CATEGORIES = phase7.TASK_CATEGORIES
ACTIVE_TASK_STATUSES = phase7.ACTIVE_TASK_STATUSES
RETENTION_WAIT_S = 62.0
ALLOWED_POST_IMAGE_CHANGES = frozenset(
    {
        "README.md",
        "docs/stage2/README.md",
        "docs/stage2/records/phase0/00.phase0-record.md",
        "tests/integration/phase8/test_image_soak.py",
        "tests/quality/test_phase8_image_soak.py",
    }
)

EXPECTED_ENQUEUES = 1 + SEGMENT_COUNT * 4
EXPECTED_CONFLICTS = SEGMENT_COUNT
EXPECTED_SUBMISSIONS = 1 + SEGMENT_COUNT * 5
EXPECTED_SUCCEEDED_STOPS = 1 + SEGMENT_COUNT * 3
EXPECTED_CANCELED_STOPS = SEGMENT_COUNT
EXPECTED_GRANTED_ACQUIRES = 1 + SEGMENT_COUNT * 4
EXPECTED_BUSY_ACQUIRES = SEGMENT_COUNT
EXPECTED_RELEASES = 1 + SEGMENT_COUNT * 4

SAMPLE_FIELDS = (
    "sample_index",
    "phase",
    "relative_s",
    "active_tasks",
    "retained_tasks",
    "occupied_resources",
    "all_programs_running",
    "device_enqueues_total",
    "mock_stops_succeeded",
    "mock_stops_canceled",
    "mock_stops_aborted",
    "mock_stops_unconfirmed",
    "mock_stops_unknown",
    "resource_acquire_granted",
    "resource_acquire_busy",
    "resource_release_released",
    "active_resources",
    "active_claims",
    "pending_claims",
    "task_submissions_registered",
    "gateway_submit_returned",
    "gateway_query_failures",
    "task_result_wait_failures",
    "ws_active_connections",
    "ws_sender_tasks",
    "ws_queued_frames",
    "ws_max_queue_depth",
    "sample_error",
)

_METRIC_LINE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+([-+0-9.eE]+)$")


@dataclass(slots=True)
class _BrowserExecution:
    observation_started_monotonic: float
    browser_exit_monotonic: float
    browser_pid: int


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def metric_sum(text: str, name: str) -> float:
    total = 0.0
    for line in text.splitlines():
        match = _METRIC_LINE.match(line)
        if match is not None and match.group(1) == name:
            total += float(match.group(3))
    return total


def _json_mapping(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise BundleAcceptanceError(f"{label} must be a JSON object")
    raw = cast(Mapping[object, object], value)
    result: dict[str, object] = {}
    for key, item in raw.items():
        if not isinstance(key, str):
            raise BundleAcceptanceError(f"{label} keys must be strings")
        result[key] = item
    return result


def _json_list_mappings(value: object, *, label: str) -> list[dict[str, object]]:
    if not isinstance(value, list):
        raise BundleAcceptanceError(f"{label} must be a JSON array")
    result: list[dict[str, object]] = []
    for index, item in enumerate(cast(list[object], value)):
        result.append(_json_mapping(item, label=f"{label}[{index}]"))
    return result


def _string_value(item: Mapping[str, object], key: str) -> str | None:
    value = item.get(key)
    return value if isinstance(value, str) else None


def _number_value(item: Mapping[str, object], key: str) -> float | None:
    value = item.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _int_value(item: Mapping[str, object], key: str) -> int | None:
    value = item.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _read_json_object(path: Path) -> dict[str, object]:
    return _json_mapping(json.loads(path.read_text(encoding="utf-8")), label=path.name)


def _events_named(
    events: Sequence[Mapping[str, object]],
    name: str,
) -> list[Mapping[str, object]]:
    return [event for event in events if event.get("event") == name]


def _tail_text(path: Path, *, lines: int = 100) -> str:
    if not path.is_file():
        return f"{path.name} was not created"
    content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(content[-lines:])


def _git_output(*arguments: str) -> str:
    result = subprocess.run(
        ["git", *arguments],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise BundleAcceptanceError(
            f"git {' '.join(arguments)} exited {result.returncode}: {result.stderr.strip()}"
        )
    return result.stdout.strip()


def _verify_image_source(
    metadata: BundleMetadata,
    run_metadata: Mapping[str, object],
) -> list[str]:
    current = _string_value(run_metadata, "candidate_commit")
    assert current is not None
    if current == metadata.source_commit:
        return []
    ancestor = subprocess.run(
        ["git", "merge-base", "--is-ancestor", metadata.source_commit, current],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if ancestor.returncode != 0:
        raise BundleAcceptanceError(
            "bundle source commit is not an ancestor of the external soak harness"
        )
    changed = sorted(
        _git_output("diff", "--name-only", metadata.source_commit, current).splitlines()
    )
    unexpected = sorted(set(changed) - ALLOWED_POST_IMAGE_CHANGES)
    if unexpected:
        raise BundleAcceptanceError(
            f"files outside the external soak harness changed after image build: {unexpected!r}"
        )
    return changed


def _metric_int(
    text: str,
    name: str,
    *,
    labels: Mapping[str, str] | None = None,
    default: float = 0.0,
) -> int:
    return round(parse_metric(text, name, labels=labels, default=default))


def _read_metrics(site: Phase8BundleSite) -> dict[str, str]:
    return {
        role: site.metrics(role)
        for role in ("resource-manager", "device-manager", "task-control", "web-gateway")
    }


async def _collect_snapshot(
    site: Phase8BundleSite,
    client: httpx.AsyncClient,
) -> dict[str, object]:
    tasks_response = await client.get("/api/v1/tasks", timeout=10.0)
    tasks_response.raise_for_status()
    tasks_payload = _json_mapping(tasks_response.json(), label="tasks response")
    tasks = _json_list_mappings(tasks_payload.get("tasks"), label="tasks")
    active_tasks = 0
    for index, task in enumerate(tasks):
        status = _string_value(task, "status")
        if status is None:
            raise BundleAcceptanceError(f"tasks[{index}].status is missing")
        if status in ACTIVE_TASK_STATUSES:
            active_tasks += 1

    devices_response = await client.get("/api/v1/devices", timeout=10.0)
    devices_response.raise_for_status()
    devices_payload = _json_mapping(devices_response.json(), label="devices response")
    devices = _json_list_mappings(devices_payload.get("devices"), label="devices")
    occupied_resources = 0
    for index, device in enumerate(devices):
        resource = _json_mapping(device.get("resource"), label=f"devices[{index}].resource")
        if resource.get("status") == "OCCUPIED":
            occupied_resources += 1

    metric_texts, statuses = await asyncio.gather(
        asyncio.to_thread(_read_metrics, site),
        asyncio.to_thread(site.supervisor_statuses),
    )
    resource_manager = metric_texts["resource-manager"]
    device_manager = metric_texts["device-manager"]
    task_control = metric_texts["task-control"]
    gateway = metric_texts["web-gateway"]
    return {
        "active_tasks": active_tasks,
        "retained_tasks": len(tasks),
        "occupied_resources": occupied_resources,
        "all_programs_running": all(
            statuses.get(program) == "RUNNING" for program in EXPECTED_PROGRAMS
        ),
        "device_enqueues_total": _metric_int(
            device_manager,
            "command_platform_mock_enqueues_total",
        ),
        "mock_stops_succeeded": _metric_int(
            device_manager,
            "command_platform_mock_stops_total",
            labels={"outcome": "succeeded"},
        ),
        "mock_stops_canceled": _metric_int(
            device_manager,
            "command_platform_mock_stops_total",
            labels={"outcome": "canceled"},
        ),
        "mock_stops_aborted": _metric_int(
            device_manager,
            "command_platform_mock_stops_total",
            labels={"outcome": "aborted"},
        ),
        "mock_stops_unconfirmed": _metric_int(
            device_manager,
            "command_platform_mock_stops_total",
            labels={"outcome": "unconfirmed"},
        ),
        "mock_stops_unknown": _metric_int(
            device_manager,
            "command_platform_mock_stops_total",
            labels={"outcome": "unknown"},
        ),
        "resource_acquire_granted": _metric_int(
            resource_manager,
            "command_platform_resource_operations_total",
            labels={"operation": "acquire", "outcome": "GRANTED"},
        ),
        "resource_acquire_busy": _metric_int(
            resource_manager,
            "command_platform_resource_operations_total",
            labels={"operation": "acquire", "outcome": "BUSY"},
        ),
        "resource_release_released": _metric_int(
            resource_manager,
            "command_platform_resource_operations_total",
            labels={"operation": "release", "outcome": "RELEASED"},
        ),
        "active_resources": _metric_int(resource_manager, "command_platform_active_resources"),
        "active_claims": _metric_int(resource_manager, "command_platform_active_claims"),
        "pending_claims": _metric_int(
            device_manager,
            "command_platform_device_manager_pending_claims",
        ),
        "task_submissions_registered": _metric_int(
            task_control,
            "command_platform_task_submissions_total",
            labels={"outcome": "registered"},
        ),
        "gateway_submit_returned": _metric_int(
            gateway,
            "command_platform_gateway_task_operations_total",
            labels={"operation": "submit", "outcome": "returned"},
        ),
        "gateway_query_failures": round(
            metric_sum(gateway, "command_platform_gateway_query_failures_total")
        ),
        "task_result_wait_failures": round(
            metric_sum(task_control, "command_platform_task_result_wait_failures_total")
        ),
        "ws_active_connections": _metric_int(
            gateway,
            "command_platform_gateway_websocket_connections",
        ),
        "ws_sender_tasks": _metric_int(
            gateway,
            "command_platform_gateway_websocket_sender_tasks",
        ),
        "ws_queued_frames": _metric_int(
            gateway,
            "command_platform_gateway_websocket_queued_frames",
        ),
        "ws_max_queue_depth": _metric_int(
            gateway,
            "command_platform_gateway_websocket_max_queue_depth",
        ),
    }


def _initialize_samples(path: Path) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        csv.DictWriter(handle, fieldnames=SAMPLE_FIELDS).writeheader()


def _append_sample(
    path: Path,
    *,
    sample_index: int,
    phase: str,
    relative_s: float,
    snapshot: Mapping[str, object],
    sample_error: str = "",
) -> None:
    row: dict[str, object] = {
        "sample_index": sample_index,
        "phase": phase,
        "relative_s": round(relative_s, 3),
        "sample_error": sample_error,
    }
    for field in SAMPLE_FIELDS:
        if field not in row:
            row[field] = snapshot.get(field)
    with path.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=SAMPLE_FIELDS, extrasaction="raise")
        writer.writerow(cast(Any, row))


async def _record_sample(
    *,
    site: Phase8BundleSite,
    client: httpx.AsyncClient,
    samples_path: Path,
    sample_index: int,
    phase: str,
    relative_s: float,
) -> tuple[dict[str, object], int]:
    try:
        snapshot = await _collect_snapshot(site, client)
    except Exception as exc:
        _append_sample(
            samples_path,
            sample_index=sample_index,
            phase=phase,
            relative_s=relative_s,
            snapshot={},
            sample_error=f"{type(exc).__name__}: {exc}",
        )
        raise
    _append_sample(
        samples_path,
        sample_index=sample_index,
        phase=phase,
        relative_s=relative_s,
        snapshot=snapshot,
    )
    return snapshot, sample_index + 1


async def _terminate_browser(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(process.wait(), timeout=15.0)
    except TimeoutError:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        await process.wait()


async def _run_browser_and_sample(
    *,
    site: Phase8BundleSite,
    client: httpx.AsyncClient,
    output_dir: Path,
    samples_path: Path,
    run_id: str,
    sample_index: int,
) -> tuple[_BrowserExecution, int]:
    log_path = output_dir / "playwright.log"
    env = os.environ.copy()
    env.update(
        {
            "GATEWAY_URL": site.url,
            "PHASE7_SOAK_OUTPUT_DIR": str(output_dir),
            "PHASE7_RUN_ID": run_id,
            "PLAYWRIGHT_JUNIT_OUTPUT": str(output_dir / "browser-junit.xml"),
            "PLAYWRIGHT_OUTPUT_DIR": str(output_dir / "playwright-artifacts"),
        }
    )
    command = [
        "pnpm",
        "exec",
        "playwright",
        "test",
        "--config",
        "playwright.real.config.ts",
        "e2e-real/phase7-soak.spec.ts",
    ]
    process: asyncio.subprocess.Process | None = None
    exit_task: asyncio.Task[int] | None = None
    try:
        with log_path.open("wb") as log_handle:
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=ROOT / "web",
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=log_handle,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
            exit_task = asyncio.create_task(process.wait())
            preparation_deadline = time.monotonic() + 300.0
            observation_started = 0.0
            while True:
                if exit_task.done():
                    await exit_task
                    raise BundleAcceptanceError(
                        "Playwright exited before A7-10 observation started "
                        f"with status {process.returncode}: {_tail_text(log_path)}"
                    )
                events = phase7.read_soak_events(output_dir / "events.jsonl", allow_partial=True)
                if _events_named(events, "observation_started"):
                    observation_started = time.monotonic()
                    break
                if time.monotonic() >= preparation_deadline:
                    raise TimeoutError("A7-10 observation did not start within 300 seconds")
                await asyncio.sleep(0.5)

            next_sample_s = 0.0
            next_health_check = 0.0
            hard_deadline = observation_started + SOAK_DURATION_S + 600.0
            while True:
                elapsed_s = time.monotonic() - observation_started
                if elapsed_s >= next_sample_s:
                    _, sample_index = await _record_sample(
                        site=site,
                        client=client,
                        samples_path=samples_path,
                        sample_index=sample_index,
                        phase="observation",
                        relative_s=elapsed_s,
                    )
                    next_sample_s += SAMPLE_INTERVAL_S
                if exit_task.done():
                    break
                if time.monotonic() >= next_health_check:
                    statuses = await asyncio.to_thread(site.supervisor_statuses)
                    stopped = [
                        program
                        for program in EXPECTED_PROGRAMS
                        if statuses.get(program) != "RUNNING"
                    ]
                    if stopped:
                        raise BundleAcceptanceError(
                            f"managed site programs exited during A7-10: {', '.join(stopped)}"
                        )
                    next_health_check = time.monotonic() + 5.0
                if time.monotonic() >= hard_deadline:
                    raise TimeoutError(
                        "A7-10 browser exceeded the observation deadline and cleanup allowance"
                    )
                await asyncio.sleep(0.5)

            returncode = await exit_task
            browser_exit = time.monotonic()
            if returncode != 0:
                raise BundleAcceptanceError(
                    f"Playwright A7-10 failed with status {returncode}: {_tail_text(log_path)}"
                )
            _, sample_index = await _record_sample(
                site=site,
                client=client,
                samples_path=samples_path,
                sample_index=sample_index,
                phase="browser_exit",
                relative_s=browser_exit - observation_started,
            )
            return (
                _BrowserExecution(
                    observation_started_monotonic=observation_started,
                    browser_exit_monotonic=browser_exit,
                    browser_pid=process.pid,
                ),
                sample_index,
            )
    except BaseException:
        if exit_task is not None and not exit_task.done():
            exit_task.cancel()
        if process is not None:
            await _terminate_browser(process)
        if exit_task is not None:
            await asyncio.gather(exit_task, return_exceptions=True)
        raise


def _task_evidence(
    events: Sequence[Mapping[str, object]],
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    categories: dict[str, str] = {}
    request_ids: dict[str, str] = {}
    statuses: dict[str, str] = {}
    for event in _events_named(events, "task_submitted"):
        task_id = _string_value(event, "task_id")
        category = _string_value(event, "operation")
        request_id = _string_value(event, "request_id")
        if task_id is None or category is None or request_id is None:
            raise AssertionError(f"incomplete task_submitted event: {event!r}")
        if task_id in categories:
            raise AssertionError(f"duplicate task_submitted for {task_id}")
        categories[task_id] = category
        request_ids[task_id] = request_id
    for event in _events_named(events, "task_completed"):
        task_id = _string_value(event, "task_id")
        status = _string_value(event, "status")
        if task_id is None or status is None:
            raise AssertionError(f"incomplete task_completed event: {event!r}")
        if task_id in statuses:
            raise AssertionError(f"duplicate task_completed for {task_id}")
        if task_id not in categories:
            raise AssertionError(f"task_completed has unknown task {task_id}")
        statuses[task_id] = status
    if set(categories) != set(statuses):
        raise AssertionError("every submitted task must have exactly one completion event")
    return categories, request_ids, statuses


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
    records: Sequence[Mapping[str, object]],
    **expected: object,
) -> list[Mapping[str, object]]:
    return [
        record
        for record in records
        if all(record.get(key) == value for key, value in expected.items())
    ]


def _validate_logs(
    logs: str,
    *,
    categories: Mapping[str, str],
    request_ids: Mapping[str, str],
) -> dict[str, int]:
    lowered = logs.lower()
    assert "-----begin" not in lowered
    assert "authorization:" not in lowered
    assert "bearer " not in lowered
    records = _json_log_records(logs)
    expected_tasks = set(categories)
    assert not _records_where(records, event="gateway_query_failure")
    assert not _records_where(records, event="device_claim_operation_failed")
    assert not _records_where(records, event="mock_stop_unconfirmed")

    for task_id, category in categories.items():
        registrations = _records_where(records, event="task_registered", task_id=task_id)
        assert len(registrations) == 1, task_id
        assert registrations[0].get("request_id") == request_ids[task_id]
        enqueues = _records_where(records, event="mock_enqueued", task_id=task_id)
        stops = _records_where(records, event="mock_stop_confirmed", task_id=task_id)
        acquires = [
            record
            for record in _records_where(records, event="resource_operation", task_id=task_id)
            if record.get("operation") == "acquire"
        ]
        releases = [
            record
            for record in _records_where(records, event="resource_operation", task_id=task_id)
            if record.get("operation") == "release"
        ]
        if category == "conflict":
            assert enqueues == []
            assert stops == []
            assert len(acquires) == 1
            assert acquires[0].get("outcome") == "BUSY"
            assert releases == []
            continue
        assert len(enqueues) == 1, task_id
        claim_id = enqueues[0].get("claim_id")
        assert isinstance(claim_id, str) and claim_id
        assert len(stops) == 1, task_id
        expected_outcome = "canceled" if category == "cancel" else "succeeded"
        assert stops[0].get("outcome") == expected_outcome
        assert len(acquires) == 1
        assert acquires[0].get("outcome") == "GRANTED"
        assert acquires[0].get("claim_id") == claim_id
        assert len(releases) == 1
        assert releases[0].get("outcome") == "RELEASED"
        assert releases[0].get("claim_id") == claim_id

    event_task_ids = {
        task_id
        for record in records
        for task_id in (record.get("task_id"),)
        if isinstance(task_id, str)
    }
    assert event_task_ids == expected_tasks
    assert len(_records_where(records, event="task_registered")) == EXPECTED_SUBMISSIONS
    assert len(_records_where(records, event="mock_enqueued")) == EXPECTED_ENQUEUES
    assert len(_records_where(records, event="mock_stop_confirmed")) == EXPECTED_ENQUEUES
    assert (
        len(
            [
                record
                for record in _records_where(records, event="resource_operation")
                if record.get("operation") == "acquire" and record.get("outcome") == "GRANTED"
            ]
        )
        == EXPECTED_GRANTED_ACQUIRES
    )
    assert (
        len(
            [
                record
                for record in _records_where(records, event="resource_operation")
                if record.get("operation") == "acquire" and record.get("outcome") == "BUSY"
            ]
        )
        == EXPECTED_BUSY_ACQUIRES
    )
    assert (
        len(
            [
                record
                for record in _records_where(records, event="resource_operation")
                if record.get("operation") == "release" and record.get("outcome") == "RELEASED"
            ]
        )
        == EXPECTED_RELEASES
    )
    returned_submits = [
        record
        for record in _records_where(
            records,
            event="gateway_task_operation",
            operation="submit",
            outcome="returned",
        )
    ]
    assert len(returned_submits) == EXPECTED_SUBMISSIONS
    return {
        "json_records": len(records),
        "task_registered": EXPECTED_SUBMISSIONS,
        "mock_enqueued": EXPECTED_ENQUEUES,
        "mock_stop_confirmed": EXPECTED_ENQUEUES,
        "resource_granted": EXPECTED_GRANTED_ACQUIRES,
        "resource_busy": EXPECTED_BUSY_ACQUIRES,
        "resource_released": EXPECTED_RELEASES,
        "gateway_submit_returned": EXPECTED_SUBMISSIONS,
    }


def _delta(final: Mapping[str, object], baseline: Mapping[str, object], key: str) -> int:
    final_value = final.get(key)
    baseline_value = baseline.get(key)
    if (
        isinstance(final_value, bool)
        or not isinstance(final_value, int)
        or isinstance(baseline_value, bool)
        or not isinstance(baseline_value, int)
    ):
        raise AssertionError(f"metric {key} must be an integer")
    return final_value - baseline_value


def validate_final_metrics(
    *,
    baseline: Mapping[str, object],
    observation_samples: Sequence[Mapping[str, object]],
    final: Mapping[str, object],
) -> dict[str, object]:
    assert observation_samples
    assert any(cast(int, sample["active_tasks"]) >= 1 for sample in observation_samples), (
        "no active task was observed during the soak"
    )
    assert any(cast(int, sample["occupied_resources"]) >= 1 for sample in observation_samples), (
        "no occupied resource was observed during the soak"
    )
    assert max(cast(int, sample["ws_active_connections"]) for sample in observation_samples) >= 2
    assert all(sample["all_programs_running"] is True for sample in observation_samples)

    for key in (
        "active_tasks",
        "retained_tasks",
        "occupied_resources",
        "mock_stops_aborted",
        "mock_stops_unconfirmed",
        "mock_stops_unknown",
        "active_resources",
        "active_claims",
        "pending_claims",
        "gateway_query_failures",
        "task_result_wait_failures",
        "ws_active_connections",
        "ws_sender_tasks",
        "ws_queued_frames",
    ):
        assert final.get(key) == 0, f"{key} did not return to zero: {final.get(key)!r}"
    assert final.get("all_programs_running") is True

    enqueues = _delta(final, baseline, "device_enqueues_total")
    succeeded = _delta(final, baseline, "mock_stops_succeeded")
    canceled = _delta(final, baseline, "mock_stops_canceled")
    granted = _delta(final, baseline, "resource_acquire_granted")
    busy = _delta(final, baseline, "resource_acquire_busy")
    released = _delta(final, baseline, "resource_release_released")
    registered = _delta(final, baseline, "task_submissions_registered")
    submitted = _delta(final, baseline, "gateway_submit_returned")
    max_queue_depth = final.get("ws_max_queue_depth")
    assert isinstance(max_queue_depth, int) and not isinstance(max_queue_depth, bool)

    assert enqueues == EXPECTED_ENQUEUES
    assert succeeded == EXPECTED_SUCCEEDED_STOPS
    assert canceled == EXPECTED_CANCELED_STOPS
    assert granted == EXPECTED_GRANTED_ACQUIRES
    assert busy == EXPECTED_BUSY_ACQUIRES
    assert released == EXPECTED_RELEASES
    assert registered == EXPECTED_SUBMISSIONS
    assert submitted == EXPECTED_SUBMISSIONS
    assert 1 <= max_queue_depth <= 128
    return {
        "enqueue_count": enqueues,
        "conflict_count": busy,
        "mock_stops_succeeded": succeeded,
        "mock_stops_canceled": canceled,
        "resource_acquire_granted": granted,
        "resource_release_released": released,
        "task_submissions_registered": registered,
        "gateway_submit_returned": submitted,
        "active_tasks_after_retention": 0,
        "retained_tasks_after_retention": 0,
        "active_resources_after_retention": 0,
        "active_claims_after_retention": 0,
        "pending_claims_after_retention": 0,
        "ws_active_connections_after_close": 0,
        "ws_sender_tasks_after_close": 0,
        "ws_queued_frames_after_close": 0,
        "ws_max_queue_depth": max_queue_depth,
    }


def _write_pass_summary(
    path: Path,
    *,
    run_id: str,
    metadata: BundleMetadata,
    browser_result: Mapping[str, object],
    segments: Sequence[object],
    metrics: Mapping[str, object],
    logs: Mapping[str, int],
    sample_count: int,
    observation_sample_count: int,
) -> None:
    observation_s = float(_number_value(browser_result, "observation_elapsed_ms") or 0.0) / 1000.0
    lines = [
        f"# Stage 2 Phase 0 镜像 A7-10 连续混合运行报告: {run_id}",
        "",
        "- 结果: PASS",
        f"- 候选提交: `{metadata.source_commit}`",
        f"- 离线包版本: `{metadata.version}`",
        f"- 镜像: `{metadata.image_ref}` / `{metadata.image_id}`",
        f"- 镜像归档 SHA-256: `{metadata.archive_sha256}`",
        f"- 浏览器版本: `{_string_value(browser_result, 'browser_version')}`",
        f"- 连续观察: `{observation_s:.2f}` 秒 (要求 3600 秒)",
        f"- 采样行: `{sample_count}` (观察阶段 `{observation_sample_count}` 行)",
        "- 配置: 交付镜像正常配置, 三台 Mock, 两个独立浏览器上下文, "
        "`max_tasks=64`、结果/资源保留 60 秒、WebSocket 队列 128; "
        "真实时间、无故障注入、无测试控制接口.",
        "",
        "## 业务完成数",
        "",
        "| 类型 | 数量 |",
        "|---|---:|",
        "| warmup | 1 |",
    ]
    for category in (
        "normal",
        "cancel",
        "conflict_holder",
        "conflict",
        "reacquire",
    ):
        lines.append(f"| `{category}` | {SEGMENT_COUNT} |")
    lines.extend(
        [
            "",
            "## 5 分钟分段",
            "",
            "| 段 | 时间 | normal | cancel | conflict_holder | conflict | reacquire | "
            "第二页 normal | delayed | reconnect |",
            "|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for index, raw_segment in enumerate(segments):
        segment = cast(Mapping[str, object], asdict(cast(Any, raw_segment)))
        lines.append(
            f"| {index} | {segment.get('start_s')}-{segment.get('end_s')}s | "
            f"{segment.get('normal')} | {segment.get('cancel')} | "
            f"{segment.get('conflict_holder')} | {segment.get('conflict')} | "
            f"{segment.get('reacquire')} | {segment.get('second_normal')} | "
            f"{segment.get('second_delayed')} | {segment.get('second_reconnect')} |"
        )
    lines.extend(
        [
            "",
            "## 真实服务指标与回收",
            "",
            f"- 实际入队: `{metrics.get('enqueue_count')}`; "
            f"冲突 BUSY 零入队: `{metrics.get('conflict_count')}`.",
            f"- Mock 停止确认: 成功 `{metrics.get('mock_stops_succeeded')}`、"
            f"取消 `{metrics.get('mock_stops_canceled')}`、"
            "aborted/unconfirmed/unknown 均为 0。",
            f"- 资源: 获准 `{metrics.get('resource_acquire_granted')}`、"
            f"释放 `{metrics.get('resource_release_released')}`; "
            f"活动资源/Claim 均为 `{metrics.get('active_resources_after_retention')}`。",
            f"- Gateway 队列峰值: `{metrics.get('ws_max_queue_depth')}` / 128; "
            "浏览器退出后连接、发送任务、待发帧均为 0。",
            f"- Task Control: 登记 `{metrics.get('task_submissions_registered')}`; "
            "等待真实 62 秒保留窗口并触发只读列表清理后, 活动与保留任务均为 0。",
            f"- 日志关联: `{logs.get('json_records')}` 条结构记录, "
            "任务登记、Mock 入队/停止、资源获准/冲突/释放与 Gateway 提交逐项一致。",
            "- 有序停站: `stop-site` 返回 0, 容器进入 exited; 服务日志未发现凭据标记。",
            "",
            "## 边界",
            "",
            "- 本报告证明同一交付镜像、同一 bundle 的正常配置连续 3600 秒运行。",
            "- 本报告不替代 A8-01 断网空缓存目标主机、真实异机或独立人员签收。",
        ]
    )
    rendered = "\n".join(lines) + "\n"
    assert_sanitized(rendered)
    path.write_text(rendered, encoding="utf-8")


def write_failure_summary(path: Path, *, run_id: str, error: BaseException) -> None:
    detail = f"{type(error).__name__}: {error}"
    for marker in (
        "BEGIN PRIVATE KEY",
        "BEGIN RSA PRIVATE KEY",
        "BEGIN EC PRIVATE KEY",
        "connect_private_key",
        "listen_private_key",
    ):
        detail = re.sub(re.escape(marker), "[redacted]", detail, flags=re.IGNORECASE)
    rendered = "\n".join(
        [
            f"# Stage 2 Phase 0 镜像 A7-10 连续混合运行报告: {run_id}",
            "",
            "- 结果: FAIL",
            f"- 错误: `{detail}`",
            "",
        ]
    )
    assert_sanitized(rendered)
    path.write_text(rendered, encoding="utf-8")


def _initial_run_metadata(
    *,
    run_id: str,
    metadata: BundleMetadata,
) -> dict[str, object]:
    run_metadata = collect_run_metadata(
        profile="stage2_phase0_delivered_image_a7_10",
        parameters={
            "case_id": "A7-10",
            "duration_s": SOAK_DURATION_S,
            "sample_interval_s": SAMPLE_INTERVAL_S,
            "segment_count": SEGMENT_COUNT,
            "retention_wait_s": RETENTION_WAIT_S,
            "task_control_max_tasks": 64,
            "task_control_result_timeout_s": 60.0,
            "resource_retention_s": 60.0,
            "gateway_queue_capacity": 128,
            "real_time": True,
            "faults_enabled": False,
        },
    )
    run_metadata.update(
        {
            "schema_version": 1,
            "run_id": run_id,
            "case_id": "A7-10",
            "slice": "P2-0-06",
            "status": "RUNNING",
            "command": (
                "uv run --locked pytest -q tests/integration/phase8/test_image_soak.py "
                "--bundle-dir <bundle> -s"
            ),
            "host": {
                "platform": platform.platform(),
                "machine": platform.machine(),
                "cpu_count": os.cpu_count(),
            },
            "bundle": {
                "version": metadata.version,
                "source_commit": metadata.source_commit,
                "image_ref": metadata.image_ref,
                "image_id": metadata.image_id,
                "archive_sha256": metadata.archive_sha256,
                "manifest_sha256": _sha256(metadata.root / "manifest.json"),
                "checksums_sha256": _sha256(metadata.root / "SHA256SUMS"),
            },
            "output_files": [
                "run.json",
                "events.jsonl",
                "samples.csv",
                "browser-result.json",
                "browser-junit.xml",
                "playwright.log",
                "service.log",
                "summary.md",
            ],
        }
    )
    return run_metadata


def _output_directory(run_id: str) -> Path:
    raw = os.environ.get("PHASE8_SOAK_OUTPUT_DIR")
    if raw is not None and raw.strip():
        path = Path(raw)
        return path if path.is_absolute() else ROOT / path
    return ROOT / ".artifacts" / "stage2" / "phase0" / f"image-soak-{run_id}"


def _sample_summary(path: Path) -> tuple[int, int]:
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert rows, "samples.csv is empty"
    assert all(not row.get("sample_error") for row in rows)
    observation_count = sum(1 for row in rows if row.get("phase") == "observation")
    assert observation_count >= int(SOAK_DURATION_S / SAMPLE_INTERVAL_S) + 1
    return len(rows), observation_count


@pytest.mark.asyncio
@pytest.mark.filterwarnings("ignore:record_property is incompatible with junit_family 'xunit2'")
async def test_a7_10_delivered_image_soak_3600s(
    phase8_bundle_dir: Path,
    tmp_path: Path,
    record_property: Callable[[str, object], None],
) -> None:
    """Run the real 3600-second A7-10 workload against one delivered site image."""
    metadata = load_bundle_metadata(phase8_bundle_dir)
    ensure_bundle_image(metadata)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    run_id = f"a7-10-image-{stamp}-{os.getpid()}"
    output_dir = _output_directory(run_id)
    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError(f"A7-10 output directory is not empty: {output_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)
    samples_path = output_dir / "samples.csv"
    summary_path = output_dir / "summary.md"
    run_path = output_dir / "run.json"
    _initialize_samples(samples_path)
    run_metadata = _initial_run_metadata(run_id=run_id, metadata=metadata)
    write_json_atomic(run_path, run_metadata)
    assert run_metadata.get("worktree_clean") is True
    post_image_changes = _verify_image_source(metadata, run_metadata)
    run_metadata["post_image_harness_changes"] = post_image_changes
    write_json_atomic(run_path, run_metadata)

    site: Phase8BundleSite | None = None
    logs_saved = False
    try:
        with start_bundle_site(
            phase8_bundle_dir,
            tmp_path / "site",
            project_name="p20-6-image-soak",
        ) as running_site:
            site = running_site
            async with httpx.AsyncClient(base_url=running_site.url, timeout=10.0) as client:
                baseline, sample_index = await _record_sample(
                    site=running_site,
                    client=client,
                    samples_path=samples_path,
                    sample_index=0,
                    phase="baseline",
                    relative_s=0.0,
                )
                assert baseline.get("device_enqueues_total") == 0
                execution, sample_index = await _run_browser_and_sample(
                    site=running_site,
                    client=client,
                    output_dir=output_dir,
                    samples_path=samples_path,
                    run_id=run_id,
                    sample_index=sample_index,
                )
                browser_result = _read_json_object(output_dir / "browser-result.json")
                events = phase7.read_soak_events(output_dir / "events.jsonl", allow_partial=False)
                submitted, segments, _latencies, _longest_gap = phase7.validate_soak_events(events)
                phase7.validate_soak_browser_result(browser_result, categories=submitted)
                cycles_started = _int_value(browser_result, "cycles_started")
                cycles_completed = _int_value(browser_result, "cycles_completed")
                assert cycles_started == SEGMENT_COUNT
                assert cycles_completed == SEGMENT_COUNT
                categories, request_ids, _statuses = _task_evidence(events)
                assert set(categories) == {
                    task for category in TASK_CATEGORIES for task in submitted[category]
                }

                retention_deadline = execution.browser_exit_monotonic + RETENTION_WAIT_S
                remaining = retention_deadline - time.monotonic()
                if remaining > 0:
                    await asyncio.sleep(remaining)
                final: dict[str, object] = {}
                for attempt in range(30):
                    final, sample_index = await _record_sample(
                        site=running_site,
                        client=client,
                        samples_path=samples_path,
                        sample_index=sample_index,
                        phase="retention_poll" if attempt else "retention_after",
                        relative_s=time.monotonic() - execution.observation_started_monotonic,
                    )
                    if (
                        final.get("active_tasks") == 0
                        and final.get("retained_tasks") == 0
                        and final.get("occupied_resources") == 0
                        and final.get("active_resources") == 0
                        and final.get("active_claims") == 0
                        and final.get("pending_claims") == 0
                        and final.get("ws_active_connections") == 0
                        and final.get("ws_sender_tasks") == 0
                        and final.get("ws_queued_frames") == 0
                    ):
                        break
                    await asyncio.sleep(1.0)
                else:
                    raise AssertionError(f"retention cleanup did not converge: {final!r}")

                assert all(
                    status == "RUNNING" for status in running_site.supervisor_statuses().values()
                )
                stopped = running_site.stop_site(timeout=150.0)
                require_success(stopped, label="orderly image soak stop-site")
                assert "stop-site completed" in (stopped.stdout + "\n" + stopped.stderr)
                assert running_site.container_state() == "exited"
                logs = running_site.logs()
                (output_dir / "service.log").write_text(logs, encoding="utf-8")
                logs_saved = True

        assert site is not None
        log_summary = _validate_logs(
            logs,
            categories=categories,
            request_ids=request_ids,
        )
        with samples_path.open(encoding="utf-8", newline="") as handle:
            sample_rows = list(csv.DictReader(handle))
        observation_samples = [
            {
                key: int(value) if isinstance(value, str) and value.lstrip("-").isdigit() else value
                for key, value in row.items()
            }
            for row in sample_rows
            if row.get("phase") == "observation"
        ]
        observation_samples = [
            {**sample, "all_programs_running": sample.get("all_programs_running") == "True"}
            for sample in observation_samples
        ]
        metric_summary = validate_final_metrics(
            baseline=baseline,
            observation_samples=observation_samples,
            final=final,
        )
        sample_count, observation_sample_count = _sample_summary(samples_path)
        _write_pass_summary(
            summary_path,
            run_id=run_id,
            metadata=metadata,
            browser_result=browser_result,
            segments=segments,
            metrics=metric_summary,
            logs=log_summary,
            sample_count=sample_count,
            observation_sample_count=observation_sample_count,
        )
        observation_s = (
            float(_number_value(browser_result, "observation_elapsed_ms") or 0.0) / 1000.0
        )
        run_metadata.update(
            {
                "status": "PASSED",
                "finished_at_utc": _now_iso(),
                "observation_elapsed_s": round(observation_s, 3),
                "cycles_started": cycles_started,
                "cycles_completed": cycles_completed,
                "task_counts": {category: len(ids) for category, ids in submitted.items()},
                "segments": [asdict(cast(Any, segment)) for segment in segments],
                "metrics": metric_summary,
                "logs": log_summary,
                "sample_count": sample_count,
                "observation_sample_count": observation_sample_count,
            }
        )
        write_json_atomic(run_path, run_metadata)
        evidence = {
            "run_id": run_id,
            "image_source_commit": metadata.source_commit,
            "harness_commit": run_metadata.get("candidate_commit"),
            "image_id": metadata.image_id,
            "archive_sha256": metadata.archive_sha256,
            "observation_elapsed_s": round(observation_s, 3),
            "cycles_completed": cycles_completed,
            "metrics": metric_summary,
            "logs": log_summary,
        }
        rendered_evidence = json.dumps(
            evidence,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        assert_sanitized(rendered_evidence)
        record_property("phase0_image_soak_json", rendered_evidence)
    except BaseException as exc:
        if site is not None and not logs_saved:
            with contextlib.suppress(Exception):
                (output_dir / "service.log").write_text(site.logs(), encoding="utf-8")
        write_failure_summary(summary_path, run_id=run_id, error=exc)
        run_metadata.update(
            {
                "status": "FAILED",
                "finished_at_utc": _now_iso(),
                "error": f"{type(exc).__name__}: {exc}",
            }
        )
        write_json_atomic(run_path, run_metadata)
        raise
