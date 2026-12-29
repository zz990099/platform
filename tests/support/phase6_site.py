"""Managed real-process site harness for P6-08 three-device browser tests."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import httpx
import yaml

from tests.support.device_actions_process import (
    ManagedWorker,
    force_stop,
    load_report,
    start_worker,
    stop_worker,
    wait_for_file,
)
from tests.support.router import reserve_loopback_port

ROOT = Path(__file__).resolve().parents[2]
SITE_FIXTURES = ROOT / "tests" / "fixtures" / "web" / "site"
DEVICE_MANAGER_CONFIG = SITE_FIXTURES / "device-manager.yaml"
DEVICES_FIXTURE = SITE_FIXTURES / "devices.json"
FRAMES_FIXTURE = SITE_FIXTURES / "frames.yaml"
PHASE6_WORKER = Path(__file__).with_name("phase6_site_worker.py")
PHASE6_TC_WORKER = ROOT / "tests" / "support" / "task_control_worker.py"
PHASE6_GATEWAY_WORKER = Path(__file__).with_name("phase6_gateway_worker.py")

SITE_ID = "phase6-site"
EXPECTED_DEVICE_IDS = ("ROBOT-001", "UAV-001", "DOG-001")


def _write_yaml(path: Path, payload: Mapping[str, object]) -> None:
    path.write_text(
        yaml.safe_dump(dict(payload), sort_keys=False),
        encoding="utf-8",
    )


def _log_tail(worker: ManagedWorker, *, lines: int = 80) -> str:
    path = worker.log_path
    if not path.is_file():
        return ""
    content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(content[-lines:])


def _wait_http(
    client: httpx.Client,
    url: str,
    *,
    worker: ManagedWorker,
    timeout_s: float = 30.0,
    predicate: Callable[[httpx.Response], bool] | None = None,
) -> httpx.Response:
    deadline = time.monotonic() + timeout_s
    last_error = "no response"
    while True:
        if worker.process.poll() is not None:
            raise RuntimeError(
                f"{worker.name} exited with status {worker.process.returncode}:\n"
                f"{_log_tail(worker)}"
            )
        try:
            response = client.get(url, timeout=2.0)
            if response.status_code == 200:
                if predicate is None or predicate(response):
                    return response
                last_error = f"unexpected response content: {response.text[:400]}"
            else:
                last_error = f"HTTP {response.status_code}: {response.text[:400]}"
        except httpx.HTTPError as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"{url} was not ready within {timeout_s}s ({last_error}):\n{_log_tail(worker)}"
            )
        time.sleep(0.05)


def _has_expected_devices(response: httpx.Response) -> bool:
    raw: object = response.json()
    if not isinstance(raw, dict):
        return False
    devices_raw = cast(dict[str, object], raw).get("devices")
    return isinstance(devices_raw, list) and len(cast(list[object], devices_raw)) == len(
        EXPECTED_DEVICE_IDS
    )


def _stop_worker(worker: ManagedWorker) -> None:
    try:
        stop_worker(worker)
    finally:
        worker.log_handle.close()


def _stop_signal_process(worker: ManagedWorker) -> None:
    """Stop an HTTP server that reports SIGTERM as its process status."""
    if worker.process.poll() is None:
        worker.process.terminate()
        try:
            worker.process.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            worker.process.kill()
            worker.process.wait(timeout=5.0)
            raise RuntimeError(f"{worker.name} ignored SIGTERM:\n{_log_tail(worker)}") from None
    returncode = worker.process.returncode
    worker.log_handle.close()
    if returncode not in (0, -signal.SIGTERM, 128 + signal.SIGTERM):
        raise RuntimeError(f"{worker.name} exited with status {returncode}:\n{_log_tail(worker)}")


def _start_vite_preview(
    *,
    node_binary: str,
    vite_cli: Path,
    control_dir: Path,
    gateway_url: str,
    max_attempts: int = 5,
) -> tuple[ManagedWorker, str]:
    """Start the isolated preview server, retrying a lost ephemeral port race."""
    last_error = "no start attempt"
    for _attempt in range(max_attempts):
        preview_port = reserve_loopback_port()
        web_url = f"http://127.0.0.1:{preview_port}"
        preview = start_worker(
            name="web-preview",
            command=[
                node_binary,
                str(vite_cli),
                "preview",
                "--host",
                "127.0.0.1",
                "--port",
                str(preview_port),
                "--strictPort",
            ],
            control_dir=control_dir,
            env_overrides={"GATEWAY_ORIGIN": gateway_url},
            cwd=ROOT / "web",
        )
        try:
            with httpx.Client(base_url=web_url) as preview_client:
                _wait_http(preview_client, "/", worker=preview)
                _wait_http(preview_client, "/api/v1/frames", worker=preview)
        except RuntimeError as exc:
            log_text = _log_tail(preview).lower()
            exited = preview.process.poll() is not None
            force_stop(preview)
            if exited and ("already in use" in log_text or "eaddrinuse" in log_text):
                last_error = str(exc)
                continue
            raise
        return preview, web_url
    raise RuntimeError(f"web-preview could not bind after {max_attempts} fresh ports: {last_error}")


@dataclass(slots=True)
class Phase6Site:
    """Connection details and final reports for one isolated three-device site."""

    endpoint: str
    gateway_url: str
    web_url: str
    control_dir: Path
    runtime_dir: Path
    _workers: list[ManagedWorker] = field(repr=False)
    _preview: ManagedWorker = field(repr=False)
    _resource_report_path: Path = field(repr=False)
    _device_report_path: Path = field(repr=False)
    _task_control_report_path: Path | None = field(default=None, repr=False)
    _gateway_metrics_path: Path | None = field(default=None, repr=False)
    resource_report: dict[str, object] | None = None
    device_report: dict[str, object] | None = None
    task_control_report: dict[str, object] | None = None
    gateway_metrics: dict[str, object] | None = None

    def get_json(
        self,
        path: str,
        *,
        via_web: bool = False,
        timeout: float = 5.0,
    ) -> dict[str, object]:
        """Read one JSON object through the real Gateway or same-origin web proxy."""
        base_url = self.web_url if via_web else self.gateway_url
        response = httpx.get(f"{base_url}{path}", timeout=timeout)
        response.raise_for_status()
        raw: object = response.json()
        if not isinstance(raw, dict):
            raise AssertionError(f"{path} did not return a JSON object")
        return cast(dict[str, object], raw)

    def run_browser_spec(
        self,
        spec: str,
        report_path: Path,
        *,
        grep: str | None = None,
        timeout_s: float = 120.0,
    ) -> str:
        """Run one Playwright real-site spec against the same-origin built UI."""
        env = os.environ.copy()
        env.update(
            {
                "GATEWAY_URL": self.web_url,
                "PHASE6_CONTROL_DIR": str(self.control_dir),
                "PHASE6_E2E_REPORT": str(report_path),
                "PLAYWRIGHT_JUNIT_OUTPUT": str(report_path.with_suffix(".junit.xml")),
            }
        )
        if self._gateway_metrics_path is not None:
            env["PHASE6_GATEWAY_METRICS"] = str(self._gateway_metrics_path)
        command = [
            "pnpm",
            "exec",
            "playwright",
            "test",
            "--config",
            "playwright.real.config.ts",
            spec,
        ]
        if grep is not None:
            command.extend(["-g", grep])
        try:
            result = subprocess.run(
                command,
                cwd=ROOT / "web",
                env=env,
                check=False,
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"Playwright real-site spec {spec} exceeded {timeout_s}s:\n{self.log_tails()}"
            ) from exc
        if result.returncode != 0:
            raise RuntimeError(
                f"Playwright real-site spec {spec} failed with status "
                f"{result.returncode}:\n{result.stdout}\n{result.stderr}\n{self.log_tails()}"
            )
        return result.stdout

    def log_tails(self, *, lines: int = 60) -> str:
        """Return bounded process-log tails for failure diagnostics."""
        sections: list[str] = []
        for worker in (*self._workers, self._preview):
            tail = _log_tail(worker, lines=lines)
            if tail:
                sections.append(f"--- {worker.name} ---\n{tail}")
        return "\n".join(sections)

    def _worker(self, worker_name: str) -> ManagedWorker:
        for worker in (*self._workers, self._preview):
            if worker.name == worker_name:
                return worker
        raise KeyError(f"unknown site worker {worker_name!r}")

    def worker_names(self) -> tuple[str, ...]:
        """Return the names of every process owned by this isolated site."""
        return tuple(worker.name for worker in (*self._workers, self._preview))

    def worker_pids(self) -> dict[str, int]:
        """Return a stable name-to-PID view for resource sampling."""
        result: dict[str, int] = {}
        for worker in (*self._workers, self._preview):
            result[worker.name] = worker.process.pid
        return result

    def service_log_paths(self) -> dict[str, Path]:
        """Return captured log paths for copying sanitized failure evidence."""
        return {worker.name: worker.log_path for worker in (*self._workers, self._preview)}

    def read_gateway_metrics(self) -> dict[str, object] | None:
        """Read the latest test-only Gateway metrics snapshot while running."""
        if self._gateway_metrics_path is None or not self._gateway_metrics_path.is_file():
            return None
        return load_report(self._gateway_metrics_path)

    def worker_running(self, worker_name: str) -> bool:
        """Return whether one managed site worker process is still running."""
        return self._worker(worker_name).process.poll() is None

    def request_worker_shutdown(self, worker_name: str) -> None:
        """Send SIGTERM to one managed site worker without waiting for exit."""
        worker = self._worker(worker_name)
        if worker.process.poll() is not None:
            raise RuntimeError(
                f"{worker.name} already exited with status {worker.process.returncode}:\n"
                f"{_log_tail(worker)}"
            )
        worker.process.terminate()

    def wait_worker_exit(self, worker_name: str, *, timeout_s: float = 30.0) -> None:
        """Wait for one managed site worker and require a zero exit status."""
        worker = self._worker(worker_name)
        try:
            worker.process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            worker.process.kill()
            worker.process.wait(timeout=5.0)
            raise RuntimeError(
                f"{worker.name} did not exit within {timeout_s}s:\n{_log_tail(worker)}"
            ) from None
        if worker.process.returncode != 0:
            raise RuntimeError(
                f"{worker.name} exited with status {worker.process.returncode}:\n"
                f"{_log_tail(worker)}"
            )

    def load_reports(self) -> None:
        """Load the final sanitized worker reports after graceful exit."""
        self.resource_report = load_report(self._resource_report_path)
        self.device_report = load_report(self._device_report_path)
        if self._task_control_report_path is not None:
            self.task_control_report = load_report(self._task_control_report_path)
        if self._gateway_metrics_path is not None:
            self.gateway_metrics = load_report(self._gateway_metrics_path)


@contextmanager
def start_phase6_site(
    *,
    endpoint: str,
    tmp_path: Path,
    task_control_worker: bool = False,
    task_control_max_tasks: int = 64,
    task_control_result_timeout_s: float = 60.0,
    device_faults: bool = False,
    action_clock: bool = False,
    action_result_timeout_s: float = 60.0,
    action_max_goals: int | None = None,
    gateway_metrics: bool = False,
    gateway_faults: bool = False,
    queue_capacity: int = 128,
    real_time: bool = False,
) -> Generator[Phase6Site, None, None]:
    """Start Router clients, three services, real Gateway, and built Web preview."""
    if real_time and (device_faults or action_clock or gateway_faults):
        raise ValueError("real_time cannot be combined with virtual clocks or fault injection")
    runtime_dir = tmp_path / "runtime"
    control_dir = tmp_path / "control"
    runtime_dir.mkdir(parents=True)
    control_dir.mkdir(parents=True)

    rm_config = runtime_dir / "resource-manager.yaml"
    _write_yaml(
        rm_config,
        {
            "site_id": SITE_ID,
            "retention_s": 60,
            "router": {"endpoint": endpoint},
        },
    )
    tc_config = runtime_dir / "task-control.yaml"
    _write_yaml(
        tc_config,
        {
            "router": {"endpoint": endpoint},
            "task_control": {
                "max_tasks": task_control_max_tasks,
                "result_timeout": task_control_result_timeout_s,
            },
        },
    )
    gateway_config = runtime_dir / "gateway.yaml"
    _write_yaml(
        gateway_config,
        {
            "site_id": SITE_ID,
            "router": {"endpoint": endpoint},
            "frames_file": str(FRAMES_FIXTURE),
            "device_queries": {
                "max_concurrency": 8,
                "single_timeout_ms": 1000,
                "total_timeout_ms": 4000,
            },
            "websocket": {"queue_capacity": queue_capacity},
        },
    )

    rm_ready = control_dir / "rm-ready.json"
    dm_ready = control_dir / "dm-ready.json"
    tc_ready = control_dir / "tc-ready.json"
    rm_report = control_dir / "rm-report.json"
    dm_report = control_dir / "dm-report.json"
    tc_report = control_dir / "tc-report.json" if task_control_worker else None
    gateway_metrics_path = (
        control_dir / "gateway-metrics.json" if gateway_metrics or gateway_faults else None
    )

    workers: list[ManagedWorker] = []
    preview: ManagedWorker | None = None
    try:
        rm_worker = start_worker(
            name="resource-manager",
            command=[
                sys.executable,
                str(PHASE6_WORKER),
                "--role",
                "resource_manager",
                "--endpoint",
                endpoint,
                "--config",
                str(rm_config),
                "--control-dir",
                str(control_dir),
                "--ready-file",
                str(rm_ready),
                "--report",
                str(rm_report),
            ],
            control_dir=control_dir,
        )
        workers.append(rm_worker)
        wait_for_file(rm_ready, worker=rm_worker)

        dm_worker = start_worker(
            name="device-manager",
            command=[
                sys.executable,
                str(PHASE6_WORKER),
                "--role",
                "device_manager",
                "--endpoint",
                endpoint,
                "--config",
                str(DEVICE_MANAGER_CONFIG),
                "--devices",
                str(DEVICES_FIXTURE),
                "--site-id",
                SITE_ID,
                "--control-dir",
                str(control_dir),
                "--ready-file",
                str(dm_ready),
                "--report",
                str(dm_report),
                *(["--faults"] if device_faults else []),
                *(["--action-clock"] if action_clock else []),
                *(
                    ["--action-result-timeout", str(action_result_timeout_s)]
                    if action_clock
                    else []
                ),
                *(
                    ["--action-max-goals", str(action_max_goals)]
                    if action_max_goals is not None
                    else []
                ),
                *(["--real-clock"] if real_time else []),
            ],
            control_dir=control_dir,
        )
        workers.append(dm_worker)
        wait_for_file(dm_ready, worker=dm_worker)

        tc_command = (
            [
                sys.executable,
                str(PHASE6_TC_WORKER),
                "--endpoint",
                endpoint,
                "--control-dir",
                str(control_dir),
                "--report",
                str(tc_report),
                "--ready-file",
                str(tc_ready),
                "--max-tasks",
                str(task_control_max_tasks),
                "--result-timeout",
                str(task_control_result_timeout_s),
                *(["--real-clock"] if real_time else []),
            ]
            if task_control_worker and tc_report is not None
            else [
                sys.executable,
                "-m",
                "task_control",
                "--config",
                str(tc_config),
                "--ready-file",
                str(tc_ready),
            ]
        )
        tc_worker = start_worker(
            name="task-control",
            command=tc_command,
            control_dir=control_dir,
        )
        workers.append(tc_worker)
        wait_for_file(tc_ready, worker=tc_worker)

        gateway_port = reserve_loopback_port()
        gateway_url = f"http://127.0.0.1:{gateway_port}"
        gateway_command = (
            [
                sys.executable,
                str(PHASE6_GATEWAY_WORKER),
                "--config",
                str(gateway_config),
                "--host",
                "127.0.0.1",
                "--port",
                str(gateway_port),
                "--metrics",
                str(gateway_metrics_path),
                *(["--faults"] if gateway_faults else []),
            ]
            if (gateway_metrics or gateway_faults) and gateway_metrics_path is not None
            else [
                sys.executable,
                "-m",
                "web_gateway",
                "--config",
                str(gateway_config),
                "--host",
                "127.0.0.1",
                "--port",
                str(gateway_port),
            ]
        )
        gateway_worker = start_worker(
            name="web-gateway",
            command=gateway_command,
            control_dir=control_dir,
        )
        workers.append(gateway_worker)
        with httpx.Client(base_url=gateway_url) as gateway_client:
            _wait_http(
                gateway_client,
                "/api/v1/frames",
                worker=gateway_worker,
            )
            _wait_http(
                gateway_client,
                "/api/v1/devices",
                worker=gateway_worker,
                predicate=_has_expected_devices,
            )

        node_binary = shutil.which("node")
        if node_binary is None:
            raise RuntimeError("node executable is required for the real-site browser suite")
        vite_cli = ROOT / "web" / "node_modules" / "vite" / "bin" / "vite.js"
        if not vite_cli.is_file():
            raise RuntimeError(f"Vite CLI is missing: {vite_cli}; run pnpm install first")
        preview, web_url = _start_vite_preview(
            node_binary=node_binary,
            vite_cli=vite_cli,
            control_dir=control_dir,
            gateway_url=gateway_url,
        )

        site = Phase6Site(
            endpoint=endpoint,
            gateway_url=gateway_url,
            web_url=web_url,
            control_dir=control_dir,
            runtime_dir=runtime_dir,
            _workers=workers,
            _preview=preview,
            _resource_report_path=rm_report,
            _device_report_path=dm_report,
            _task_control_report_path=tc_report,
            _gateway_metrics_path=gateway_metrics_path,
        )
    except BaseException:
        if preview is not None:
            force_stop(preview)
        for worker in reversed(workers):
            force_stop(worker)
        raise

    try:
        yield site
    except BaseException:
        for worker in (preview, *reversed(workers)):
            force_stop(worker)
        raise
    else:
        stop_errors: list[Exception] = []
        try:
            _stop_signal_process(preview)
        except Exception as exc:
            stop_errors.append(exc)
        for worker in reversed(workers):
            try:
                if worker.name == "web-gateway":
                    _stop_signal_process(worker)
                else:
                    _stop_worker(worker)
            except Exception as exc:
                stop_errors.append(exc)
        if stop_errors:
            raise RuntimeError(
                "phase6 site teardown failed: " + "; ".join(str(error) for error in stop_errors)
            ) from stop_errors[0]
        site.load_reports()


__all__ = [
    "DEVICES_FIXTURE",
    "DEVICE_MANAGER_CONFIG",
    "EXPECTED_DEVICE_IDS",
    "FRAMES_FIXTURE",
    "SITE_ID",
    "Phase6Site",
    "start_phase6_site",
]
