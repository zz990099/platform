"""Sanitized per-run observations for Phase 7 reliability tests."""

from __future__ import annotations

import json
import os
import platform
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parents[3]


class ObservationError(AssertionError):
    """Raised when observed runtime evidence violates the Phase 7 invariants."""


def _dict_items(
    container: Mapping[str, object],
    key: str,
) -> tuple[Mapping[str, object], ...]:
    raw = container.get(key)
    if not isinstance(raw, list):
        raise ObservationError(f"{key} must be a list")
    items: list[Mapping[str, object]] = []
    for index, value in enumerate(cast(list[object], raw)):
        if not isinstance(value, dict):
            raise ObservationError(f"{key}[{index}] must be an object")
        items.append(cast(Mapping[str, object], value))
    return tuple(items)


def _required_string(item: Mapping[str, object], key: str, label: str) -> str:
    value = item.get(key)
    if not isinstance(value, str):
        raise ObservationError(f"{label}.{key} must be a string")
    return value


def _optional_string(item: Mapping[str, object], key: str, label: str) -> str | None:
    value = item.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ObservationError(f"{label}.{key} must be a string or absent")
    return value


def _required_int(item: Mapping[str, object], key: str, label: str) -> int:
    value = item.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ObservationError(f"{label}.{key} must be an integer")
    return value


def _required_bool(item: Mapping[str, object], key: str, label: str) -> bool:
    value = item.get(key)
    if not isinstance(value, bool):
        raise ObservationError(f"{label}.{key} must be a boolean")
    return value


def _optional_bool(item: Mapping[str, object], key: str, label: str) -> bool | None:
    value = item.get(key)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ObservationError(f"{label}.{key} must be a boolean or absent")
    return value


def _string_list(item: Mapping[str, object], key: str, label: str) -> tuple[str, ...]:
    raw = item.get(key)
    if not isinstance(raw, list):
        raise ObservationError(f"{label}.{key} must be a list")
    values = cast(list[object], raw)
    if not all(isinstance(value, str) for value in values):
        raise ObservationError(f"{label}.{key} must contain only strings")
    return tuple(cast(str, value) for value in values)


def _int_mapping(
    report: Mapping[str, object],
    key: str,
    label: str,
) -> dict[str, int]:
    raw = report.get(key)
    if not isinstance(raw, dict):
        raise ObservationError(f"{label}.{key} must be an object")
    mapping = cast(dict[object, object], raw)
    result: dict[str, int] = {}
    for map_key, map_value in mapping.items():
        if not isinstance(map_key, str):
            raise ObservationError(f"{label}.{key} keys must be strings")
        if isinstance(map_value, bool) or not isinstance(map_value, int):
            raise ObservationError(f"{label}.{key}[{map_key!r}] must be an integer")
        result[map_key] = map_value
    return result


@dataclass(frozen=True, slots=True)
class EnqueueObservation:
    sequence: int
    task_id: str
    device_id: str
    goal_id: str
    claim_id: str
    status: str | None
    stop_confirmed: bool | None


@dataclass(frozen=True, slots=True)
class ResourceEventObservation:
    sequence: int
    operation: str
    resource_id: str
    task_id: str | None
    claim_id: str | None
    status: str


@dataclass(frozen=True, slots=True)
class ActiveResourceObservation:
    owner_task_id: str
    claim_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class StopRequestObservation:
    task_id: str
    goal_id: str


