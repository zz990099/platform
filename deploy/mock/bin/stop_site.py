#!/usr/bin/env python3
"""Orderly stop for one isolated command-platform Mock site."""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import cast

from check_site import (
    DEFAULT_GATEWAY_URL,
    DEFAULT_SUPERVISOR_CONFIG,
    DEFAULT_SUPERVISORCTL,
    EXPECTED_PROGRAMS,
    read_supervisor_statuses,
)

from command_platform_runtime.site_control import (
    SiteControlError,
    SiteControlStore,
    SiteState,
)

DEFAULT_CONTROL_ROOT = Path("/run/command-platform")
DEFAULT_TIMEOUT_S = 15.0
DEFAULT_STATUS_MAX_AGE_S = 3.0
_ACTIVE_TASK_STATUSES = frozenset({"PENDING", "RUNNING", "CANCELING"})
_PROCESS_DOWN_STATES = frozenset({"EXITED", "STOPPED"})


class StopSiteError(RuntimeError):
    """Raised when one orderly-stop precondition or acknowledgement fails."""


def _wait_until(
    predicate: Callable[[], object | None],
    *,
    timeout_s: float,
    label: str,
) -> object:
    deadline = time.monotonic() + timeout_s
    while True:
        result = predicate()
        if result:
            return result
        if time.monotonic() >= deadline:
            raise StopSiteError(f"timed out after {timeout_s:g}s waiting for {label}")
        time.sleep(0.05)


def _read_programs(
    *,
    supervisorctl: Path,
    supervisor_config: Path,
) -> tuple[dict[str, str], int, str]:
    statuses, returncode, stderr = read_supervisor_statuses(
        supervisorctl=supervisorctl,
        supervisor_config=supervisor_config,
    )
    return (
        {program: statuses.get(program, "MISSING") for program in EXPECTED_PROGRAMS},
        returncode,
        stderr,
    )


