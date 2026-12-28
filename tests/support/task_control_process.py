"""Managed four-process harness for P5-06 Task Control acceptance."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Literal

from tests.support.device_actions_process import (
    ManagedWorker,
    force_stop,
    load_report,
    start_worker,
    stop_worker,
    wait_for_exit,
    wait_for_file,
)
from tests.support.task_control_scenarios import (
    FILE_A511_READY,
    FILE_A511_SIGNALED,
)

ROOT = Path(__file__).resolve().parents[2]
P4_RUNTIME_WORKER = Path(__file__).with_name("device_actions_runtime_worker.py")
DEVICE_WORKER = Path(__file__).with_name("task_control_device_worker.py")
TASK_CONTROL_WORKER = Path(__file__).with_name("task_control_worker.py")
PROBE_WORKER = Path(__file__).with_name("task_control_probe_worker.py")
DEVICE_MANAGER_CONFIG = ROOT / "examples" / "phase2" / "device-manager.yaml"

type Scenario = Literal["main", "faults", "capacity"]


def _write_signal(path: Path, payload: dict[str, object]) -> None:
    rendered = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(rendered, encoding="utf-8")
    temporary.replace(path)


def _wait_for_probe(
    probe: ManagedWorker,
    *,
    scenario: Scenario,
    task_control: ManagedWorker,
    control_dir: Path,
    timeout_s: float = 60.0,
) -> None:
    signaled = False
    ready_path = control_dir / FILE_A511_READY
    signaled_path = control_dir / FILE_A511_SIGNALED
    deadline = time.monotonic() + timeout_s
    while probe.process.poll() is None:
        if scenario == "main" and not signaled and ready_path.is_file():
            if task_control.process.poll() is None:
                task_control.process.terminate()
            _write_signal(
                signaled_path,
                {"time": time.monotonic(), "terminated_pid": task_control.process.pid},
            )
            signaled = True
        if time.monotonic() >= deadline:
            probe.process.kill()
            probe.process.wait(timeout=5.0)
            raise RuntimeError(
                f"probe did not finish within {timeout_s}s:\n"
                f"{probe.log_path.read_text(encoding='utf-8', errors='replace')}"
            )
        time.sleep(0.02)
    if probe.process.returncode != 0:
        raise RuntimeError(
            f"probe exited with status {probe.process.returncode}:\n"
            f"{probe.log_path.read_text(encoding='utf-8', errors='replace')}"
        )
    if scenario == "main" and not signaled:
        raise RuntimeError("main scenario exited without reaching A5-11 close handshake")


def run_four_processes(
    *,
    endpoint: str,
    tmp_path: Path,
    scenario: Scenario,
) -> tuple[
    dict[str, object],
    dict[str, object],
    dict[str, object],
    dict[str, object],
]:
    """Run Resource Manager, Device Manager, Task Control, and probe independently."""
    control_dir = tmp_path / "control"
    control_dir.mkdir()
    rm_ready = control_dir / "rm-ready.json"
    dm_ready = control_dir / "dm-ready.json"
    tc_ready = control_dir / "tc-ready.json"
    rm_report = control_dir / "rm-report.json"
    dm_report = control_dir / "dm-report.json"
    tc_report = control_dir / "tc-report.json"
    probe_report = control_dir / "probe-report.json"
    max_tasks = 2 if scenario == "capacity" else 32

    workers: list[ManagedWorker] = []
    try:
        rm_worker = start_worker(
            name="resource-manager",
            command=[
                sys.executable,
                str(P4_RUNTIME_WORKER),
                "--role",
                "resource_manager",
                "--endpoint",
                endpoint,
                "--control-dir",
                str(control_dir),
                "--report",
                str(rm_report),
                "--ready-file",
                str(rm_ready),
                "--site-id",
                "site-a",
                "--retention-s",
                "60",
            ],
            control_dir=control_dir,
        )
        workers.append(rm_worker)
        wait_for_file(rm_ready, worker=rm_worker)

        dm_worker = start_worker(
            name="device-manager",
            command=[
                sys.executable,
                str(DEVICE_WORKER),
                "--endpoint",
                endpoint,
                "--config",
                str(DEVICE_MANAGER_CONFIG),
                "--control-dir",
                str(control_dir),
                "--report",
                str(dm_report),
                "--ready-file",
                str(dm_ready),
            ],
            control_dir=control_dir,
        )
        workers.append(dm_worker)
        wait_for_file(dm_ready, worker=dm_worker)

        tc_worker = start_worker(
            name="task-control",
            command=[
                sys.executable,
                str(TASK_CONTROL_WORKER),
                "--endpoint",
                endpoint,
                "--control-dir",
                str(control_dir),
                "--report",
                str(tc_report),
                "--ready-file",
                str(tc_ready),
                "--max-tasks",
                str(max_tasks),
                "--result-timeout",
                "10",
            ],
            control_dir=control_dir,
        )
        workers.append(tc_worker)
        wait_for_file(tc_ready, worker=tc_worker)

        probe_worker = start_worker(
            name="probe",
            command=[
                sys.executable,
                str(PROBE_WORKER),
                "--endpoint",
                endpoint,
                "--scenario",
                scenario,
                "--control-dir",
                str(control_dir),
                "--report",
                str(probe_report),
            ],
            control_dir=control_dir,
        )
        workers.append(probe_worker)
        _wait_for_probe(
            probe_worker,
            scenario=scenario,
            task_control=tc_worker,
            control_dir=control_dir,
        )

        if scenario == "main":
            wait_for_exit(tc_worker, timeout_s=30.0)
        else:
            stop_worker(tc_worker)
        stop_worker(dm_worker)
        stop_worker(rm_worker)
    finally:
        for worker in reversed(workers):
            force_stop(worker)

    return (
        load_report(rm_report),
        load_report(dm_report),
        load_report(tc_report),
        load_report(probe_report),
    )


__all__ = ["Scenario", "run_four_processes"]