@dataclass(frozen=True, slots=True)
class RunObservations:
    """Asserts against final sanitized reports from one isolated site run."""

    enqueues: tuple[EnqueueObservation, ...]
    resource_events: tuple[ResourceEventObservation, ...]
    active_resources: tuple[ActiveResourceObservation, ...]
    stop_requests: tuple[StopRequestObservation, ...]
    pending_claim_ids: tuple[str, ...]
    device_runtime_closed: bool
    device_active_sessions_after_close: int
    resource_runtime_closed: bool

    @classmethod
    def from_reports(
        cls,
        *,
        resource_report: Mapping[str, object],
        device_report: Mapping[str, object],
    ) -> RunObservations:
        enqueues: list[EnqueueObservation] = []
        for index, item in enumerate(_dict_items(device_report, "commands")):
            label = f"device.commands[{index}]"
            enqueues.append(
                EnqueueObservation(
                    sequence=_required_int(item, "sequence", label),
                    task_id=_required_string(item, "task_id", label),
                    device_id=_required_string(item, "device_id", label),
                    goal_id=_required_string(item, "goal_id", label),
                    claim_id=_required_string(item, "claim_id", label),
                    status=_optional_string(item, "status", label),
                    stop_confirmed=_optional_bool(item, "stop_confirmed", label),
                )
            )

        resource_events: list[ResourceEventObservation] = []
        for index, item in enumerate(_dict_items(resource_report, "events")):
            label = f"resource.events[{index}]"
            resource_events.append(
                ResourceEventObservation(
                    sequence=_required_int(item, "sequence", label),
                    operation=_required_string(item, "operation", label),
                    resource_id=_required_string(item, "resource_id", label),
                    task_id=_optional_string(item, "task_id", label),
                    claim_id=_optional_string(item, "claim_id", label),
                    status=_required_string(item, "status", label),
                )
            )

        active_resources: list[ActiveResourceObservation] = []
        for index, item in enumerate(_dict_items(resource_report, "active")):
            label = f"resource.active[{index}]"
            active_resources.append(
                ActiveResourceObservation(
                    owner_task_id=_required_string(item, "owner_task_id", label),
                    claim_ids=_string_list(item, "claim_ids", label),
                )
            )

        stop_requests: list[StopRequestObservation] = []
        for index, item in enumerate(_dict_items(device_report, "stop_requests")):
            label = f"device.stop_requests[{index}]"
            stop_requests.append(
                StopRequestObservation(
                    task_id=_required_string(item, "task_id", label),
                    goal_id=_required_string(item, "goal_id", label),
                )
            )

        pending_claim_ids: list[str] = []
        for index, item in enumerate(_dict_items(device_report, "pending_claims_before_close")):
            pending_claim_ids.append(
                _required_string(
                    item,
                    "claim_id",
                    f"device.pending_claims_before_close[{index}]",
                )
            )

        return cls(
            enqueues=tuple(enqueues),
            resource_events=tuple(resource_events),
            active_resources=tuple(active_resources),
            stop_requests=tuple(stop_requests),
            pending_claim_ids=tuple(pending_claim_ids),
            device_runtime_closed=_required_bool(
                device_report,
                "runtime_closed",
                "device",
            ),
            device_active_sessions_after_close=_required_int(
                device_report,
                "active_sessions_after_close",
                "device",
            ),
            resource_runtime_closed=_required_bool(
                resource_report,
                "runtime_closed",
                "resource",
            ),
        )

    def enqueues_for_task(self, task_id: str) -> tuple[EnqueueObservation, ...]:
        return tuple(item for item in self.enqueues if item.task_id == task_id)

    def resource_events_for_task(self, task_id: str) -> tuple[ResourceEventObservation, ...]:
        return tuple(item for item in self.resource_events if item.task_id == task_id)

    def assert_single_enqueue(self, *, task_id: str, device_id: str) -> EnqueueObservation:
        rows = self.enqueues_for_task(task_id)
        if len(rows) != 1:
            goals = [row.goal_id for row in rows]
            if len(goals) != len(set(goals)):
                detail = f"duplicate enqueue detected: {goals!r}"
            else:
                detail = f"expected exactly one enqueue, found {len(rows)}"
            raise ObservationError(f"task {task_id!r}: {detail}")
        row = rows[0]
        if row.device_id != device_id:
            raise ObservationError(
                f"task {task_id!r} enqueued on {row.device_id!r}, expected {device_id!r}"
            )
        if row.claim_id != row.goal_id:
            raise ObservationError(
                f"task {task_id!r} claim_id {row.claim_id!r} != goal_id {row.goal_id!r}"
            )
        return row

    def assert_no_enqueue(self, task_id: str) -> None:
        rows = self.enqueues_for_task(task_id)
        if rows:
            raise ObservationError(
                f"task {task_id!r} must not enqueue, found goals {[row.goal_id for row in rows]!r}"
            )

    def assert_no_resource_events(self, task_id: str) -> None:
        events = self.resource_events_for_task(task_id)
        if events:
            raise ObservationError(
                f"task {task_id!r} must not touch resources, found "
                f"{[(event.operation, event.status) for event in events]!r}"
            )

    def assert_stop_request(self, *, task_id: str, goal_id: str) -> None:
        matches = [
            item.goal_id
            for item in self.stop_requests
            if item.task_id == task_id and item.goal_id == goal_id
        ]
        if matches != [goal_id]:
            raise ObservationError(
                f"task {task_id!r} goal {goal_id!r} must have exactly one stop request"
            )

    def assert_claim_lifecycle(
        self,
        *,
        task_id: str,
        device_id: str,
        expected_claim_ids: Sequence[str],
    ) -> None:
        expected = tuple(expected_claim_ids)
        events = self.resource_events_for_task(task_id)
        acquired = [
            event for event in events if event.operation == "acquire" and event.status == "GRANTED"
        ]
        acquired_ids: list[str] = []
        for event in acquired:
            if event.claim_id is None:
                raise ObservationError(f"task {task_id!r} GRANTED acquire lacks claim_id")
            acquired_ids.append(event.claim_id)
        if sorted(acquired_ids) != sorted(expected):
            raise ObservationError(
                f"task {task_id!r} acquired claims {sorted(acquired_ids)!r}, "
                f"expected {sorted(expected)!r}"
            )
        self.assert_release_claims(task_id=task_id, expected_claim_ids=expected)
        released = [
            event for event in events if event.operation == "release" and event.status == "RELEASED"
        ]
        for claim_id in expected:
            acquires = [event for event in acquired if event.claim_id == claim_id]
            releases = [event for event in released if event.claim_id == claim_id]
            if len(acquires) != 1 or len(releases) != 1:
                raise ObservationError(
                    f"task {task_id!r} claim {claim_id!r} must have one acquire and one release"
                )
            acquire = acquires[0]
            release = releases[0]
            if acquire.resource_id != device_id or release.resource_id != device_id:
                raise ObservationError(
                    f"task {task_id!r} claim {claim_id!r} touched another resource"
                )
            if acquire.sequence >= release.sequence:
                raise ObservationError(f"task {task_id!r} claim {claim_id!r} released before grant")

    def assert_release_claims(
        self,
        *,
        task_id: str,
        expected_claim_ids: Sequence[str],
    ) -> None:
        expected = tuple(expected_claim_ids)
        released_ids: list[str] = []
        for event in self.resource_events_for_task(task_id):
            if event.operation != "release" or event.status != "RELEASED":
                continue
            if event.claim_id is None:
                raise ObservationError(f"task {task_id!r} RELEASED release lacks claim_id")
            released_ids.append(event.claim_id)
        if sorted(released_ids) != sorted(expected):
            raise ObservationError(
                f"task {task_id!r} release set mismatch; possible unexpected or sibling "
                f"claim release: actual={sorted(released_ids)!r}, expected={sorted(expected)!r}"
            )

    def assert_conflict(self, *, task_id: str, device_id: str) -> None:
        events = self.resource_events_for_task(task_id)
        acquires = [event for event in events if event.operation == "acquire"]
        if len(acquires) != 1:
            raise ObservationError(
                f"conflict task {task_id!r} must have exactly one acquire, found {len(acquires)}"
            )
        acquire = acquires[0]
        if acquire.resource_id != device_id or acquire.status != "BUSY":
            raise ObservationError(
                f"conflict task {task_id!r} acquire was "
                f"{acquire.resource_id!r}/{acquire.status!r}, expected {device_id!r}/BUSY"
            )
        if any(event.operation == "release" for event in events):
            raise ObservationError(f"conflict task {task_id!r} must not release resources")

    def assert_active_claim_set(self, expected_by_task: Mapping[str, Sequence[str]]) -> None:
        actual: dict[str, list[str]] = {}
        for row in self.active_resources:
            actual.setdefault(row.owner_task_id, []).extend(row.claim_ids)
        actual_normalized = {
            task_id: sorted(claim_ids) for task_id, claim_ids in actual.items() if claim_ids
        }
        expected_normalized = {
            task_id: sorted(claim_ids)
            for task_id, claim_ids in expected_by_task.items()
            if claim_ids
        }
        if actual_normalized != expected_normalized:
            raise ObservationError(
                f"active claim set mismatch: actual={actual_normalized!r}, "
                f"expected={expected_normalized!r}"
            )

    def assert_clean_teardown(self) -> None:
        self.assert_active_claim_set({})
        if self.pending_claim_ids:
            raise ObservationError(
                f"device manager closed with pending claims {self.pending_claim_ids!r}"
            )
        if not self.resource_runtime_closed:
            raise ObservationError("resource manager runtime did not close")
        if not self.device_runtime_closed:
            raise ObservationError("device manager runtime did not close")
        if self.device_active_sessions_after_close != 0:
            raise ObservationError(
                "device manager retained sessions after close: "
                f"{self.device_active_sessions_after_close}"
            )