def _get_json(base_url: str, path: str, *, timeout: float = 3.0) -> dict[str, object]:
    url = f"{base_url.rstrip('/')}{path}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            status = response.status
            body = response.read()
    except (OSError, urllib.error.URLError, TimeoutError) as exc:
        raise StopSiteError(f"GET {path} failed: {exc}") from exc
    if status != 200:
        raise StopSiteError(f"GET {path} returned HTTP {status}")
    try:
        payload: object = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StopSiteError(f"GET {path} returned invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise StopSiteError(f"GET {path} must return a JSON object")
    return cast(dict[str, object], payload)


def _wait_for_task_control_confirmation(
    store: SiteControlStore,
    *,
    draining_generation: str,
    timeout_s: float,
) -> dict[str, object]:
    def confirmed() -> dict[str, object] | None:
        admission = store.read_admission_confirmation("task-control")
        status = store.read_status(
            "task-control",
            max_age_s=DEFAULT_STATUS_MAX_AGE_S,
        )
        if admission is None or status is None:
            return None
        if admission.get("accepting") is not False or status.get("accepting") is not False:
            return None
        if admission.get("marker_generation") != draining_generation:
            return None
        return {"admission": admission, "status": status}

    result = _wait_until(
        confirmed,
        timeout_s=timeout_s,
        label="Task Control draining confirmation",
    )
    return cast(dict[str, object], result)


def _collect_blockers(
    store: SiteControlStore,
    *,
    gateway_url: str,
) -> tuple[list[str], dict[str, object]]:
    blockers: list[str] = []
    facts: dict[str, object] = {}

    task_status = store.read_status("task-control", max_age_s=DEFAULT_STATUS_MAX_AGE_S)
    if task_status is None:
        blockers.append("Task Control status record is missing or stale")
    else:
        facts["task_control"] = task_status
        active_tasks = task_status.get("active_tasks")
        if isinstance(active_tasks, bool) or not isinstance(active_tasks, int):
            blockers.append("Task Control active_tasks is invalid")
        elif active_tasks != 0:
            blockers.append(f"Task Control still tracks {active_tasks} active task(s)")

    try:
        task_payload = _get_json(gateway_url, "/api/v1/tasks")
        raw_tasks = task_payload.get("tasks")
        if not isinstance(raw_tasks, list):
            blockers.append("Gateway task list does not contain tasks")
        else:
            task_rows = cast(list[object], raw_tasks)
            facts["task_count"] = len(task_rows)
            unknown_tasks: list[str] = []
            for index, raw_task in enumerate(task_rows):
                if not isinstance(raw_task, Mapping):
                    blockers.append(f"task[{index}] is not an object")
                    continue
                task = cast(Mapping[str, object], raw_task)
                task_id = task.get("task_id")
                status_name = task.get("status")
                if status_name in _ACTIVE_TASK_STATUSES:
                    blockers.append(f"task {task_id!r} is still {status_name}")
                elif status_name == "UNKNOWN" and isinstance(task_id, str):
                    unknown_tasks.append(task_id)
            if unknown_tasks:
                facts["unknown_tasks"] = unknown_tasks
    except StopSiteError as exc:
        blockers.append(str(exc))

    try:
        devices_payload = _get_json(gateway_url, "/api/v1/devices")
        raw_devices = devices_payload.get("devices")
        if not isinstance(raw_devices, list):
            blockers.append("Gateway device list does not contain devices")
        else:
            device_rows = cast(list[object], raw_devices)
            facts["device_count"] = len(device_rows)
            for index, raw_device in enumerate(device_rows):
                if not isinstance(raw_device, Mapping):
                    blockers.append(f"device[{index}] is not an object")
                    continue
                device = cast(Mapping[str, object], raw_device)
                device_id = device.get("device_id", f"device[{index}]")
                if device.get("state_error") is not None:
                    blockers.append(f"device {device_id!r} state is not authoritative")
                if device.get("resource_error") is not None:
                    blockers.append(f"device {device_id!r} resource is not authoritative")
                resource = device.get("resource")
                if not isinstance(resource, Mapping):
                    blockers.append(f"device {device_id!r} has no resource summary")
                    continue
                resource_status = cast(Mapping[str, object], resource).get("status")
                if resource_status != "FREE":
                    blockers.append(
                        f"device {device_id!r} resource is {resource_status!r}, expected FREE"
                    )
    except StopSiteError as exc:
        blockers.append(str(exc))

    resource_status = store.read_status(
        "resource-manager",
        max_age_s=DEFAULT_STATUS_MAX_AGE_S,
    )
    if resource_status is None:
        blockers.append("Resource Manager status record is missing or stale")
    else:
        facts["resource_manager"] = resource_status
        active_resources = resource_status.get("active_resources")
        active_claims = resource_status.get("active_claims")
        if active_resources != 0:
            blockers.append(f"Resource Manager reports {active_resources!r} active resource(s)")
        if active_claims != 0:
            blockers.append(f"Resource Manager reports {active_claims!r} active claim(s)")
    return blockers, facts


def _send_command(
    store: SiteControlStore,
    role: str,
    command: str,
    *,
    timeout_s: float,
) -> dict[str, object]:
    request = store.write_command(role, command)
    result = _wait_until(
        lambda: store.read_command_result(role, request_id=request.request_id),
        timeout_s=timeout_s,
        label=f"{role} {command} result",
    )
    return cast(dict[str, object], result)


def _wait_program_state(
    program: str,
    *,
    supervisorctl: Path,
    supervisor_config: Path,
    states: frozenset[str],
    timeout_s: float,
) -> str:
    def observed() -> str | None:
        statuses, _returncode, _stderr = _read_programs(
            supervisorctl=supervisorctl,
            supervisor_config=supervisor_config,
        )
        status = statuses[program]
        return status if status in states else None

    result = _wait_until(
        observed,
        timeout_s=timeout_s,
        label=f"{program} state in {sorted(states)!r}",
    )
    return cast(str, result)


def _stop_router(
    *,
    supervisorctl: Path,
    supervisor_config: Path,
    timeout_s: float,
) -> None:
    try:
        result = subprocess.run(
            [
                str(supervisorctl),
                "-c",
                str(supervisor_config),
                "stop",
                "zenoh-router",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StopSiteError(f"failed to stop zenoh-router: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise StopSiteError(f"supervisorctl stop zenoh-router exited {result.returncode}: {detail}")
    _wait_program_state(
        "zenoh-router",
        supervisorctl=supervisorctl,
        supervisor_config=supervisor_config,
        states=_PROCESS_DOWN_STATES,
        timeout_s=timeout_s,
    )


def _close_role(
    store: SiteControlStore,
    *,
    role: str,
    program: str,
    supervisorctl: Path,
    supervisor_config: Path,
    timeout_s: float,
) -> dict[str, object]:
    result = _send_command(store, role, "close", timeout_s=timeout_s)
    if result.get("accepted") is not True:
        raise StopSiteError(
            f"{role} refused close: {result.get('reason', 'UNKNOWN')} "
            f"details={result.get('details', {})!r}"
        )
    _wait_program_state(
        program,
        supervisorctl=supervisorctl,
        supervisor_config=supervisor_config,
        states=_PROCESS_DOWN_STATES,
        timeout_s=timeout_s,
    )
    return result


def _all_finished(statuses: Mapping[str, str]) -> bool:
    return all(statuses[program] in _PROCESS_DOWN_STATES for program in EXPECTED_PROGRAMS)


def stop_site(args: argparse.Namespace) -> dict[str, object]:
    """Execute the full orderly stop and return a bounded local report."""
    store = SiteControlStore(args.control_root)
    supervisorctl: Path = args.supervisorctl
    supervisor_config: Path = args.supervisor_config
    timeout_s: float = args.timeout_s
    if not math.isfinite(timeout_s) or timeout_s <= 0.0:
        raise StopSiteError("timeout must be a positive finite number")
    if not store.site_dir.is_dir():
        raise StopSiteError(f"site control directory is missing: {store.site_dir}")

    initial_statuses, _exit_code, _stderr = _read_programs(
        supervisorctl=supervisorctl,
        supervisor_config=supervisor_config,
    )
    snapshot = store.snapshot()
    if snapshot.state is SiteState.DRAINING and _all_finished(initial_statuses):
        return {
            "status": "ALREADY_STOPPED",
            "programs": initial_statuses,
            "fault": store.read_fault(),
        }

    draining = store.begin_draining()
    generation = draining.get("generation")
    if not isinstance(generation, str) or not generation:
        raise StopSiteError("draining marker has no generation")

    if initial_statuses["task-control"] in _PROCESS_DOWN_STATES:
        tc_result = store.read_command_result("task-control")
        tc_admission = store.read_admission_confirmation("task-control")
        if (
            tc_result is None
            or tc_result.get("accepted") is not True
            or tc_admission is None
            or tc_admission.get("accepting") is not False
        ):
            raise StopSiteError(
                "Task Control is not running and has no accepted close acknowledgement"
            )
    else:
        _wait_for_task_control_confirmation(
            store,
            draining_generation=generation,
            timeout_s=timeout_s,
        )

    blockers, facts = _collect_blockers(store, gateway_url=args.gateway_url)
    if blockers:
        raise StopSiteError("site is not idle; processes kept running: " + "; ".join(blockers))

    prepare = _send_command(
        store,
        "device-manager",
        "stop_accepting",
        timeout_s=timeout_s,
    )
    if prepare.get("accepted") is not True:
        raise StopSiteError(
            f"Device Manager refused stop_accepting: {prepare.get('reason', 'UNKNOWN')}"
        )
    dm_status = _wait_until(
        lambda: (
            status
            if (status := store.read_status("device-manager", max_age_s=DEFAULT_STATUS_MAX_AGE_S))
            is not None
            and status.get("accepting_goals") is False
            else None
        ),
        timeout_s=timeout_s,
        label="Device Manager stopped accepting Goals",
    )
    dm_facts = cast(dict[str, object], dm_status)
    if dm_facts.get("active_goals") != {} or dm_facts.get("pending_claims") != 0:
        raise StopSiteError(
            "Device Manager still has accepted or unresolved work: "
            f"active_goals={dm_facts.get('active_goals')!r}, "
            f"pending_claims={dm_facts.get('pending_claims')!r}"
        )
    facts["device_manager"] = dm_facts

    post_prepare_blockers, post_facts = _collect_blockers(
        store,
        gateway_url=args.gateway_url,
    )
    if post_prepare_blockers:
        raise StopSiteError(
            "site state changed after Device Manager stopped accepting Goals: "
            + "; ".join(post_prepare_blockers)
        )
    facts.update(post_facts)

    facts["gateway_close"] = _close_role(
        store,
        role="web-gateway",
        program="web-gateway",
        supervisorctl=supervisorctl,
        supervisor_config=supervisor_config,
        timeout_s=timeout_s,
    )
    facts["task_control_close"] = _close_role(
        store,
        role="task-control",
        program="task-control",
        supervisorctl=supervisorctl,
        supervisor_config=supervisor_config,
        timeout_s=timeout_s,
    )
    facts["device_manager_close"] = _close_role(
        store,
        role="device-manager",
        program="device-manager",
        supervisorctl=supervisorctl,
        supervisor_config=supervisor_config,
        timeout_s=timeout_s,
    )

    resource_status = store.read_status(
        "resource-manager",
        max_age_s=DEFAULT_STATUS_MAX_AGE_S,
    )
    if resource_status is None:
        raise StopSiteError("Resource Manager status disappeared before close")
    if resource_status.get("active_resources") != 0 or resource_status.get("active_claims") != 0:
        raise StopSiteError("Resource Manager still holds active references before close")
    facts["resource_manager_close"] = _close_role(
        store,
        role="resource-manager",
        program="resource-manager",
        supervisorctl=supervisorctl,
        supervisor_config=supervisor_config,
        timeout_s=timeout_s,
    )

    _stop_router(
        supervisorctl=supervisorctl,
        supervisor_config=supervisor_config,
        timeout_s=timeout_s,
    )
    final_statuses, _exit_code, _stderr = _read_programs(
        supervisorctl=supervisorctl,
        supervisor_config=supervisor_config,
    )
    if not _all_finished(final_statuses):
        raise StopSiteError(f"one or more managed programs are still active: {final_statuses!r}")
    fault = store.read_fault()
    if fault is not None:
        facts["pre_existing_fault"] = fault
    return {
        "status": "STOPPED",
        "generation": generation,
        "programs": final_statuses,
        "evidence": facts,
    }


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse container-local orderly-stop options."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--control-root", type=Path, default=DEFAULT_CONTROL_ROOT)
    parser.add_argument("--supervisor-config", type=Path, default=DEFAULT_SUPERVISOR_CONFIG)
    parser.add_argument("--supervisorctl", type=Path, default=DEFAULT_SUPERVISORCTL)
    parser.add_argument("--gateway-url", default=DEFAULT_GATEWAY_URL)
    parser.add_argument("--timeout-s", type=float, default=DEFAULT_TIMEOUT_S)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Run one orderly stop and print a concise local result."""
    args = parse_args(argv)
    try:
        report = stop_site(args)
    except StopSiteError as exc:
        print(f"stop-site failed: {exc}", file=sys.stderr)
        return 1
    except (OSError, SiteControlError) as exc:
        print(f"stop-site failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(
        f"stop-site {report['status']}: "
        + ", ".join(
            f"{name}={state}" for name, state in cast(Mapping[str, str], report["programs"]).items()
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
