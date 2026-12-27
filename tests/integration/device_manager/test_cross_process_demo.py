"""Cross-process D12 read-only Device Manager demonstration."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO, cast

import pytest

from tests.support.observability import assert_sanitized
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
WORKER = ROOT / "tests" / "support" / "phase2_demo_worker.py"
CONFIG = ROOT / "examples" / "phase2" / "device-manager.yaml"


def _read_log(path: Path) -> str:
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def _start_worker(
    *,
    role: str,
    endpoint: str,
    control_dir: Path,
) -> tuple[subprocess.Popen[bytes], BinaryIO, Path, Path]:
    log_path = control_dir / f"{role}.log"
    report_path = control_dir / f"{role}.json"
    log_handle = log_path.open("wb")
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    command = [
        sys.executable,
        str(WORKER),
        "--role",
        role,
        "--endpoint",
        endpoint,
        "--control-dir",
        str(control_dir),
        "--report",
        str(report_path),
    ]
    if role == "manager":
        command.extend(["--config", str(CONFIG)])
    try:
        process = subprocess.Popen(
            command,
            cwd=ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
    except BaseException:
        log_handle.close()
        raise
    return process, log_handle, log_path, report_path


def _wait_for_marker(
    path: Path,
    *,
    process: subprocess.Popen[bytes],
    log_path: Path,
    timeout_s: float = 20.0,
) -> None:
    deadline = time.monotonic() + timeout_s
    while not path.is_file():
        if process.poll() is not None:
            raise RuntimeError(
                f"worker exited early with status {process.returncode}:\n{_read_log(log_path)}"
            )
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"worker did not publish marker {path.name} within {timeout_s}s:\n"
                f"{_read_log(log_path)}"
            )
        time.sleep(0.02)


def _wait_for_process(
    name: str,
    process: subprocess.Popen[bytes],
    log_path: Path,
    *,
    timeout_s: float = 30.0,
) -> None:
    try:
        process.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5.0)
        raise RuntimeError(
            f"{name} worker did not exit within {timeout_s}s:\n{_read_log(log_path)}"
        ) from None
    if process.returncode != 0:
        raise RuntimeError(
            f"{name} worker exited with status {process.returncode}:\n{_read_log(log_path)}"
        )


def _stop_process(process: subprocess.Popen[bytes] | None) -> None:
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5.0)


def _load_report(path: Path) -> dict[str, object]:
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise AssertionError(f"worker report {path.name} is not a JSON object")
    return cast(dict[str, object], raw)


@pytest.mark.filterwarnings("ignore:record_property is incompatible with junit_family 'xunit2'")
def test_d12_cross_process_readonly_demo(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
    record_property: Callable[[str, object], None],
) -> None:
    """D12: separate manager and probe processes exercise the complete read-only chain."""
    control_dir = tmp_path / "control"
    control_dir.mkdir()
    manager_process: subprocess.Popen[bytes] | None = None
    probe_process: subprocess.Popen[bytes] | None = None
    manager_log: BinaryIO | None = None
    probe_log: BinaryIO | None = None
    try:
        manager_process, manager_log, manager_log_path, manager_report_path = _start_worker(
            role="manager",
            endpoint=isolated_router.endpoint,
            control_dir=control_dir,
        )
        _wait_for_marker(
            control_dir / "manager_ready",
            process=manager_process,
            log_path=manager_log_path,
        )
        probe_process, probe_log, probe_log_path, probe_report_path = _start_worker(
            role="probe",
            endpoint=isolated_router.endpoint,
            control_dir=control_dir,
        )
        _wait_for_process("manager", manager_process, manager_log_path)
        _wait_for_process("probe", probe_process, probe_log_path)

        manager = _load_report(manager_report_path)
        probe = _load_report(probe_report_path)
        assert manager_process.pid != probe_process.pid
        assert manager_process.returncode == 0
        assert probe_process.returncode == 0

        assert manager["role"] == "manager"
        assert manager["steps"] == [
            "runtime_started",
            "empty_verified",
            "initial_devices_published",
            "initial_state_live_observed",
            "diagnostics_published",
            "devices_verified",
            "offline_published",
            "last_live_subscription_closed",
            "snapshot_updated_without_live",
            "reconnect_published",
            "probe_done",
            "runtime_closed",
        ]
        assert manager["shared_initialization_counts"] == {
            "mock_transport": 1,
            "mock_discovery": 1,
        }
        assert manager["subscriptions_before_close"] == {
            "active_sessions": 2,
            "discovery_listeners": 2,
            "transport_discovery": 1,
        }
        assert manager["subscriptions_after_close"] == {
            "active_sessions": 0,
            "discovery_listeners": 0,
            "transport_discovery": 0,
        }
        assert manager["limits_calls"] == [
            ["UAV-001", "UAV-001"],
            ["UAV-002", "UAV-002"],
            ["UAV-002", "UAV-002"],
            ["UAV-001", "UAV-001"],
        ]
        assert manager["command_dispatch_count"] == 0
        assert cast(int, manager["diagnostics_publish_count"]) > 0
        assert manager["runtime_closed"] is True
        assert manager["node_closed"] is True
        assert manager["session_open_after_runtime_close"] is True
        assert manager["transport_closed"] is True
        assert manager["discovery_closed"] is True
        assert manager["snapshots"] == {
            "UAV-001": {
                "battery_percent": 90.0,
                "connected": True,
                "device_id": "UAV-001",
                "observed_at": 300.0,
                "pose": {
                    "frame_id": "map2",
                    "x": 20.0,
                    "y": 6.0,
                    "z": 0.0,
                },
            },
            "UAV-002": {
                "battery_percent": 77.0,
                "connected": True,
                "device_id": "UAV-002",
                "observed_at": 101.0,
                "pose": {
                    "frame_id": "map1",
                    "x": 10.0,
                    "y": 10.0,
                    "z": 0.0,
                },
            },
        }

        assert probe["role"] == "probe"
        assert probe["steps"] == [
            "subscribed",
            "empty_list_verified",
            "state_live_received",
            "same_client_switched_devices",
            "diagnostics_received",
            "devices_verified",
            "offline_snapshot_verified",
            "last_live_subscription_closed",
            "snapshot_after_lost_live_verified",
            "reconnect_verified",
            "action_endpoint_absent",
            "closed",
        ]
        assert probe["device_ids"] == ["UAV-001", "UAV-002"]
        assert probe["limits_max_speeds"] == [2.0, 3.0, 3.0, 2.0]
        assert "UAV-001" in cast(list[object], probe["state_live_device_ids"])
        assert probe["diagnostics_device_id"] == "UAV-001"
        assert probe["offline_reason"] == "DEVICE_OFFLINE"
        assert probe["offline_snapshot"] == {
            "battery_percent": 88.0,
            "connected": False,
            "device_id": "UAV-001",
            "observed_at": 100.0,
            "pose": {
                "frame_id": "map2",
                "x": 10.0,
                "y": 5.0,
                "z": 0.0,
            },
        }
        assert probe["snapshot_after_lost_live"] == {
            "battery_percent": 80.0,
            "connected": True,
            "device_id": "UAV-001",
            "observed_at": 150.0,
            "pose": {
                "frame_id": "map2",
                "x": 12.0,
                "y": 7.0,
                "z": 0.0,
            },
        }
        assert probe["reconnect_max_speed"] == 2.0
        assert probe["action_endpoint_matching"] is False
        assert probe["action_submission_reason"] == "NO_MATCHING_ACTION"
        assert probe["node_closed"] is True
        assert probe["session_closed"] is True

        rendered = json.dumps(
            {
                "distinct_processes": True,
                "manager": manager,
                "probe": probe,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        assert_sanitized(rendered)
        record_property("run_record_json", rendered)
    finally:
        _stop_process(probe_process)
        _stop_process(manager_process)
        if probe_log is not None:
            probe_log.close()
        if manager_log is not None:
            manager_log.close()
