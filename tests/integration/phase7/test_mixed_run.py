"""A7-10 real-time continuous mixed run and Phase 7 real-clock fixture checks."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import itertools
import json
import math
import os
import platform
import shutil
import signal
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx
import pytest

from tests.integration.phase7.observations import (
    RunObservations,
    TaskControlObservations,
    collect_run_metadata,
    write_json_atomic,
)
from tests.integration.phase7.site_driver import (
    SiteFactory,
    move_payload,
    response_object,
    task_id,
    wait_resource,
    wait_task_status,
)
from tests.support.observability import assert_sanitized
from tests.support.phase6_site import ROOT, Phase6Site

pytestmark = pytest.mark.integration

SOAK_DURATION_S = 3600.0
SAMPLE_INTERVAL_S = 60.0
SEGMENT_DURATION_S = 300.0
SEGMENT_COUNT = 12
RESOURCE_RETENTION_S = 60.0
RETENTION_WAIT_S = RESOURCE_RETENTION_S + 2.0

TASK_CATEGORIES = (
    "warmup",
    "normal",
    "cancel",
    "conflict_holder",
    "conflict",
    "reacquire",
)
OBSERVATION_CATEGORIES = ("normal", "cancel", "conflict_holder", "conflict", "reacquire")
SEGMENT_CATEGORIES = ("normal", "cancel", "conflict_holder", "conflict", "reacquire")
SECOND_PAGE_MODES = ("normal", "delayed", "reconnect")
ACTIVE_TASK_STATUSES = frozenset({"PENDING", "RUNNING", "CANCELING"})

CSV_FIELDS: tuple[str, ...] = (
    "sample_index",
    "phase",
    "relative_s",
    "interval_s",
    "attempts",
    "completions",
    "exceptions",
    "active_tasks",
    "retained_tasks",
    "task_status_json",
    "occupied_resources",
    "resource_status_json",
    "ws_active_connections",
    "ws_open_sender_tasks",
    "ws_queued_frames",
    "ws_max_queue_depth",
    "ws_connections_opened",
    "ws_overflow_connections",
    "sdk_subscription_count",
    "service_metrics_json",
    "browser_tree_json",
    "sample_error",
)

CONFIG_DIGEST_PATHS = (
    "uv.lock",
    "toolchain.lock.json",
    "infra/router/router.json5",
    "tests/fixtures/web/site/device-manager.yaml",
    "tests/fixtures/web/site/devices.json",
    "tests/fixtures/web/site/frames.yaml",
)


@dataclass(slots=True)
class _BrowserExecution:
    observation_started_monotonic: float
    browser_exit_monotonic: float
    browser_pid: int


@dataclass(slots=True)
class _SegmentSummary:
    index: int
    start_s: int
    end_s: int
    normal: int = 0
    cancel: int = 0
    conflict_holder: int = 0
    conflict: int = 0
    reacquire: int = 0
    second_normal: int = 0
    second_delayed: int = 0
    second_reconnect: int = 0


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _mapping(value: object, *, label: str) -> dict[str, object]:
    assert isinstance(value, dict), f"{label} must be a JSON object"
    return cast(dict[str, object], value)


def _list_mappings(value: object, *, label: str) -> list[dict[str, object]]:
    assert isinstance(value, list), f"{label} must be a JSON array"
    result: list[dict[str, object]] = []
    for index, item in enumerate(cast(list[object], value)):
        assert isinstance(item, dict), f"{label}[{index}] must be a JSON object"
        result.append(cast(dict[str, object], item))
    return result


def _string_value(item: Mapping[str, object], key: str) -> str | None:
    value = item.get(key)
    return value if isinstance(value, str) else None


def _number_value(item: Mapping[str, object], key: str) -> float | None:
    value = item.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    if not math.isfinite(result):
        return None
    return result


def _int_value(item: Mapping[str, object], key: str) -> int | None:
    value = item.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _read_json_object(path: Path) -> dict[str, object]:
    return _mapping(json.loads(path.read_text(encoding="utf-8")), label=path.name)


def _read_events(path: Path, *, allow_partial: bool) -> list[dict[str, object]]:
    if not path.is_file():
        return []
    events: list[dict[str, object]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            raw: object = json.loads(stripped)
        except json.JSONDecodeError:
            if allow_partial:
                continue
            raise
        assert isinstance(raw, dict), "events.jsonl lines must be JSON objects"
        events.append(cast(dict[str, object], raw))
    return events


def _event_relative_s(event: Mapping[str, object]) -> float | None:
    return _number_value(event, "relative_s")


def _events_named(
    events: Sequence[Mapping[str, object]],
    name: str,
) -> list[Mapping[str, object]]:
    return [event for event in events if event.get("event") == name]


class _JsonlEventWriter:
    """Append control-side events after the browser writer has stopped."""

    def __init__(
        self,
        path: Path,
        run_id: str,
        existing: Sequence[Mapping[str, object]],
    ) -> None:
        self._path = path
        self._run_id = run_id
        sequence = 0
        for event in existing:
            value = event.get("seq")
            if isinstance(value, int) and not isinstance(value, bool):
                sequence = max(sequence, value)
        self._sequence = sequence

    def append(
        self,
        event: str,
        *,
        relative_s: float,
        operation: str,
        result: str,
        detail: Mapping[str, object] | None = None,
    ) -> None:
        self._sequence += 1
        record: dict[str, object] = {
            "schema_version": 1,
            "seq": self._sequence,
            "run_id": self._run_id,
            "case_id": "A7-10",
            "variant": "normal_three_mock_two_page",
            "component": "control",
            "event": event,
            "relative_s": round(relative_s, 3),
            "wall_time": _now_iso(),
            "operation": operation,
            "result": result,
            "task_id": None,
            "request_id": None,
            "status": None,
            "reason": None,
            "duration_ms": None,
            "detail": None if detail is None else dict(detail),
        }
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
            handle.write("\n")


def _proc_stat_fields(pid: int) -> list[str] | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    closing = raw.rfind(")")
    if closing < 0:
        return None
    fields = raw[closing + 2 :].split()
    if len(fields) < 13:
        return None
    return fields


def _proc_cpu_seconds(pid: int) -> float | None:
    fields = _proc_stat_fields(pid)
    if fields is None:
        return None
    try:
        ticks = int(fields[11]) + int(fields[12])
        clock_ticks = float(os.sysconf("SC_CLK_TCK"))
    except (ValueError, OSError):
        return None
    return ticks / clock_ticks


def _proc_rss_kb(pid: int) -> int | None:
    try:
        raw = Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="replace")
        lines = raw.splitlines()
    except OSError:
        return None
    for line in lines:
        if not line.startswith("VmRSS:"):
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            return int(parts[1])
    return None


def _proc_parent(pid: int) -> int | None:
    fields = _proc_stat_fields(pid)
    if fields is None:
        return None
    try:
        return int(fields[1])
    except ValueError:
        return None


def _descendant_pids(root_pid: int) -> tuple[int, ...]:
    children: dict[int, list[int]] = {}
    root_present = Path(f"/proc/{root_pid}").is_dir()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return ()
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        parent = _proc_parent(pid)
        if parent is not None:
            children.setdefault(parent, []).append(pid)
    if not root_present:
        return ()
    seen: set[int] = set()
    pending = [root_pid]
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        pending.extend(children.get(current, ()))
    return tuple(sorted(seen))


def _service_process_metrics(
    pids: Mapping[str, int],
    previous_cpu: Mapping[str, float],
    *,
    elapsed_s: float,
) -> tuple[dict[str, object], dict[str, float]]:
    metrics: dict[str, object] = {}
    current_cpu: dict[str, float] = {}
    for name, pid in sorted(pids.items()):
        cpu_seconds = _proc_cpu_seconds(pid)
        rss_kb = _proc_rss_kb(pid)
        cpu_percent = 0.0
        previous = previous_cpu.get(name)
        if cpu_seconds is not None and previous is not None and elapsed_s > 0.0:
            cpu_percent = max(0.0, (cpu_seconds - previous) / elapsed_s * 100.0)
        if cpu_seconds is not None:
            current_cpu[name] = cpu_seconds
        metrics[name] = {
            "cpu_s": None if cpu_seconds is None else round(cpu_seconds, 3),
            "cpu_pct": round(cpu_percent, 3),
            "rss_kb": rss_kb,
        }
    return metrics, current_cpu


def _browser_tree_metrics(
    root_pid: int | None,
    previous_cpu: float | None,
    *,
    elapsed_s: float,
) -> dict[str, object]:
    if root_pid is None:
        return {"pid_count": 0, "cpu_s": None, "cpu_pct": 0.0, "rss_kb": 0}
    pids = _descendant_pids(root_pid)
    cpu_values = [value for pid in pids if (value := _proc_cpu_seconds(pid)) is not None]
    rss_values = [value for pid in pids if (value := _proc_rss_kb(pid)) is not None]
    cpu_total = sum(cpu_values) if cpu_values else None
    cpu_percent = 0.0
    if cpu_total is not None and previous_cpu is not None and elapsed_s > 0.0:
        cpu_percent = max(0.0, (cpu_total - previous_cpu) / elapsed_s * 100.0)
    return {
        "pid_count": len(pids),
        "cpu_s": None if cpu_total is None else round(cpu_total, 3),
        "cpu_pct": round(cpu_percent, 3),
        "rss_kb": sum(rss_values),
    }


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _config_digests() -> dict[str, str]:
    digests: dict[str, str] = {}
    for relative in CONFIG_DIGEST_PATHS:
        path = ROOT / relative
        if path.is_file():
            digests[relative] = _hash_file(path)
    dist_dir = ROOT / "web" / "dist"
    if dist_dir.is_dir():
        for path in sorted(item for item in dist_dir.rglob("*") if item.is_file()):
            digests[f"web/dist/{path.relative_to(dist_dir).as_posix()}"] = _hash_file(path)
    return digests


def _host_metadata() -> dict[str, object]:
    memory_kb: int | None = None
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    memory_kb = int(parts[1])
                break
    load_average: list[float] | None = None
    try:
        load_average = [round(value, 3) for value in os.getloadavg()]
    except OSError:
        load_average = None
    return {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "memory_total_kb": memory_kb,
        "load_average": load_average,
    }


def _initial_run_metadata(run_id: str) -> dict[str, object]:
    metadata = collect_run_metadata(
        profile="phase7_a7_10_real_time_soak",
        parameters={
            "case_id": "A7-10",
            "duration_s": SOAK_DURATION_S,
            "sample_interval_s": SAMPLE_INTERVAL_S,
            "segment_duration_s": SEGMENT_DURATION_S,
            "segment_count": SEGMENT_COUNT,
            "task_control_max_tasks": 64,
            "task_control_result_timeout_s": 60.0,
            "resource_retention_s": RESOURCE_RETENTION_S,
            "gateway_queue_capacity": 128,
            "action_max_goals": None,
            "real_time": True,
            "faults_enabled": False,
        },
    )
    metadata.update(
        {
            "schema_version": 1,
            "run_id": run_id,
            "case_id": "A7-10",
            "slice": "P7-06",
            "status": "RUNNING",
            "command": (
                "uv run --locked pytest -q "
                "tests/integration/phase7/test_mixed_run.py -m phase7_soak"
            ),
            "host": _host_metadata(),
            "config_digests": _config_digests(),
            "output_files": [
                "run.json",
                "events.jsonl",
                "samples.csv",
                "browser-result.json",
                "browser-junit.xml",
                "playwright.log",
                "summary.md",
            ],
        }
    )
    return metadata


async def _collect_transport_snapshot(
    client: httpx.AsyncClient,
    site: Phase6Site,
) -> dict[str, object]:
    errors: list[str] = []
    active_tasks: int | None = None
    retained_tasks: int | None = None
    task_status_counts: dict[str, int] = {}
    occupied_resources: int | None = None
    resource_status_counts: dict[str, int] = {}

    try:
        response = await client.get("/api/v1/tasks", timeout=10.0)
        if response.status_code != 200:
            errors.append(f"tasks HTTP {response.status_code}")
        else:
            payload = _mapping(response.json(), label="tasks response")
            tasks = _list_mappings(payload.get("tasks"), label="tasks")
            retained_tasks = len(tasks)
            active_tasks = 0
            for index, item in enumerate(tasks):
                status = _string_value(item, "status")
                if status is None:
                    errors.append(f"tasks[{index}].status is missing")
                    continue
                task_status_counts[status] = task_status_counts.get(status, 0) + 1
                if status in ACTIVE_TASK_STATUSES:
                    active_tasks += 1
    except (httpx.HTTPError, json.JSONDecodeError, AssertionError, TypeError, ValueError) as exc:
        errors.append(f"tasks: {type(exc).__name__}")

    try:
        response = await client.get("/api/v1/devices", timeout=10.0)
        if response.status_code != 200:
            errors.append(f"devices HTTP {response.status_code}")
        else:
            payload = _mapping(response.json(), label="devices response")
            devices = _list_mappings(payload.get("devices"), label="devices")
            occupied_resources = 0
            for index, item in enumerate(devices):
                resource = _mapping(
                    item.get("resource"),
                    label=f"devices[{index}].resource",
                )
                status = _string_value(resource, "status")
                if status is None:
                    errors.append(f"devices[{index}].resource.status is missing")
                    continue
                resource_status_counts[status] = resource_status_counts.get(status, 0) + 1
                if status == "OCCUPIED":
                    occupied_resources += 1
    except (httpx.HTTPError, json.JSONDecodeError, AssertionError, TypeError, ValueError) as exc:
        errors.append(f"devices: {type(exc).__name__}")

    gateway = site.read_gateway_metrics()
    gateway_int = (
        {}
        if gateway is None
        else {
            key: _int_value(gateway, key)
            for key in (
                "active_connections",
                "open_sender_tasks",
                "queued_frames",
                "max_queue_depth",
                "connections_opened",
                "overflow_connections",
                "sdk_subscription_count",
            )
        }
    )
    return {
        "active_tasks": active_tasks,
        "retained_tasks": retained_tasks,
        "task_status_json": json.dumps(task_status_counts, sort_keys=True, separators=(",", ":")),
        "occupied_resources": occupied_resources,
        "resource_status_json": json.dumps(
            resource_status_counts,
            sort_keys=True,
            separators=(",", ":"),
        ),
        "ws_active_connections": gateway_int.get("active_connections"),
        "ws_open_sender_tasks": gateway_int.get("open_sender_tasks"),
        "ws_queued_frames": gateway_int.get("queued_frames"),
        "ws_max_queue_depth": gateway_int.get("max_queue_depth"),
        "ws_connections_opened": gateway_int.get("connections_opened"),
        "ws_overflow_connections": gateway_int.get("overflow_connections"),
        "sdk_subscription_count": gateway_int.get("sdk_subscription_count"),
        "sample_error": "; ".join(errors),
    }


def _events_in_interval(
    events: Sequence[Mapping[str, object]],
    start_s: float,
    end_s: float,
) -> tuple[int, int, int]:
    attempts = 0
    completions = 0
    exceptions = 0
    for event in events:
        relative = _event_relative_s(event)
        if relative is None or not (start_s < relative <= end_s):
            continue
        name = _string_value(event, "event")
        operation = _string_value(event, "operation")
        if name == "task_submitted" and operation != "warmup":
            attempts += 1
        elif name == "task_completed" and operation != "warmup":
            completions += 1
        elif name == "error":
            exceptions += 1
    return attempts, completions, exceptions


def _initialize_samples_csv(path: Path) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()


def _append_sample_row(path: Path, row: Mapping[str, object]) -> None:
    with path.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS, extrasaction="raise")
        writer.writerow(row)


class _SampleCollector:
    def __init__(
        self,
        *,
        site: Phase6Site,
        client: httpx.AsyncClient,
        events_path: Path,
        samples_path: Path,
    ) -> None:
        self._site = site
        self._client = client
        self._events_path = events_path
        self._samples_path = samples_path
        self._browser_pid: int | None = None
        self._previous_relative_s = 0.0
        self._previous_sample_time: float | None = None
        self._previous_service_cpu: dict[str, float] = {}
        self._previous_browser_cpu: float | None = None
        self._sample_index = 0

    def set_browser_pid(self, pid: int) -> None:
        self._browser_pid = pid

    async def collect(self, *, relative_s: float, phase: str) -> None:
        now = time.monotonic()
        elapsed_s = 0.0 if self._previous_sample_time is None else now - self._previous_sample_time
        events = _read_events(self._events_path, allow_partial=True)
        attempts, completions, exceptions = _events_in_interval(
            events,
            self._previous_relative_s,
            relative_s,
        )
        transport = await _collect_transport_snapshot(self._client, self._site)
        service_metrics, next_service_cpu = _service_process_metrics(
            self._site.worker_pids(),
            self._previous_service_cpu,
            elapsed_s=elapsed_s,
        )
        browser_tree = _browser_tree_metrics(
            self._browser_pid,
            self._previous_browser_cpu,
            elapsed_s=elapsed_s,
        )
        browser_cpu_raw = browser_tree.get("cpu_s")
        if isinstance(browser_cpu_raw, (int, float)) and not isinstance(browser_cpu_raw, bool):
            self._previous_browser_cpu = float(browser_cpu_raw)
        row: dict[str, object] = {
            "sample_index": self._sample_index,
            "phase": phase,
            "relative_s": round(relative_s, 3),
            "interval_s": round(max(0.0, relative_s - self._previous_relative_s), 3),
            "attempts": attempts,
            "completions": completions,
            "exceptions": exceptions,
            "active_tasks": transport.get("active_tasks"),
            "retained_tasks": transport.get("retained_tasks"),
            "task_status_json": transport.get("task_status_json"),
            "occupied_resources": transport.get("occupied_resources"),
            "resource_status_json": transport.get("resource_status_json"),
            "ws_active_connections": transport.get("ws_active_connections"),
            "ws_open_sender_tasks": transport.get("ws_open_sender_tasks"),
            "ws_queued_frames": transport.get("ws_queued_frames"),
            "ws_max_queue_depth": transport.get("ws_max_queue_depth"),
            "ws_connections_opened": transport.get("ws_connections_opened"),
            "ws_overflow_connections": transport.get("ws_overflow_connections"),
            "sdk_subscription_count": transport.get("sdk_subscription_count"),
            "service_metrics_json": json.dumps(
                service_metrics,
                sort_keys=True,
                separators=(",", ":"),
            ),
            "browser_tree_json": json.dumps(
                browser_tree,
                sort_keys=True,
                separators=(",", ":"),
            ),
            "sample_error": transport.get("sample_error"),
        }
        _append_sample_row(self._samples_path, row)
        self._sample_index += 1
        self._previous_relative_s = relative_s
        self._previous_sample_time = now
        self._previous_service_cpu = next_service_cpu


def _tail(path: Path, *, lines: int = 100) -> str:
    if not path.is_file():
        return f"{path.name} was not created"
    content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(content[-lines:])


def _assert_site_workers_running(site: Phase6Site) -> None:
    stopped = [name for name in site.worker_names() if not site.worker_running(name)]
    if stopped:
        raise RuntimeError(f"site worker exited during A7-10: {', '.join(stopped)}")


async def _terminate_process_group(process: asyncio.subprocess.Process) -> None:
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
    site: Phase6Site,
    collector: _SampleCollector,
    output_dir: Path,
    run_id: str,
) -> _BrowserExecution:
    log_path = output_dir / "playwright.log"
    env = os.environ.copy()
    env.update(
        {
            "GATEWAY_URL": site.web_url,
            "PHASE6_CONTROL_DIR": str(site.control_dir),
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
            collector.set_browser_pid(process.pid)

            preparation_deadline = time.monotonic() + 300.0
            observation_started = 0.0
            while True:
                if exit_task.done():
                    await exit_task
                    raise RuntimeError(
                        f"Playwright exited before observation started with "
                        f"status {process.returncode}:\n{_tail(log_path)}"
                    )
                _assert_site_workers_running(site)
                events = _read_events(output_dir / "events.jsonl", allow_partial=True)
                if _events_named(events, "observation_started"):
                    observation_started = time.monotonic()
                    break
                if time.monotonic() >= preparation_deadline:
                    raise TimeoutError("A7-10 observation did not start within 300 seconds")
                await asyncio.sleep(0.5)

            next_sample_s = 0.0
            hard_deadline = observation_started + SOAK_DURATION_S + 600.0
            while True:
                elapsed_s = time.monotonic() - observation_started
                if elapsed_s >= next_sample_s:
                    await collector.collect(relative_s=elapsed_s, phase="observation")
                    next_sample_s += SAMPLE_INTERVAL_S
                if exit_task.done():
                    break
                _assert_site_workers_running(site)
                if time.monotonic() >= hard_deadline:
                    raise TimeoutError(
                        "A7-10 browser exceeded the observation deadline and "
                        "10-minute cleanup allowance"
                    )
                await asyncio.sleep(0.5)

            returncode = await exit_task
            exit_monotonic = time.monotonic()
            if returncode != 0:
                raise RuntimeError(
                    f"Playwright A7-10 failed with status {returncode}:\n{_tail(log_path)}"
                )
            await collector.collect(
                relative_s=exit_monotonic - observation_started,
                phase="browser_exit",
            )
            return _BrowserExecution(
                observation_started_monotonic=observation_started,
                browser_exit_monotonic=exit_monotonic,
                browser_pid=process.pid,
            )
    except BaseException:
        if exit_task is not None and not exit_task.done():
            exit_task.cancel()
        if process is not None:
            await _terminate_process_group(process)
        if exit_task is not None:
            await asyncio.gather(exit_task, return_exceptions=True)
        raise


def _task_ids_by_event(
    events: Sequence[Mapping[str, object]],
    event_name: str,
) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {category: set() for category in TASK_CATEGORIES}
    for event in _events_named(events, event_name):
        operation = _string_value(event, "operation")
        task = _string_value(event, "task_id")
        if operation in result and task is not None:
            result[operation].add(task)
    return result


def _percentile(values: Sequence[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    lower_value = ordered[lower]
    upper_value = ordered[upper]
    if lower == upper:
        return lower_value
    weight = position - lower
    return lower_value * (1.0 - weight) + upper_value * weight


def _latency_summary(values: Sequence[float]) -> dict[str, float | int]:
    return {
        "count": len(values),
        "p50": round(_percentile(values, 0.50), 2),
        "p95": round(_percentile(values, 0.95), 2),
        "p99": round(_percentile(values, 0.99), 2),
    }


def _validate_events(
    events: Sequence[Mapping[str, object]],
) -> tuple[
    dict[str, set[str]],
    list[_SegmentSummary],
    dict[str, dict[str, float | int]],
    float,
]:
    started = _events_named(events, "observation_started")
    completed = _events_named(events, "observation_completed")
    assert len(started) == 1, f"expected one observation_started, found {len(started)}"
    assert len(completed) == 1, f"expected one observation_completed, found {len(completed)}"
    errors = _events_named(events, "error")
    assert not errors, f"browser recorded errors: {errors!r}"

    completed_duration_ms = _number_value(completed[0], "duration_ms")
    completed_relative_s = _event_relative_s(completed[0])
    assert completed_duration_ms is not None
    assert completed_duration_ms >= SOAK_DURATION_S * 1000.0
    assert completed_relative_s is not None
    assert completed_relative_s >= SOAK_DURATION_S

    submitted = _task_ids_by_event(events, "task_submitted")
    task_completed = _task_ids_by_event(events, "task_completed")
    seen: dict[str, str] = {}
    for category in TASK_CATEGORIES:
        for task in submitted[category]:
            assert task not in seen, f"task {task} appeared in {seen[task]} and {category}"
            seen[task] = category
        assert task_completed[category] == submitted[category], (
            f"unfinished tasks in category {category}: "
            f"{sorted(submitted[category] - task_completed[category])}"
        )

    segments = [
        _SegmentSummary(
            index=index,
            start_s=int(index * SEGMENT_DURATION_S),
            end_s=int((index + 1) * SEGMENT_DURATION_S),
        )
        for index in range(SEGMENT_COUNT)
    ]
    latency_samples: dict[str, list[float]] = {}
    completion_times: list[float] = []

    def segment_for(relative_s: float) -> _SegmentSummary:
        index = min(max(int(relative_s // SEGMENT_DURATION_S), 0), SEGMENT_COUNT - 1)
        return segments[index]

    for event in _events_named(events, "task_completed"):
        operation = _string_value(event, "operation")
        relative_s = _event_relative_s(event)
        duration_ms = _number_value(event, "duration_ms")
        if operation not in OBSERVATION_CATEGORIES or relative_s is None:
            continue
        if relative_s < 0.0:
            continue
        segment = segment_for(relative_s)
        if operation == "normal":
            segment.normal += 1
        elif operation == "cancel":
            segment.cancel += 1
        elif operation == "conflict_holder":
            segment.conflict_holder += 1
        elif operation == "conflict":
            segment.conflict += 1
        elif operation == "reacquire":
            segment.reacquire += 1
        completion_times.append(relative_s)
        if duration_ms is not None:
            latency_samples.setdefault(operation, []).append(duration_ms)

    for event in _events_named(events, "second_page_operation"):
        operation = _string_value(event, "operation")
        relative_s = _event_relative_s(event)
        duration_ms = _number_value(event, "duration_ms")
        if operation not in SECOND_PAGE_MODES or relative_s is None or relative_s < 0.0:
            continue
        segment = segment_for(relative_s)
        if operation == "normal":
            segment.second_normal += 1
        elif operation == "delayed":
            segment.second_delayed += 1
        elif operation == "reconnect":
            segment.second_reconnect += 1
        if duration_ms is not None:
            latency_samples.setdefault(f"second_page_{operation}", []).append(duration_ms)

    for event in _events_named(events, "control_latency"):
        operation = _string_value(event, "operation")
        duration_ms = _number_value(event, "duration_ms")
        if operation is not None and duration_ms is not None:
            latency_samples.setdefault(operation, []).append(duration_ms)

    assert len(segments) == SEGMENT_COUNT
    for segment in segments:
        for category in SEGMENT_CATEGORIES:
            assert getattr(segment, category) >= 1, (
                f"segment {segment.index} lacks completed {category} workload"
            )
        assert segment.second_normal + segment.second_delayed + segment.second_reconnect >= 1, (
            f"segment {segment.index} lacks second-page work"
        )

    for mode in SECOND_PAGE_MODES:
        total = sum(getattr(segment, f"second_{mode}") for segment in segments)
        assert total > 0, f"second page mode {mode} was never exercised"

    completion_times.sort()
    progress_marks = [0.0, *completion_times, SOAK_DURATION_S]
    progress_marks.sort()
    longest_gap_s = max(
        (right - left for left, right in itertools.pairwise(progress_marks)),
        default=0.0,
    )
    assert longest_gap_s <= SEGMENT_DURATION_S, (
        f"no completed workload for {longest_gap_s:.2f}s during observation"
    )

    latencies = {name: _latency_summary(values) for name, values in sorted(latency_samples.items())}
    return submitted, segments, latencies, longest_gap_s


def _validate_reports(
    *,
    site: Phase6Site,
    categories: Mapping[str, set[str]],
) -> dict[str, object]:
    resource_report = site.resource_report
    device_report = site.device_report
    task_control_report = site.task_control_report
    assert resource_report is not None, "resource manager report is missing"
    assert device_report is not None, "device manager report is missing"
    assert task_control_report is not None, "task control report is missing"

    observations = RunObservations.from_reports(
        resource_report=resource_report,
        device_report=device_report,
    )
    task_control = TaskControlObservations.from_report(task_control_report)
    task_control.assert_stopped()
    assert task_control_report.get("clock_mode") == "real"
    assert task_control_report.get("primary_error") is None
    assert task_control_report.get("final_tasks") == []

    assert device_report.get("mock_clock_mode") == "real"
    assert device_report.get("ticks") == []
    assert device_report.get("faults_enabled") is False
    assert device_report.get("action_clock_enabled") is False
    assert device_report.get("action_max_goals") is None
    assert resource_report.get("active") == []
    assert resource_report.get("recent") == []
    assert resource_report.get("runtime_closed") is True
    assert resource_report.get("session_open_after_runtime_close") is True

    pose_updates = _int_value(device_report, "pose_update_count")
    assert pose_updates is not None and pose_updates > 0
    active_operations = _mapping(
        device_report.get("active_operations_before_close"),
        label="active_operations_before_close",
    )
    assert all(value == 0 for value in active_operations.values()), active_operations
    assert device_report.get("pending_claims_before_close") == []

    expected_status = {
        "warmup": "SUCCEEDED",
        "normal": "SUCCEEDED",
        "cancel": "CANCELED",
        "conflict_holder": "SUCCEEDED",
        "reacquire": "SUCCEEDED",
    }
    enqueued_task_ids: set[str] = set()
    for category, status in expected_status.items():
        for task in sorted(categories[category]):
            command = observations.assert_single_enqueue(task_id=task, device_id="UAV-001")
            assert command.status == status, f"{task} ended {command.status}, expected {status}"
            assert command.stop_confirmed is True
            observations.assert_claim_lifecycle(
                task_id=task,
                device_id="UAV-001",
                expected_claim_ids=(command.claim_id,),
            )
            if category == "cancel":
                observations.assert_stop_request(task_id=task, goal_id=command.goal_id)
            enqueued_task_ids.add(task)

    for task in sorted(categories["conflict"]):
        observations.assert_no_enqueue(task)
        observations.assert_conflict(task_id=task, device_id="UAV-001")

    assert len(observations.enqueues) == len(enqueued_task_ids)
    assert len({item.task_id for item in observations.enqueues}) == len(observations.enqueues)

    active_claims: dict[str, str] = {}
    for event in observations.resource_events:
        if event.operation == "acquire" and event.status == "GRANTED":
            assert event.claim_id is not None
            assert event.resource_id not in active_claims, (
                f"overlapping granted claims for {event.resource_id}"
            )
            active_claims[event.resource_id] = event.claim_id
        elif event.operation == "release" and event.status == "RELEASED":
            assert event.claim_id is not None
            assert active_claims.get(event.resource_id) == event.claim_id
            del active_claims[event.resource_id]
        elif event.operation == "acquire" and event.status == "BUSY":
            assert event.task_id in categories["conflict"]
    assert active_claims == {}
    observations.assert_clean_teardown()

    send_calls = cast(Mapping[str, object], task_control_report.get("send_calls"))
    result_calls = cast(Mapping[str, object], task_control_report.get("result_calls"))
    cancel_calls = cast(Mapping[str, object], task_control_report.get("cancel_calls"))
    all_tasks: set[str] = set()
    for category in TASK_CATEGORIES:
        all_tasks.update(categories[category])
    for task in all_tasks:
        assert send_calls.get(task) == 1, f"send_calls[{task!r}] != 1"
        assert result_calls.get(task) == 1, f"result_calls[{task!r}] != 1"
        expected_cancel = 1 if task in categories["cancel"] else 0
        assert cancel_calls.get(task, 0) == expected_cancel

    return {
        "enqueue_count": len(observations.enqueues),
        "conflict_count": len(categories["conflict"]),
        "pose_updates": pose_updates,
        "active_claims_after_close": len(observations.active_resources),
        "pending_claims_after_close": len(observations.pending_claim_ids),
        "task_control_active_tasks": task_control.active_task_count,
        "task_control_background_tasks": task_control.background_task_count,
    }


def _validate_gateway(
    metrics: Mapping[str, object] | None,
    *,
    minimum_connections: int = 2,
) -> dict[str, object]:
    assert metrics is not None, "gateway metrics are missing"
    queue_capacity = _int_value(metrics, "queue_capacity")
    active_connections = _int_value(metrics, "active_connections")
    open_sender_tasks = _int_value(metrics, "open_sender_tasks")
    queued_frames = _int_value(metrics, "queued_frames")
    max_queue_depth = _int_value(metrics, "max_queue_depth")
    connections_opened = _int_value(metrics, "connections_opened")
    overflow_connections = _int_value(metrics, "overflow_connections")
    subscription_count = _int_value(metrics, "sdk_subscription_count")
    assert queue_capacity == 128
    assert active_connections == 0
    assert open_sender_tasks == 0
    assert queued_frames == 0
    assert max_queue_depth is not None and 0 <= max_queue_depth <= queue_capacity
    assert connections_opened is not None and connections_opened >= minimum_connections
    assert overflow_connections == 0
    assert subscription_count == 2
    assert metrics.get("dropped_terminal_task_ids") == []
    assert metrics.get("resource_failures") == []
    assert metrics.get("slow_connections_opened") == 0
    return {
        "queue_capacity": queue_capacity,
        "active_connections": active_connections,
        "open_sender_tasks": open_sender_tasks,
        "queued_frames": queued_frames,
        "max_queue_depth": max_queue_depth,
        "connections_opened": connections_opened,
        "overflow_connections": overflow_connections,
        "sdk_subscription_count": subscription_count,
    }


def _validate_browser_result(
    result: Mapping[str, object],
    *,
    categories: Mapping[str, set[str]],
) -> None:
    assert result.get("status") == "PASSED", result.get("error")
    assert _number_value(result, "requested_duration_ms") == SOAK_DURATION_S * 1000.0
    observation_ms = _number_value(result, "observation_elapsed_ms")
    assert observation_ms is not None and observation_ms >= SOAK_DURATION_S * 1000.0
    cycles_started = _int_value(result, "cycles_started")
    cycles_completed = _int_value(result, "cycles_completed")
    assert cycles_started is not None and cycles_completed is not None
    assert cycles_started >= cycles_completed > 0
    assert _int_value(result, "second_page_task_posts") == 0
    blocked = _int_value(result, "blocked_second_page_reconnects")
    assert blocked is not None and blocked >= 0
    assert result.get("page_errors") == []
    browser_version = _string_value(result, "browser_version")
    assert browser_version is not None and browser_version.strip()
    raw_categories = _mapping(result.get("task_categories"), label="task_categories")
    for category in TASK_CATEGORIES:
        listed = raw_categories.get(category)
        assert isinstance(listed, list)
        result_ids = {item for item in cast(list[object], listed) if isinstance(item, str)}
        assert result_ids == categories[category]


def read_soak_events(
    path: Path,
    *,
    allow_partial: bool,
) -> list[dict[str, object]]:
    """Read one sanitized A7-10 event stream without exposing private helpers."""
    return _read_events(path, allow_partial=allow_partial)


def validate_soak_events(
    events: Sequence[Mapping[str, object]],
) -> tuple[
    dict[str, set[str]],
    list[object],
    dict[str, dict[str, float | int]],
    float,
]:
    """Validate the exact A7-10 event matrix for process and image drivers."""
    submitted, segments, latencies, longest_gap_s = _validate_events(events)
    return submitted, list(segments), latencies, longest_gap_s


def validate_soak_browser_result(
    result: Mapping[str, object],
    *,
    categories: Mapping[str, set[str]],
) -> None:
    """Validate the browser-authored A7-10 result summary."""
    _validate_browser_result(result, categories=categories)


def _samples_summary(samples_path: Path) -> tuple[int, dict[str, dict[str, float | int]], int]:
    with samples_path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert rows, "samples.csv is empty"
    observation_rows = [row for row in rows if row.get("phase") == "observation"]
    assert len(observation_rows) >= int(SOAK_DURATION_S / SAMPLE_INTERVAL_S) + 1
    for row in rows:
        assert not row.get("sample_error"), f"sampling error: {row.get('sample_error')}"

    rss_by_process: dict[str, list[int]] = {}
    cpu_by_process: dict[str, list[float]] = {}
    for row in rows:
        raw = row.get("service_metrics_json")
        if not raw:
            continue
        metrics = _mapping(json.loads(raw), label="service_metrics_json")
        for name, raw_metric in metrics.items():
            metric = _mapping(raw_metric, label=f"service_metrics[{name}]")
            rss = _int_value(metric, "rss_kb")
            cpu = _number_value(metric, "cpu_pct")
            if rss is not None:
                rss_by_process.setdefault(name, []).append(rss)
            if cpu is not None:
                cpu_by_process.setdefault(name, []).append(cpu)
    process_summary: dict[str, dict[str, float | int]] = {}
    for name in sorted(set(rss_by_process) | set(cpu_by_process)):
        rss_values = rss_by_process.get(name, [])
        cpu_values = cpu_by_process.get(name, [])
        process_summary[name] = {
            "rss_min_kb": min(rss_values) if rss_values else 0,
            "rss_max_kb": max(rss_values) if rss_values else 0,
            "cpu_pct_max": round(max(cpu_values), 3) if cpu_values else 0.0,
        }
    return len(rows), process_summary, len(observation_rows)


def _write_pass_summary(
    path: Path,
    *,
    run_id: str,
    candidate_commit: str,
    browser_result: Mapping[str, object],
    categories: Mapping[str, set[str]],
    segments: Sequence[_SegmentSummary],
    latencies: Mapping[str, Mapping[str, float | int]],
    longest_gap_s: float,
    runtime_summary: Mapping[str, object],
    gateway_summary: Mapping[str, object],
    process_summary: Mapping[str, Mapping[str, float | int]],
    sample_count: int,
    observation_sample_count: int,
) -> None:
    observation_s = float(_number_value(browser_result, "observation_elapsed_ms") or 0.0) / 1000.0
    cycles_completed = _int_value(browser_result, "cycles_completed")
    cycles_started = _int_value(browser_result, "cycles_started")
    enqueue_count = runtime_summary.get("enqueue_count")
    conflict_count = runtime_summary.get("conflict_count")
    pose_updates = runtime_summary.get("pose_updates")
    active_claims = runtime_summary.get("active_claims_after_close")
    pending_claims = runtime_summary.get("pending_claims_after_close")
    tc_active = runtime_summary.get("task_control_active_tasks")
    tc_background = runtime_summary.get("task_control_background_tasks")
    ws_active = gateway_summary.get("active_connections")
    ws_senders = gateway_summary.get("open_sender_tasks")
    ws_queued = gateway_summary.get("queued_frames")
    ws_peak = gateway_summary.get("max_queue_depth")
    ws_capacity = gateway_summary.get("queue_capacity")
    lines = [
        f"# A7-10 连续混合运行报告: {run_id}",
        "",
        "- 结果: PASS",
        f"- 候选提交: `{candidate_commit}`",
        f"- 浏览器版本: `{_string_value(browser_result, 'browser_version')}`",
        f"- 控制端连续观察: `{observation_s:.2f}` 秒 (要求 3600 秒)",
        f"- 完成循环: `{cycles_completed}` / 启动 `{cycles_started}`",
        f"- 最长无完成工作间隔: `{longest_gap_s:.2f}` 秒",
        f"- 采样行: `{sample_count}` (观察阶段 `{observation_sample_count}` 行, 每分钟 1 行)",
        "- 配置: 三台 Mock, 两个真实页面, 正常容量 `max_tasks=64`, "
        "资源保留 60 秒, 队列容量 128, 真实单调时钟, 无故障注入.",
        "",
        "## 业务操作完成数",
        "",
        "| 类型 | 观察到完成的任务数 |",
        "|---|---:|",
    ]
    for category in TASK_CATEGORIES:
        lines.append(f"| `{category}` | {len(categories[category])} |")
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
    for segment in segments:
        lines.append(
            f"| {segment.index} | {segment.start_s}-{segment.end_s}s | {segment.normal} | "
            f"{segment.cancel} | {segment.conflict_holder} | {segment.conflict} | "
            f"{segment.reacquire} | {segment.second_normal} | {segment.second_delayed} | "
            f"{segment.second_reconnect} |"
        )
    lines.extend(
        [
            "",
            "## 控制耗时 (毫秒)",
            "",
            "| 操作 | 样本 | p50 | p95 | p99 |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for operation, values in latencies.items():
        lines.append(
            f"| `{operation}` | {values.get('count', 0)} | {values.get('p50', 0.0)} | "
            f"{values.get('p95', 0.0)} | {values.get('p99', 0.0)} |"
        )
    lines.extend(
        [
            "",
            "## 回收与一致性",
            "",
            f"- 实际入队数: `{enqueue_count}`; 冲突任务: `{conflict_count}`; 重复入队: 0.",
            f"- Mock 位姿更新数: `{pose_updates}`; 关闭后活动 Claim: `{active_claims}`; "
            f"待核实 Claim: `{pending_claims}`.",
            f"- Task Control 关闭后活动任务: `{tc_active}`; 后台任务: `{tc_background}`; "
            "保留期后终态记录: 0.",
            f"- Gateway 页面关闭后: 活动连接 `{ws_active}`, 发送任务 `{ws_senders}`, "
            f"待发帧 `{ws_queued}`; 队列峰值 `{ws_peak}` / `{ws_capacity}`.",
            "- 两个页面关闭后等待真实 60 秒保留期, 并触发既有列表/设备读取清理; "
            "任务记录与资源近期决定均清零.",
            "- 第二页执行正常接收, 暂缓消费, 断开重连; 重连后快照 revision 不回退, "
            "额外任务 POST 为 0.",
            "",
            "## 进程资源峰值",
            "",
            "| 进程 | 最小 RSS (kB) | 最大 RSS (kB) | 最大 CPU 百分比 |",
            "|---|---:|---:|---:|",
        ]
    )
    for name, values in process_summary.items():
        lines.append(
            f"| `{name}` | {values.get('rss_min_kb', 0)} | {values.get('rss_max_kb', 0)} | "
            f"{values.get('cpu_pct_max', 0.0)} |"
        )
    lines.extend(
        [
            "",
            "## 证据与边界",
            "",
            "- 同目录保留 `run.json`, `events.jsonl`, `samples.csv`, `browser-result.json`, "
            "`browser-junit.xml`, `playwright.log` 与服务日志副本.",
            "- 本报告覆盖 P7-06 / A7-10 本地真实进程站点连续运行; 不替代 A8-01 "
            "空缓存断网主机, 真实异机浏览器或 A8-08 独立人员签收.",
        ]
    )
    rendered = "\n".join(lines) + "\n"
    assert_sanitized(rendered)
    path.write_text(rendered, encoding="utf-8")


def _write_failure_summary(path: Path, *, run_id: str, error: BaseException) -> None:
    rendered = "\n".join(
        [
            f"# A7-10 连续混合运行报告: {run_id}",
            "",
            "- 结果: FAIL",
            f"- 错误: `{type(error).__name__}: {error}`",
            "- 已保留同目录下的浏览器日志, Playwright 失败产物 (若已生成), 采样文件和服务日志副本.",
            "",
        ]
    )
    assert_sanitized(rendered)
    path.write_text(rendered, encoding="utf-8")


def _copy_service_logs(site: Phase6Site, output_dir: Path) -> None:
    destination = output_dir / "service-logs"
    destination.mkdir(parents=True, exist_ok=True)
    for name, source in site.service_log_paths().items():
        if source.is_file():
            shutil.copy2(source, destination / f"{name}.log")


def _output_directory(run_id: str) -> Path:
    override = os.environ.get("PHASE7_SOAK_OUTPUT_DIR")
    if override is not None and override.strip():
        path = Path(override)
        return path if path.is_absolute() else ROOT / path
    return ROOT / ".artifacts" / "phase7" / run_id


def _evidence_directory_label(output_dir: Path) -> str:
    try:
        return output_dir.relative_to(ROOT).as_posix()
    except ValueError:
        return output_dir.name


@pytest.mark.asyncio
async def test_realtime_phase7_site_completes_navigation_without_virtual_clock(
    phase7_site: SiteFactory,
) -> None:
    with phase7_site(
        task_control_worker=True,
        gateway_metrics=True,
        real_time=True,
    ) as site:
        async with httpx.AsyncClient(base_url=site.gateway_url, timeout=10.0) as client:
            response = await client.post(
                "/api/v1/tasks",
                json=move_payload(
                    request_id=str(uuid4()),
                    speed_mps=2.0,
                    device_id="UAV-001",
                    frame_id="map2",
                    x=10.0,
                    y=15.0,
                ),
            )
            assert response.status_code == 202, response.text
            task = task_id(response_object(response))
            await wait_task_status(client, task, status="SUCCEEDED", timeout=30.0)
            await wait_resource(client, "UAV-001", status="FREE", timeout=15.0)

    assert site.resource_report is not None
    assert site.device_report is not None
    assert site.task_control_report is not None
    observations = RunObservations.from_reports(
        resource_report=site.resource_report,
        device_report=site.device_report,
    )
    command = observations.assert_single_enqueue(task_id=task, device_id="UAV-001")
    assert command.status == "SUCCEEDED"
    observations.assert_claim_lifecycle(
        task_id=task,
        device_id="UAV-001",
        expected_claim_ids=(command.claim_id,),
    )
    observations.assert_clean_teardown()
    task_control = TaskControlObservations.from_report(site.task_control_report)
    task_control.assert_stopped()
    assert site.device_report.get("mock_clock_mode") == "real"
    assert site.device_report.get("ticks") == []
    assert _int_value(site.device_report, "pose_update_count") is not None
    assert site.task_control_report.get("clock_mode") == "real"
    gateway = _validate_gateway(site.gateway_metrics, minimum_connections=0)
    assert gateway["active_connections"] == 0


def test_mixed_run_event_summary_requires_work_in_all_twelve_segments(
    tmp_path: Path,
) -> None:
    events: list[dict[str, object]] = [
        {"event": "observation_started", "relative_s": 0.0},
        {"event": "observation_completed", "relative_s": 3600.0, "duration_ms": 3_600_000.0},
    ]
    for segment in range(SEGMENT_COUNT):
        center = segment * SEGMENT_DURATION_S + 150.0
        for category in SEGMENT_CATEGORIES:
            task = f"{segment}-{category}"
            events.append(
                {
                    "event": "task_submitted",
                    "operation": category,
                    "task_id": task,
                    "relative_s": center,
                }
            )
            events.append(
                {
                    "event": "task_completed",
                    "operation": category,
                    "task_id": task,
                    "relative_s": center + 1.0,
                    "duration_ms": 100.0,
                }
            )
        for mode in SECOND_PAGE_MODES:
            events.append(
                {
                    "event": "second_page_operation",
                    "operation": mode,
                    "relative_s": center + 2.0,
                    "duration_ms": 50.0,
                }
            )

    submitted, segments, latencies, longest_gap_s = _validate_events(events)
    assert len(submitted["normal"]) == SEGMENT_COUNT
    assert len(segments) == SEGMENT_COUNT
    assert all(segment.conflict == 1 for segment in segments)
    assert latencies["normal"]["count"] == SEGMENT_COUNT
    assert longest_gap_s <= SEGMENT_DURATION_S
    assert _percentile([10.0, 20.0, 30.0, 40.0], 0.5) == 25.0

    missing_segment = 5
    without_conflict = [
        event for event in events if event.get("task_id") != f"{missing_segment}-conflict"
    ]
    with pytest.raises(AssertionError, match="lacks completed conflict workload"):
        _validate_events(without_conflict)

    summary_path = tmp_path / "summary.md"
    _write_pass_summary(
        summary_path,
        run_id="synthetic-a7-10",
        candidate_commit="a" * 40,
        browser_result={
            "browser_version": "synthetic-browser",
            "observation_elapsed_ms": 3_600_000.0,
            "cycles_started": 12,
            "cycles_completed": 12,
        },
        categories=submitted,
        segments=segments,
        latencies=latencies,
        longest_gap_s=longest_gap_s,
        runtime_summary={
            "enqueue_count": 60,
            "conflict_count": 12,
            "pose_updates": 120,
            "active_claims_after_close": 0,
            "pending_claims_after_close": 0,
            "task_control_active_tasks": 0,
            "task_control_background_tasks": 0,
        },
        gateway_summary={
            "active_connections": 0,
            "open_sender_tasks": 0,
            "queued_frames": 0,
            "max_queue_depth": 4,
            "queue_capacity": 128,
        },
        process_summary={
            "device-manager": {
                "rss_min_kb": 40_000,
                "rss_max_kb": 42_000,
                "cpu_pct_max": 12.5,
            }
        },
        sample_count=63,
        observation_sample_count=61,
    )
    summary = summary_path.read_text(encoding="utf-8")
    assert "- 结果: PASS" in summary
    assert "| 11 | 3300-3600s |" in summary
    assert "`synthetic-browser`" in summary


@pytest.mark.asyncio
@pytest.mark.phase7_soak
@pytest.mark.filterwarnings("ignore:record_property is incompatible with junit_family 'xunit2'")
async def test_a7_10_mixed_run_three_mocks_two_pages_3600s(
    phase7_site: SiteFactory,
    record_property: Callable[[str, object], None],
) -> None:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    run_id = f"a7-10-{stamp}-{os.getpid()}"
    output_dir = _output_directory(run_id)
    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError(f"A7-10 output directory is not empty: {output_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)
    events_path = output_dir / "events.jsonl"
    samples_path = output_dir / "samples.csv"
    summary_path = output_dir / "summary.md"
    run_path = output_dir / "run.json"
    metadata = _initial_run_metadata(run_id)
    write_json_atomic(run_path, metadata)
    _initialize_samples_csv(samples_path)

    site_ref: Phase6Site | None = None
    logs_copied = False
    runtime_summary: dict[str, object] = {}
    gateway_summary: dict[str, object] = {}
    process_summary: dict[str, dict[str, float | int]] = {}
    categories: dict[str, set[str]] = {category: set() for category in TASK_CATEGORIES}
    segments: list[_SegmentSummary] = []
    latencies: dict[str, dict[str, float | int]] = {}
    longest_gap_s = 0.0
    sample_count = 0
    observation_sample_count = 0
    browser_result: dict[str, object] = {}

    try:
        with phase7_site(
            task_control_worker=True,
            task_control_max_tasks=64,
            task_control_result_timeout_s=60.0,
            device_faults=False,
            action_clock=False,
            action_result_timeout_s=60.0,
            action_max_goals=None,
            gateway_metrics=True,
            gateway_faults=False,
            queue_capacity=128,
            real_time=True,
        ) as site:
            site_ref = site
            async with httpx.AsyncClient(
                base_url=site.gateway_url,
                timeout=10.0,
            ) as client:
                collector = _SampleCollector(
                    site=site,
                    client=client,
                    events_path=events_path,
                    samples_path=samples_path,
                )
                execution = await _run_browser_and_sample(
                    site=site,
                    collector=collector,
                    output_dir=output_dir,
                    run_id=run_id,
                )
                browser_result = _read_json_object(output_dir / "browser-result.json")
                if browser_result.get("status") != "PASSED":
                    raise AssertionError(f"browser result was not PASSED: {browser_result!r}")

                events = _read_events(events_path, allow_partial=False)
                writer = _JsonlEventWriter(events_path, run_id, events)
                retention_started_rel = time.monotonic() - execution.observation_started_monotonic
                before = await _collect_transport_snapshot(client, site)
                writer.append(
                    "retention_before",
                    relative_s=retention_started_rel,
                    operation="real_retention_cleanup",
                    result="observed",
                    detail=before,
                )
                retention_deadline = execution.browser_exit_monotonic + RETENTION_WAIT_S
                remaining = retention_deadline - time.monotonic()
                if remaining > 0.0:
                    await asyncio.sleep(remaining)

                cleanup_deadline = time.monotonic() + 30.0
                after: dict[str, object] = {}
                while True:
                    after = await _collect_transport_snapshot(client, site)
                    if (
                        after.get("active_tasks") == 0
                        and after.get("retained_tasks") == 0
                        and after.get("occupied_resources") == 0
                    ):
                        break
                    if time.monotonic() >= cleanup_deadline:
                        raise AssertionError(f"retention cleanup did not converge: {after!r}")
                    await asyncio.sleep(1.0)
                retention_after_rel = time.monotonic() - execution.observation_started_monotonic
                await collector.collect(
                    relative_s=retention_after_rel,
                    phase="retention_after",
                )
                writer.append(
                    "retention_after",
                    relative_s=retention_after_rel,
                    operation="real_retention_cleanup",
                    result="ok",
                    detail=after,
                )

        assert site_ref is not None
        _copy_service_logs(site_ref, output_dir)
        logs_copied = True
        events = _read_events(events_path, allow_partial=False)
        submitted, segments, latencies, longest_gap_s = _validate_events(events)
        categories = submitted
        _validate_browser_result(browser_result, categories=categories)
        runtime_summary = _validate_reports(site=site_ref, categories=categories)
        gateway_summary = _validate_gateway(site_ref.gateway_metrics)
        sample_count, process_summary, observation_sample_count = _samples_summary(samples_path)

        candidate_commit = _string_value(metadata, "candidate_commit")
        assert candidate_commit is not None
        _write_pass_summary(
            summary_path,
            run_id=run_id,
            candidate_commit=candidate_commit,
            browser_result=browser_result,
            categories=categories,
            segments=segments,
            latencies=latencies,
            longest_gap_s=longest_gap_s,
            runtime_summary=runtime_summary,
            gateway_summary=gateway_summary,
            process_summary=process_summary,
            sample_count=sample_count,
            observation_sample_count=observation_sample_count,
        )
        metadata.update(
            {
                "status": "PASSED",
                "finished_at_utc": _now_iso(),
                "observation_elapsed_s": round(
                    float(_number_value(browser_result, "observation_elapsed_ms") or 0.0) / 1000.0,
                    3,
                ),
                "longest_no_progress_s": round(longest_gap_s, 3),
                "task_counts": {category: len(ids) for category, ids in categories.items()},
                "segments": [asdict(segment) for segment in segments],
                "latencies_ms": latencies,
                "runtime": runtime_summary,
                "gateway": gateway_summary,
            }
        )
        write_json_atomic(run_path, metadata)
        record_summary = {
            "run_id": run_id,
            "candidate_commit": candidate_commit,
            "observation_elapsed_s": metadata["observation_elapsed_s"],
            "cycles_completed": _int_value(browser_result, "cycles_completed"),
            "task_counts": metadata["task_counts"],
            "longest_no_progress_s": metadata["longest_no_progress_s"],
            "gateway_metrics": gateway_summary,
            "runtime": runtime_summary,
            "evidence_dir": _evidence_directory_label(output_dir),
        }
        rendered_record = json.dumps(
            record_summary,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        assert_sanitized(rendered_record)
        record_property("run_record_json", rendered_record)
    except BaseException as exc:
        if site_ref is not None and not logs_copied:
            _copy_service_logs(site_ref, output_dir)
        _write_failure_summary(summary_path, run_id=run_id, error=exc)
        metadata.update(
            {
                "status": "FAILED",
                "finished_at_utc": _now_iso(),
                "error": f"{type(exc).__name__}: {exc}",
            }
        )
        write_json_atomic(run_path, metadata)
        raise
