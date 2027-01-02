#!/usr/bin/env python3
"""Verify generated contract generics with Pyright positive and negative samples."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parents[1]
PYRIGHT = Path(sys.executable).with_name("pyright")

POSITIVE_SAMPLE = """\
from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.examples.v1 import compute_pb2, ping_pb2
from command_platform.inspection.v1 import inspection_pb2
from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform.devices.v1.bindings import (
    GET_LIMITS_SPEC,
    GET_LIMITS_UID,
    NAVIGATE_SPEC,
    NAVIGATE_UID,
)
from command_platform.resources.v1 import resource_pb2
from command_platform.resources.v1.bindings import RESOURCE_SERVICE_BINDINGS
from command_platform.tasks.v1 import task_control_pb2, task_pb2 as task_contract_pb2
from command_platform.tasks.v1.bindings import TASK_CONTROL_SERVICE_BINDINGS
from command_platform.web.v1 import gateway_pb2
from command_platform_sdk import ActionSpec, ServiceHandler, ServiceSpec

compute_method = (
    compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]
)
compute_spec: ActionSpec[
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
] = ActionSpec(
    compute_method,
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
)

ping_method = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Ping"]
ping_spec: ServiceSpec[ping_pb2.PingRequest, ping_pb2.PingReply] = ServiceSpec(
    ping_method,
    ping_pb2.PingRequest,
    ping_pb2.PingReply,
)

async def handle_ping(request: ping_pb2.PingRequest) -> ping_pb2.PingReply:
    return ping_pb2.PingReply(message=request.message)

handler: ServiceHandler[ping_pb2.PingRequest, ping_pb2.PingReply] = handle_ping

navigate_method = (
    navigation_pb2.DESCRIPTOR.services_by_name["Navigation"].methods_by_name["Navigate"]
)
navigate_spec: ActionSpec[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
] = ActionSpec(
    navigate_method,
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)
limits_method = (
    navigation_pb2.DESCRIPTOR.services_by_name["Navigation"].methods_by_name["GetLimits"]
)
limits_spec: ServiceSpec[navigation_pb2.GetLimitsRequest, navigation_pb2.GetLimitsReply] = (
    ServiceSpec(
        limits_method,
        navigation_pb2.GetLimitsRequest,
        navigation_pb2.GetLimitsReply,
    )
)

inspection_method = (
    inspection_pb2.DESCRIPTOR.services_by_name["Inspection"].methods_by_name["Execute"]
)
inspection_spec: ActionSpec[
    inspection_pb2.InspectionGoal,
    inspection_pb2.InspectionFeedback,
    inspection_pb2.InspectionResult,
] = ActionSpec(
    inspection_method,
    inspection_pb2.InspectionGoal,
    inspection_pb2.InspectionFeedback,
    inspection_pb2.InspectionResult,
)

list_method = (
    device_pb2.DESCRIPTOR.services_by_name["DeviceCatalog"].methods_by_name["ListDevices"]
)
list_spec: ServiceSpec[
    device_pb2.ListDevicesRequest,
    device_pb2.ListDevicesReply,
] = ServiceSpec(
    list_method,
    device_pb2.ListDevicesRequest,
    device_pb2.ListDevicesReply,
)

assert compute_spec.contract == compute_method.full_name
assert ping_spec.contract == ping_method.full_name
assert navigate_spec.contract == navigate_method.full_name
assert NAVIGATE_UID == "navigation/navigate"
assert NAVIGATE_SPEC == navigate_spec
assert limits_spec.contract == limits_method.full_name
assert GET_LIMITS_UID == "navigation/get_limits"
assert GET_LIMITS_SPEC == limits_spec
assert inspection_spec.contract == inspection_method.full_name
assert list_spec.contract == list_method.full_name
assert RESOURCE_SERVICE_BINDINGS.acquire.uid == "resources/acquire"
assert RESOURCE_SERVICE_BINDINGS.release.spec.method.name == "Release"
assert RESOURCE_SERVICE_BINDINGS.withdraw.spec.method.name == "Withdraw"
assert RESOURCE_SERVICE_BINDINGS.get.spec.method.name == "Get"
assert RESOURCE_SERVICE_BINDINGS.get_claim.spec.method.name == "GetClaim"
assert TASK_CONTROL_SERVICE_BINDINGS.list_types.spec.method.name == "ListTaskTypes"
assert resource_pb2.GetResponse.STATUS_OCCUPIED == 2
assert geometry_pb2.LocalPosition.X_FIELD_NUMBER == 2
assert task_pb2.TaskHeader.TASK_ID_FIELD_NUMBER == 1
assert task_contract_pb2.TaskSummary.STATUS_FIELD_NUMBER == 3
assert task_control_pb2.ListTasksRequest.LIMIT_FIELD_NUMBER == 3
assert move_to_pb2.MoveToParams.DESCRIPTOR.full_name == (
    "command_platform.builtin_tasks.v1.MoveToParams"
)
assert gateway_pb2.GatewayEvent.PAYLOAD_FIELD_NUMBER == 2
assert handler is handle_ping
"""

WRONG_GOAL_SAMPLE = """\
from command_platform.examples.v1 import compute_pb2, telemetry_pb2
from command_platform_sdk import ActionSpec

method = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]
spec: ActionSpec[
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
] = ActionSpec(
    method,
    telemetry_pb2.Telemetry,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
)
"""

WRONG_FEEDBACK_SAMPLE = """\
from command_platform.examples.v1 import compute_pb2, telemetry_pb2
from command_platform_sdk import ActionSpec

method = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]
spec: ActionSpec[
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
] = ActionSpec(
    method,
    compute_pb2.ComputeGoal,
    telemetry_pb2.Telemetry,
    compute_pb2.ComputeResult,
)
"""

WRONG_RESULT_SAMPLE = """\
from command_platform.examples.v1 import compute_pb2, telemetry_pb2
from command_platform_sdk import ActionSpec

method = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]
spec: ActionSpec[
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
] = ActionSpec(
    method,
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    telemetry_pb2.Telemetry,
)
"""

WRONG_HANDLER_SAMPLE = """\
from command_platform.examples.v1 import ping_pb2, telemetry_pb2
from command_platform_sdk import ServiceHandler

async def wrong_handler(request: ping_pb2.PingRequest) -> telemetry_pb2.Telemetry:
    return telemetry_pb2.Telemetry(source_id=request.message, value=0.0, sequence=0)

handler: ServiceHandler[ping_pb2.PingRequest, ping_pb2.PingReply] = wrong_handler
"""

WRONG_NAVIGATE_GOAL_SAMPLE = """\
from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform_sdk import ActionSpec

method = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"].methods_by_name["Navigate"]
spec: ActionSpec[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
] = ActionSpec(
    method,
    geometry_pb2.LocalPosition,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)
"""

WRONG_INSPECTION_FEEDBACK_SAMPLE = """\
from command_platform.common.v1 import task_pb2
from command_platform.inspection.v1 import inspection_pb2
from command_platform_sdk import ActionSpec

method = (
    inspection_pb2.DESCRIPTOR.services_by_name["Inspection"]
    .methods_by_name["Execute"]
)
spec: ActionSpec[
    inspection_pb2.InspectionGoal,
    inspection_pb2.InspectionFeedback,
    inspection_pb2.InspectionResult,
] = ActionSpec(
    method,
    inspection_pb2.InspectionGoal,
    task_pb2.TaskHeader,
    inspection_pb2.InspectionResult,
)
"""

WRONG_RESOURCE_RESPONSE_SAMPLE = """\
from command_platform.resources.v1 import resource_pb2
from command_platform_sdk import ServiceSpec

method = (
    resource_pb2.DESCRIPTOR.services_by_name["ResourceService"]
    .methods_by_name["Acquire"]
)
spec: ServiceSpec[
    resource_pb2.AcquireRequest,
    resource_pb2.AcquireResponse,
] = ServiceSpec(
    method,
    resource_pb2.ReleaseRequest,
    resource_pb2.ReleaseResponse,
)
"""

WRONG_TASK_RESPONSE_SAMPLE = """\
from command_platform.tasks.v1 import task_control_pb2
from command_platform_sdk import ServiceSpec

