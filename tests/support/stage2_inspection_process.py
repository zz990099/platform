"""Managed multi-process harness for the Stage 2 inspection example acceptance."""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

from tests.support.device_actions_process import (
    ManagedWorker,
    force_stop,
    load_report,
    start_worker,
    stop_worker,
    wait_for_exit,
    wait_for_file,
)

ROOT = Path(__file__).resolve().parents[2]
RUNTIME_WORKER = ROOT / "tests" / "support" / "device_actions_runtime_worker.py"
CLIENT_WORKER = Path(__file__).with_name("phase1_inspection_client_worker.py")
DEVICE_MANAGER_CONFIG = ROOT / "tests" / "fixtures" / "phase4" / "device-manager.yaml"


def run_inspection_process_acceptance(
    *,
    endpoint: str,
    tmp_path: Path,
    server_args: Sequence[str] = (),
    client_args: Sequence[str] = (),
) -> tuple[
    dict[str, object],
    dict[str, object],
    dict[str, object],
    dict[str, object],
]:
    """Run Router-backed RM, DM, inspection server, and client in distinct processes."""
    control_dir = tmp_path / "control"
    control_dir.mkdir()
    rm_ready = control_dir / "rm-ready.json"
    dm_ready = control_dir / "dm-ready.json"
    inspection_ready = control_dir / "inspection-ready.json"
    rm_report = control_dir / "rm-report.json"
    dm_report = control_dir / "dm-report.json"
    client_report = control_dir / "client-report.json"

    workers: list[ManagedWorker] = []
    try:
        rm_worker = start_worker(
            name="resource-manager",
            command=[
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
            ],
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

        inspection_worker = start_worker(
            name="inspection-server",
            command=[
                sys.executable,
                "-m",
                "inspection_server",
                "--endpoint",
                endpoint,
                "--ready-file",
                str(inspection_ready),
                *server_args,
            ],
            control_dir=control_dir,
            env_overrides={"ZENOH_CONFIG": ""},
        )
        workers.append(inspection_worker)
        wait_for_file(inspection_ready, worker=inspection_worker)
        inspection_start = load_report(inspection_ready)

        client_worker = start_worker(
            name="inspection-client",
            command=[
                sys.executable,
                str(CLIENT_WORKER),
                "--endpoint",
                endpoint,
                "--control-dir",
                str(control_dir),
                "--report",
                str(client_report),
                *client_args,
            ],
            control_dir=control_dir,
            env_overrides={"ZENOH_CONFIG": ""},
        )
        workers.append(client_worker)
        wait_for_exit(client_worker, timeout_s=45.0)

        stop_worker(inspection_worker)
        stop_worker(dm_worker)
        stop_worker(rm_worker)
    finally:
        for worker in reversed(workers):
            force_stop(worker)

    return (
        load_report(rm_report),
        load_report(dm_report),
        inspection_start,
        load_report(client_report),
    )
