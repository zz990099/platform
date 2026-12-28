"""Managed three-process harness for P4-04 real-arbitration acceptance."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal, cast

ROOT = Path(__file__).resolve().parents[2]
RUNTIME_WORKER = Path(__file__).with_name("device_actions_runtime_worker.py")
CLIENT_WORKER = Path(__file__).with_name("device_actions_client_worker.py")
DEVICE_MANAGER_CONFIG = ROOT / "tests" / "fixtures" / "phase4" / "device-manager.yaml"

type Scenario = Literal["a4_09_a4_10", "a4_03_fault", "a7_05_dual_claims"]


@dataclass(slots=True)
class ManagedWorker:
    """One isolated runtime or client process plus its captured output."""

    name: str
    process: subprocess.Popen[bytes]
    log_handle: BinaryIO
    log_path: Path


def _read_log(path: Path) -> str:
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def start_worker(
    *,
    name: str,
    command: Sequence[str],
    control_dir: Path,
    env_overrides: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> ManagedWorker:
    """Start one isolated worker with a dedicated log file."""
    log_path = control_dir / f"{name}.log"
    log_handle = log_path.open("wb")
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    if env_overrides is not None:
        env.update(env_overrides)
    try:
        process = subprocess.Popen(
            list(command),
            cwd=ROOT if cwd is None else cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
    except BaseException:
        log_handle.close()
        raise
    return ManagedWorker(
        name=name,
        process=process,
        log_handle=log_handle,
        log_path=log_path,
    )


def wait_for_file(
    path: Path,
    *,
    worker: ManagedWorker,
    timeout_s: float = 20.0,
) -> None:
    """Wait for one explicit worker readiness or barrier marker."""
    deadline = time.monotonic() + timeout_s
    while not path.is_file():
        if worker.process.poll() is not None:
            raise RuntimeError(
                f"{worker.name} exited early with status {worker.process.returncode}:\n"
                f"{_read_log(worker.log_path)}"
            )
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"{worker.name} did not publish {path.name} within {timeout_s}s:\n"
                f"{_read_log(worker.log_path)}"
            )
        time.sleep(0.02)


def wait_for_exit(
    worker: ManagedWorker,
    *,
    timeout_s: float = 30.0,
) -> None:
    """Wait for a short-lived worker and require a clean exit."""
    try:
        worker.process.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        worker.process.kill()
        worker.process.wait(timeout=5.0)
        raise RuntimeError(
            f"{worker.name} did not exit within {timeout_s}s:\n{_read_log(worker.log_path)}"
        ) from None
    if worker.process.returncode != 0:
        raise RuntimeError(
            f"{worker.name} exited with status {worker.process.returncode}:\n"
            f"{_read_log(worker.log_path)}"
        )


def stop_worker(
    worker: ManagedWorker,
    *,
    timeout_s: float = 20.0,
) -> None:
    """Request graceful shutdown and require a zero exit status."""
    if worker.process.poll() is None:
        worker.process.terminate()
        try:
            worker.process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            worker.process.kill()
            worker.process.wait(timeout=5.0)
            raise RuntimeError(
                f"{worker.name} did not stop gracefully:\n{_read_log(worker.log_path)}"
            ) from None
    if worker.process.returncode != 0:
        raise RuntimeError(
            f"{worker.name} exited with status {worker.process.returncode}:\n"
            f"{_read_log(worker.log_path)}"
        )


def force_stop(worker: ManagedWorker) -> None:
    """Best-effort cleanup for a worker during fixture teardown."""
    if worker.process.poll() is None:
        worker.process.terminate()
        try:
            worker.process.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            worker.process.kill()
            worker.process.wait(timeout=5.0)
    worker.log_handle.close()


def load_report(path: Path) -> dict[str, object]:
    """Load one worker JSON report."""
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise AssertionError(f"worker report {path.name} is not a JSON object")
    return cast(dict[str, object], raw)


def run_three_processes(
    *,
    endpoint: str,
    tmp_path: Path,
    scenario: Scenario,
    drop_acquire_task: str | None = None,
) -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
    """Run Resource Manager, Device Manager, and client as three independent processes."""
    control_dir = tmp_path / "control"
    control_dir.mkdir()
    rm_ready = control_dir / "rm-ready.json"
    dm_ready = control_dir / "dm-ready.json"
    rm_report = control_dir / "rm-report.json"
    dm_report = control_dir / "dm-report.json"
    client_report = control_dir / "client-report.json"

    workers: list[ManagedWorker] = []
    try:
        rm_command = [
            sys.executable,
            str(RUNTIME_WORKER),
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
        ]
        if drop_acquire_task is not None:
            rm_command.extend(["--drop-acquire-task", drop_acquire_task])
        rm_worker = start_worker(
            name="resource-manager",
            command=rm_command,
            control_dir=control_dir,
        )
        workers.append(rm_worker)
        wait_for_file(rm_ready, worker=rm_worker)

        dm_worker = start_worker(
            name="device-manager",
            command=[
                sys.executable,
                str(RUNTIME_WORKER),
                "--role",
                "device_manager",
                "--endpoint",
                endpoint,
                "--control-dir",
                str(control_dir),
                "--report",
                str(dm_report),
                "--ready-file",
                str(dm_ready),
                "--config",
                str(DEVICE_MANAGER_CONFIG),
            ],
            control_dir=control_dir,
        )
        workers.append(dm_worker)
        wait_for_file(dm_ready, worker=dm_worker)

        client_worker = start_worker(
            name="client",
            command=[
                sys.executable,
                str(CLIENT_WORKER),
                "--endpoint",
                endpoint,
                "--scenario",
                scenario,
                "--control-dir",
                str(control_dir),
                "--report",
                str(client_report),
            ],
            control_dir=control_dir,
        )
        workers.append(client_worker)
        wait_for_exit(client_worker)

        stop_worker(dm_worker)
        stop_worker(rm_worker)
    finally:
        for worker in reversed(workers):
            force_stop(worker)

    return (
        load_report(rm_report),
        load_report(dm_report),
        load_report(client_report),
    )