method = (
    task_control_pb2.DESCRIPTOR.services_by_name["TaskControlService"]
    .methods_by_name["ListTasks"]
)
spec: ServiceSpec[
    task_control_pb2.ListTasksRequest,
    task_control_pb2.ListTasksResponse,
] = ServiceSpec(
    method,
    task_control_pb2.GetTaskRequest,
    task_control_pb2.GetTaskResponse,
)
"""

SAMPLES = {
    "positive.py": POSITIVE_SAMPLE,
    "wrong_goal.py": WRONG_GOAL_SAMPLE,
    "wrong_feedback.py": WRONG_FEEDBACK_SAMPLE,
    "wrong_result.py": WRONG_RESULT_SAMPLE,
    "wrong_handler.py": WRONG_HANDLER_SAMPLE,
    "wrong_navigate_goal.py": WRONG_NAVIGATE_GOAL_SAMPLE,
    "wrong_inspection_feedback.py": WRONG_INSPECTION_FEEDBACK_SAMPLE,
    "wrong_resource_response.py": WRONG_RESOURCE_RESPONSE_SAMPLE,
    "wrong_task_response.py": WRONG_TASK_RESPONSE_SAMPLE,
}


def require_object(value: object, label: str) -> dict[str, object]:
    """Require one JSON object in the Pyright output."""
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    return cast(dict[str, object], value)


def diagnostic_errors_by_file(payload: dict[str, object]) -> dict[str, list[str]]:
    """Group error diagnostics by basename from Pyright JSON output."""
    raw_diagnostics = payload.get("generalDiagnostics")
    if not isinstance(raw_diagnostics, list):
        raise ValueError("Pyright JSON output has no generalDiagnostics list")
    errors: dict[str, list[str]] = defaultdict(list)
    for raw_diagnostic in cast(list[object], raw_diagnostics):
        diagnostic = require_object(raw_diagnostic, "Pyright diagnostic")
        if diagnostic.get("severity") != "error":
            continue
        raw_file = diagnostic.get("file")
        if not isinstance(raw_file, str):
            raise ValueError("Pyright diagnostic has no file path")
        message = diagnostic.get("message")
        if not isinstance(message, str):
            message = "unknown diagnostic"
        errors[Path(raw_file).name].append(message)
    return dict(errors)


def run_sample_suite(temporary_root: Path) -> dict[str, list[str]]:
    """Run Pyright once over all positive and negative contract samples."""
    for name, source in SAMPLES.items():
        (temporary_root / name).write_text(source, encoding="utf-8")

    config = {
        "pythonVersion": "3.12",
        "typeCheckingMode": "strict",
        "include": ["."],
        "exclude": ["**/*_pb2.py", "**/*_pb2.pyi"],
        "extraPaths": [
            str(ROOT / "middleware" / "sdk" / "src"),
            str(ROOT / "examples" / "phase1" / "contracts" / "src"),
            str(ROOT / "applications" / "inspection" / "contracts" / "src"),
            str(ROOT / "modules" / "common" / "contracts" / "src"),
            str(ROOT / "modules" / "device_manager" / "contracts" / "src"),
            str(ROOT / "modules" / "resource_manager" / "contracts" / "src"),
            str(ROOT / "modules" / "task_control" / "contracts" / "src"),
            str(ROOT / "modules" / "task_control" / "tasks" / "builtin" / "contracts" / "src"),
            str(ROOT / "modules" / "web_gateway" / "contracts" / "src"),
        ],
    }
    config_path = temporary_root / "pyrightconfig.json"
    config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")

    result = subprocess.run(
        [str(PYRIGHT), "--project", str(config_path), "--outputjson"],
        cwd=temporary_root,
        check=False,
        capture_output=True,
        text=True,
    )
    try:
        raw_payload: object = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Pyright did not return JSON:\n{result.stdout}\n{result.stderr}"
        ) from exc
    return diagnostic_errors_by_file(require_object(raw_payload, "Pyright output"))


def main() -> int:
    """Require the positive sample to pass and every negative sample to fail."""
    try:
        with tempfile.TemporaryDirectory(prefix="cp-contract-types-") as temp_dir:
            errors_by_file = run_sample_suite(Path(temp_dir))
    except (OSError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    failures: list[str] = []
    if errors_by_file.get("positive.py"):
        failures.append(
            "positive contract sample failed Pyright:\n  "
            + "\n  ".join(errors_by_file["positive.py"])
        )
    for negative in (
        "wrong_goal.py",
        "wrong_feedback.py",
        "wrong_result.py",
        "wrong_handler.py",
        "wrong_navigate_goal.py",
        "wrong_inspection_feedback.py",
        "wrong_resource_response.py",
        "wrong_task_response.py",
    ):
        if not errors_by_file.get(negative):
            failures.append(f"Pyright did not reject negative sample {negative}")
    unexpected = sorted(set(errors_by_file) - set(SAMPLES))
    if unexpected:
        failures.append("unexpected Pyright errors in: " + ", ".join(unexpected))

    if failures:
        print("Contract type gates failed:", file=sys.stderr)
        for failure in failures:
            print(f" - {failure}", file=sys.stderr)
        return 1

    print(
        "Contract type gates passed: positive sample clean; "
        "Compute/Navigate/Inspection/Resource/Task bindings accepted; "
        "Goal, Feedback, Result, handler, "
        "resource, and task response substitutions rejected by Pyright strict."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