@dataclass(frozen=True, slots=True)
class TaskControlObservations:
    """Task Control counters and close state from one test-worker run."""

    send_calls: dict[str, int]
    result_calls: dict[str, int]
    cancel_calls: dict[str, int]
    active_task_count: int
    background_task_count: int
    runtime_closed: bool

    @classmethod
    def from_report(cls, report: Mapping[str, object]) -> TaskControlObservations:
        return cls(
            send_calls=_int_mapping(report, "send_calls", "task_control"),
            result_calls=_int_mapping(report, "result_calls", "task_control"),
            cancel_calls=_int_mapping(report, "cancel_calls", "task_control"),
            active_task_count=_required_int(
                report,
                "active_task_count",
                "task_control",
            ),
            background_task_count=_required_int(
                report,
                "background_task_count",
                "task_control",
            ),
            runtime_closed=_required_bool(report, "runtime_closed", "task_control"),
        )

    def assert_stopped(self) -> None:
        if not self.runtime_closed:
            raise ObservationError("task control runtime did not close")
        if self.active_task_count != 0:
            raise ObservationError(
                f"task control closed with {self.active_task_count} active tasks"
            )
        if self.background_task_count != 0:
            raise ObservationError(
                f"task control closed with {self.background_task_count} background tasks"
            )


def _git_stdout(*args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed with status {result.returncode}")
    return result.stdout.strip()


def collect_run_metadata(
    *,
    profile: str,
    parameters: Mapping[str, object],
) -> dict[str, object]:
    """Build sanitized version metadata without local paths or credentials."""
    raw_toolchain: object = json.loads((ROOT / "toolchain.lock.json").read_text(encoding="utf-8"))
    if not isinstance(raw_toolchain, dict):
        raise ObservationError("toolchain.lock.json must contain an object")
    toolchain = cast(dict[str, object], raw_toolchain)
    return {
        "candidate_commit": _git_stdout("rev-parse", "HEAD"),
        "worktree_clean": _git_stdout("status", "--porcelain", "--untracked-files=normal") == "",
        "python": platform.python_version(),
        "profile": profile,
        "parameters": dict(parameters),
        "toolchain": dict(toolchain),
        "started_at_utc": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }


def write_json_atomic(path: Path, payload: Mapping[str, object]) -> None:
    rendered = json.dumps(dict(payload), ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(rendered, encoding="utf-8")
    temporary.replace(path)
