"""Managed real-process site harness for P8-03 admission and orderly-stop tests."""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any, BinaryIO, cast
from uuid import uuid4

import httpx
import yaml

from command_platform_runtime.site_control import (
    SiteControlStore,
    SiteState,
)
from tests.support.device_actions_process import (
    ManagedWorker,
    force_stop,
    wait_for_file,
)
from tests.support.router import (
    RouterEndpoint,
    reserve_loopback_port,
    start_isolated_router,
)

ROOT = Path(__file__).resolve().parents[2]
DEPLOY_BIN = ROOT / "deploy" / "mock" / "bin"
DEPLOY_CONFIG = ROOT / "deploy" / "mock" / "config"
FRAMES_FILE = ROOT / "configs" / "frames.yaml"
TASK_CONTROL_WORKER = Path(__file__).with_name("task_control_worker.py")
SITE_ID = "phase8-site"
EXPECTED_PROGRAMS = (
    "zenoh-router",
    "resource-manager",
    "device-manager",
    "task-control",
    "web-gateway",
)
APP_PROGRAMS = EXPECTED_PROGRAMS[1:]

_check_site_module: ModuleType | None = None


def _load_check_site_module() -> Any:
    global _check_site_module
    if _check_site_module is None:
        name = "phase8_deploy_check_site"
        spec = importlib.util.spec_from_file_location(name, DEPLOY_BIN / "check_site.py")
        if spec is None or spec.loader is None:
            raise RuntimeError("cannot load deploy check-site module")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        _check_site_module = module
    return cast(Any, _check_site_module)


def _atomic_write_json(path: Path, payload: Mapping[str, object]) -> None:
    rendered = json.dumps(dict(payload), sort_keys=True, separators=(",", ":")) + "\n"
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid4().hex}.tmp")
    temporary.write_text(rendered, encoding="utf-8")
    temporary.replace(path)


@contextmanager
def _file_lock(path: Path) -> Generator[None, None, None]:
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _start_worker(
    *,
    name: str,
    command: list[str],
    log_dir: Path,
) -> ManagedWorker:
    log_path = log_dir / f"{name}.log"
    log_handle: BinaryIO = log_path.open("wb")
    env = os.environ.copy()
    env.pop("ZENOH_CONFIG", None)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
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
    return ManagedWorker(
        name=name,
        process=process,
        log_handle=log_handle,
        log_path=log_path,
    )


def _supervisor_script(
    *,
    state_file: Path,
    lock_file: Path,
    router_stop: list[str],
) -> str:
    return f"""#!/usr/bin/env python3
import fcntl
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

STATE = Path({str(state_file)!r})
LOCK = Path({str(lock_file)!r})
ROUTER_STOP = {router_stop!r}


def load_state():
    descriptor = os.open(LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        return json.loads(STATE.read_text(encoding="utf-8"))
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def update_router():
    descriptor = os.open(LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        data = json.loads(STATE.read_text(encoding="utf-8"))
        data["programs"]["zenoh-router"] = "EXITED"
        temporary = STATE.with_name(f".{{STATE.name}}.{{os.getpid()}}.tmp")
        temporary.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
        temporary.replace(STATE)
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


args = sys.argv[1:]
if len(args) >= 2 and args[0] == "-c":
    args = args[2:]
if args == ["status"]:
    data = load_state()
    programs = data["programs"]
    pids = data.get("pids", {{}})
    for name in {list(EXPECTED_PROGRAMS)!r}:
        state = programs.get(name, "MISSING")
        print(f"{{name:<20}} {{state:<10}} pid {{pids.get(name, 'missing')}}")
    all_running = all(
        programs.get(name) == "RUNNING" for name in {list(EXPECTED_PROGRAMS)!r}
    )
    raise SystemExit(0 if all_running else 3)
if args == ["stop", "zenoh-router"]:
    try:
        if ROUTER_STOP and ROUTER_STOP[0] == "__kill__":
            os.kill(int(ROUTER_STOP[1]), signal.SIGTERM)
        elif ROUTER_STOP:
            subprocess.run(ROUTER_STOP, check=False, capture_output=True, text=True)
    finally:
        update_router()
    print("zenoh-router: stopped")
    raise SystemExit(0)
print("unsupported supervisorctl command", file=sys.stderr)
raise SystemExit(2)
"""


@dataclass(slots=True)
class Phase8Site:
    """Real processes, files, ports, and reports for one isolated P8 site."""

    endpoint: str
    gateway_url: str
    control_root: Path
    config_dir: Path
    supervisorctl: Path
    supervisor_config: Path
    metrics_ports: dict[str, int]
    _workers: dict[str, ManagedWorker] = field(repr=False)
    _state_file: Path = field(repr=False)
    _state_lock: Path = field(repr=False)
    _monitor_stop: threading.Event = field(repr=False)
    _monitor_thread: threading.Thread = field(repr=False)
    _router_stop: list[str] = field(repr=False)
    _closed: bool = False
    last_health_error: str | None = None

    @property
    def store(self) -> SiteControlStore:
        """Return the shared local site-control file store."""
        return SiteControlStore(self.control_root)

    def worker_log(self, role: str) -> str:
        """Return the captured output for one role or the Router."""
        worker = self._workers.get(role)
        if worker is None or not worker.log_path.is_file():
            return ""
        return worker.log_path.read_text(encoding="utf-8", errors="replace")

    def _read_state(self) -> dict[str, object]:
        with _file_lock(self._state_lock):
            raw: object = json.loads(self._state_file.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise AssertionError("supervisor harness state is not a JSON object")
        return cast(dict[str, object], raw)

    def _write_state(self, payload: Mapping[str, object]) -> None:
        with _file_lock(self._state_lock):
            _atomic_write_json(self._state_file, payload)

    def refresh_process_states(self) -> None:
        """Poll managed application processes and publish Supervisor-compatible status."""
        with _file_lock(self._state_lock):
            raw: object = json.loads(self._state_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise AssertionError("supervisor harness state is not a JSON object")
            state = cast(dict[str, object], raw)
            programs = cast(dict[str, str], state["programs"])
            pids = cast(dict[str, int | None], state["pids"])
            for name, worker in self._workers.items():
                programs[name] = "RUNNING" if worker.process.poll() is None else "EXITED"
                pids[name] = worker.process.pid
            _atomic_write_json(self._state_file, state)

    def _monitor_processes(self) -> None:
        while not self._monitor_stop.wait(0.02):
            with suppress(Exception):
                self.refresh_process_states()

    def program_statuses(self) -> dict[str, str]:
        """Return the current harness view of all five managed programs."""
        state = self._read_state()
        programs = cast(dict[str, object], state["programs"])
        return {program: str(programs.get(program, "MISSING")) for program in EXPECTED_PROGRAMS}

    def program_pids(self) -> dict[str, int | None]:
        """Return the recorded PID for each managed program when available."""
        state = self._read_state()
        pids = cast(dict[str, object], state["pids"])
        return {
            program: cast(int, pids[program]) if isinstance(pids.get(program), int) else None
            for program in EXPECTED_PROGRAMS
        }

    def wait_for_programs(
        self,
        expected: Mapping[str, set[str] | frozenset[str] | str],
        *,
        timeout_s: float = 10.0,
    ) -> dict[str, str]:
        """Wait until each selected program reaches one of the allowed states."""

        def matches() -> dict[str, str] | None:
            statuses = self.program_statuses()
            for program, states in expected.items():
                allowed = {states} if isinstance(states, str) else set(states)
                if statuses.get(program) not in allowed:
                    return None
            return statuses

        return self._wait_until(matches, timeout_s=timeout_s, label="program states")

    def _wait_until[ResultT](
        self,
        predicate: Callable[[], ResultT | None],
        *,
        timeout_s: float,
        label: str,
    ) -> ResultT:
        deadline = time.monotonic() + timeout_s
        while True:
            result = predicate()
            if result is not None:
                return result
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"{label} was not reached within {timeout_s:g}s; "
                    f"programs={self.program_statuses()!r}"
                )
            time.sleep(0.02)

    def poll_health_once(self) -> bool:
        """Run one deployment readiness check through production check-site logic."""
        self.refresh_process_states()
        snapshot = self.store.snapshot()
        if snapshot.state in {SiteState.DRAINING, SiteState.FAULT}:
            self.last_health_error = f"site {snapshot.state.value}: {snapshot.reason}"
            return False
        statuses = self.program_statuses()
        exit_code = 0 if all(status == "RUNNING" for status in statuses.values()) else 3
        check_site = _load_check_site_module()
        try:
            check_site.inspect_supervisor_readiness(
                self.store,
                statuses=statuses,
                exit_code=exit_code,
            )
        except Exception as exc:
            self.last_health_error = str(exc)
            return False
        written = self.store.write_ready(
            site_id=SITE_ID,
            router_endpoint=self.endpoint,
            ttl_s=20.0,
            programs=EXPECTED_PROGRAMS,
        )
        if written is None:
            self.last_health_error = "site admission closed during readiness refresh"
            return False
        self.last_health_error = None
        return True

    def wait_until_admitted(self, *, timeout_s: float = 10.0) -> None:
        """Refresh readiness and wait for Task Control and Gateway to observe it."""

        def admitted() -> dict[str, object] | None:
            if self.store.snapshot().state is SiteState.NOT_READY:
                self.poll_health_once()
            admission = self.store.read_admission_confirmation("task-control")
            gateway = self.store.read_status("web-gateway", max_age_s=5.0)
            if admission is None or gateway is None:
                return None
            if admission.get("accepting") is not True:
                return None
            if gateway.get("site_state") != "READY":
                return None
            return {"admission": admission, "gateway": gateway}

        self._wait_until(admitted, timeout_s=timeout_s, label="site admission ready")

    def request(
        self,
        method: str,
        path: str,
        *,
        payload: Mapping[str, object] | None = None,
        timeout: float = 5.0,
    ) -> httpx.Response:
        """Call the real Gateway for one P8 test operation."""
        return httpx.request(
            method,
            f"{self.gateway_url}{path}",
            json=dict(payload) if payload is not None else None,
            timeout=timeout,
        )

    def get_json(self, path: str, *, timeout: float = 5.0) -> dict[str, object]:
        """Read one successful JSON object from the Gateway."""
        response = self.request("GET", path, timeout=timeout)
        response.raise_for_status()
        raw: object = response.json()
        if not isinstance(raw, dict):
            raise AssertionError(f"GET {path} did not return a JSON object")
        return cast(dict[str, object], raw)

    def submit_move(
        self,
        *,
        device_id: str = "UAV-001",
        frame_id: str = "map2",
        x: float = 20.0,
        y: float = 5.0,
        speed_mps: float = 1.0,
        request_id: str | None = None,
    ) -> tuple[str, dict[str, object]]:
        """Submit one valid move intent and return request_id plus parsed response."""
        resolved_request_id = request_id or str(uuid4())
        response = self.request(
            "POST",
            "/api/v1/tasks",
            payload={
                "request_id": resolved_request_id,
                "task_type": "move_to",
                "params": {
                    "device_id": device_id,
                    "target": {
                        "local": {
                            "frame_id": frame_id,
                            "x": x,
                            "y": y,
                            "z": 0.0,
                        }
                    },
                    "speed_mps": speed_mps,
                },
            },
        )
        response.raise_for_status()
        raw: object = response.json()
        if not isinstance(raw, dict):
            raise AssertionError("task submission did not return a JSON object")
        return resolved_request_id, cast(dict[str, object], raw)

    def task(self, task_id: str) -> dict[str, object]:
        """Read one task snapshot."""
        return self.get_json(f"/api/v1/tasks/{task_id}")

    def wait_for_task(
        self,
        task_id: str,
        statuses: set[str] | frozenset[str] | str,
        *,
        timeout_s: float = 10.0,
    ) -> dict[str, object]:
        """Wait until a task reaches one of the requested status names."""
        allowed = {statuses} if isinstance(statuses, str) else set(statuses)

        def reached() -> dict[str, object] | None:
            payload = self.task(task_id)
            summary = cast(Mapping[str, object], payload["summary"])
            return payload if summary.get("status") in allowed else None

        return self._wait_until(reached, timeout_s=timeout_s, label=f"task {task_id}")

    def wait_for_resource(
        self,
        device_id: str,
        *,
        status: str,
        timeout_s: float = 10.0,
    ) -> dict[str, object]:
        """Wait until one device's authoritative resource summary reaches status."""

        def reached() -> dict[str, object] | None:
            payload = self.get_json(f"/api/v1/devices/{device_id}")
            resource = payload.get("resource")
            if (
                isinstance(resource, Mapping)
                and cast(Mapping[str, object], resource).get("status") == status
            ):
                return payload
            return None

        return self._wait_until(
            reached,
            timeout_s=timeout_s,
            label=f"{device_id} resource {status}",
        )

    def metrics(self, role: str) -> str:
        """Read the internal Prometheus endpoint of one managed service."""
        port = self.metrics_ports[role]
        response = httpx.get(f"http://127.0.0.1:{port}/metrics", timeout=2.0)
        response.raise_for_status()
        return response.text

    def run_stop_site(self, *, timeout_s: float = 10.0) -> subprocess.CompletedProcess[str]:
        """Invoke the packaged stop-site script against this isolated site."""
        self.refresh_process_states()
        return subprocess.run(
            [
                sys.executable,
                str(DEPLOY_BIN / "stop_site.py"),
                "--control-root",
                str(self.control_root),
                "--supervisor-config",
                str(self.supervisor_config),
                "--supervisorctl",
                str(self.supervisorctl),
                "--gateway-url",
                self.gateway_url,
                "--timeout-s",
                str(timeout_s),
            ],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_s + 10.0,
        )

    def _kill_router(self, *, sig: signal.Signals) -> None:
        if self._router_stop[0] == "__kill__":
            os.kill(int(self._router_stop[1]), sig)
        elif self._router_stop:
            signal_name = "KILL" if sig == signal.SIGKILL else "TERM"
            subprocess.run(
                [
                    self._router_stop[0],
                    self._router_stop[1],
                    f"--signal={signal_name}",
                    self._router_stop[-1],
                ],
                check=False,
                capture_output=True,
                text=True,
            )
        state = self._read_state()
        programs = cast(dict[str, str], state["programs"])
        programs["zenoh-router"] = "EXITED"
        self._write_state(state)

    def kill_program(self, program: str) -> None:
        """Abruptly terminate one managed program in the isolated fixture."""
        if program == "zenoh-router":
            self._kill_router(sig=signal.SIGKILL)
            return
        worker = self._workers[program]
        if worker.process.poll() is None:
            worker.process.kill()
        self._wait_until(
            lambda: worker.process.poll() is not None or None,
            timeout_s=5.0,
            label=f"{program} killed",
        )
        self.refresh_process_states()

    def exit_codes(self) -> dict[str, int | None]:
        """Return observed process exit codes without forcing any process."""
        self.refresh_process_states()
        return {name: worker.process.returncode for name, worker in self._workers.items()}

    def report(self) -> dict[str, object]:
        """Return a compact evidence report for the isolated fixture."""
        return {
            "endpoint": self.endpoint,
            "gateway_url": self.gateway_url,
            "control_root": str(self.control_root),
            "programs": self.program_statuses(),
            "pids": self.program_pids(),
            "metrics_ports": dict(self.metrics_ports),
            "exit_codes": self.exit_codes(),
            "fault": self.store.read_fault(),
            "draining": self.store.read_draining(),
        }


def _write_yaml(path: Path, payload: Mapping[str, object]) -> None:
    path.write_text(
        yaml.safe_dump(dict(payload), sort_keys=False),
        encoding="utf-8",
    )


def _router_stop_command(endpoint: RouterEndpoint) -> list[str]:
    if endpoint.backend == "native":
        if endpoint.pid is None:
            raise RuntimeError("native test Router did not expose a PID")
        return ["__kill__", str(endpoint.pid)]
    if endpoint.container_id is None:
        raise RuntimeError("Compose test Router did not expose a container ID")
    return ["docker", "kill", "--signal=TERM", endpoint.container_id]


@contextmanager
def start_phase8_site(
    tmp_path: Path,
    *,
    delayed_task_control: bool = False,
) -> Generator[Phase8Site, None, None]:
    """Start Router, four formal services, control files, and a fake Supervisor."""
    control_root = tmp_path / "runtime"
    site_dir = control_root / "site"
    site_dir.mkdir(parents=True)
    site_dir.chmod(0o755)
    for role in APP_PROGRAMS:
        role_dir = control_root / role
        role_dir.mkdir()
        role_dir.chmod(0o700)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    worker_control = tmp_path / "worker-control"
    worker_control.mkdir()

    state_file = control_root / "supervisor-state.json"
    state_lock = control_root / "supervisor-state.lock"
    supervisorctl = control_root / "supervisorctl"
    workers: dict[str, ManagedWorker] = {}
    router_context = start_isolated_router()
    router: RouterEndpoint | None = None
    monitor_stop = threading.Event()
    monitor_thread: threading.Thread | None = None
    site: Phase8Site | None = None
    try:
        router = router_context.__enter__()
        router_stop = _router_stop_command(router)
        supervisorctl.write_text(
            _supervisor_script(
                state_file=state_file,
                lock_file=state_lock,
                router_stop=router_stop,
            ),
            encoding="utf-8",
        )
        supervisorctl.chmod(0o755)
        _atomic_write_json(
            state_file,
            {
                "programs": {program: "RUNNING" for program in EXPECTED_PROGRAMS},
                "pids": {"zenoh-router": router.pid},
            },
        )

        ready_files = {
            "resource-manager": control_root / "resource-manager" / "ready.json",
            "device-manager": control_root / "device-manager" / "ready.json",
            "task-control": control_root / "task-control" / "ready.json",
        }
        metrics_ports = {
            "resource-manager": reserve_loopback_port(),
            "device-manager": reserve_loopback_port(),
            "task-control": reserve_loopback_port(),
            "web-gateway": reserve_loopback_port(),
        }
        gateway_port = reserve_loopback_port()
        gateway_url = f"http://127.0.0.1:{gateway_port}"

        rm_config = config_dir / "resource-manager.yaml"
        _write_yaml(
            rm_config,
            {
                "site_id": SITE_ID,
                "retention_s": 60,
                "router": {"endpoint": router.endpoint},
            },
        )
        tc_config = config_dir / "task-control.yaml"
        _write_yaml(
            tc_config,
            {
                "router": {"endpoint": router.endpoint},
                "task_control": {"max_tasks": 64, "result_timeout": 60},
            },
        )
        dm_config = config_dir / "device-manager.yaml"
        raw_dm = yaml.safe_load((DEPLOY_CONFIG / "device-manager.yaml").read_text(encoding="utf-8"))
        if not isinstance(raw_dm, dict):
            raise RuntimeError("production device-manager template is not a mapping")
        dm_payload = cast(dict[str, object], raw_dm)
        router_section = cast(dict[str, object], dm_payload["router"])
        router_section["endpoint"] = router.endpoint
        dm_payload["site_id"] = SITE_ID
        _write_yaml(dm_config, dm_payload)
        gateway_config = config_dir / "gateway.yaml"
        _write_yaml(
            gateway_config,
            {
                "site_id": SITE_ID,
                "router": {"endpoint": router.endpoint},
                "frames_file": str(FRAMES_FILE),
                "device_queries": {
                    "max_concurrency": 8,
                    "single_timeout_ms": 1000,
                    "total_timeout_ms": 4000,
                },
                "websocket": {"queue_capacity": 128},
            },
        )

        rm = _start_worker(
            name="resource-manager",
            command=[
                sys.executable,
                "-m",
                "resource_manager",
                "--config",
                str(rm_config),
                "--ready-file",
                str(ready_files["resource-manager"]),
                "--control-dir",
                str(control_root),
                "--metrics-port",
                str(metrics_ports["resource-manager"]),
            ],
            log_dir=log_dir,
        )
        workers["resource-manager"] = rm
        wait_for_file(ready_files["resource-manager"], worker=rm)

        dm = _start_worker(
            name="device-manager",
            command=[
                sys.executable,
                "-m",
                "device_manager",
                "--config",
                str(dm_config),
                "--ready-file",
                str(ready_files["device-manager"]),
                "--control-dir",
                str(control_root),
                "--metrics-port",
                str(metrics_ports["device-manager"]),
            ],
            log_dir=log_dir,
        )
        workers["device-manager"] = dm
        wait_for_file(ready_files["device-manager"], worker=dm)

        if delayed_task_control:
            tc_command = [
                sys.executable,
                str(TASK_CONTROL_WORKER),
                "--endpoint",
                router.endpoint,
                "--control-dir",
                str(worker_control),
                "--report",
                str(worker_control / "task-control-report.json"),
                "--ready-file",
                str(ready_files["task-control"]),
                "--max-tasks",
                "64",
                "--result-timeout",
                "60",
                "--site-control-dir",
                str(control_root),
                "--metrics-port",
                str(metrics_ports["task-control"]),
                "--delay-submit-unknown",
            ]
        else:
            tc_command = [
                sys.executable,
                "-m",
                "task_control",
                "--config",
                str(tc_config),
                "--ready-file",
                str(ready_files["task-control"]),
                "--control-dir",
                str(control_root),
                "--metrics-port",
                str(metrics_ports["task-control"]),
            ]
        tc = _start_worker(
            name="task-control",
            command=tc_command,
            log_dir=log_dir,
        )
        workers["task-control"] = tc
        wait_for_file(ready_files["task-control"], worker=tc)

        gateway = _start_worker(
            name="web-gateway",
            command=[
                sys.executable,
                "-m",
                "web_gateway",
                "--config",
                str(gateway_config),
                "--host",
                "127.0.0.1",
                "--port",
                str(gateway_port),
                "--control-dir",
                str(control_root),
                "--metrics-port",
                str(metrics_ports["web-gateway"]),
            ],
            log_dir=log_dir,
        )
        workers["web-gateway"] = gateway

        deadline = time.monotonic() + 15.0
        while True:
            if gateway.process.poll() is not None:
                raise RuntimeError(f"web-gateway exited early: {gateway.log_path.read_text()}")
            try:
                devices_response = httpx.get(f"{gateway_url}/api/v1/devices", timeout=2.0)
                if devices_response.status_code == 200:
                    raw_payload: object = devices_response.json()
                    if isinstance(raw_payload, Mapping):
                        devices = cast(Mapping[str, object], raw_payload).get("devices")
                        if isinstance(devices, list):
                            device_rows = cast(list[object], devices)
                            if len(device_rows) == 3:
                                break
            except (httpx.HTTPError, ValueError, AttributeError):
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError("gateway did not expose three devices within 15s")
            time.sleep(0.05)

        pids = {
            "zenoh-router": router.pid,
            **{name: worker.process.pid for name, worker in workers.items()},
        }
        _atomic_write_json(
            state_file,
            {
                "programs": {program: "RUNNING" for program in EXPECTED_PROGRAMS},
                "pids": pids,
            },
        )
        monitor_thread = threading.Thread(
            target=lambda: _monitor_loop(workers, state_file, state_lock, monitor_stop),
            name="phase8-process-monitor",
            daemon=True,
        )
        monitor_thread.start()
        site = Phase8Site(
            endpoint=router.endpoint,
            gateway_url=gateway_url,
            control_root=control_root,
            config_dir=config_dir,
            supervisorctl=supervisorctl,
            supervisor_config=ROOT / "deploy" / "mock" / "supervisord.conf",
            metrics_ports=metrics_ports,
            _workers=workers,
            _state_file=state_file,
            _state_lock=state_lock,
            _monitor_stop=monitor_stop,
            _monitor_thread=monitor_thread,
            _router_stop=router_stop,
        )
        site.refresh_process_states()
        if not site.poll_health_once():
            raise RuntimeError(f"site did not pass initial readiness: {site.last_health_error}")
        site.wait_until_admitted()
        yield site
    finally:
        monitor_stop.set()
        if monitor_thread is not None:
            monitor_thread.join(timeout=2.0)
        for worker in reversed(tuple(workers.values())):
            force_stop(worker)
        if router is not None:
            router_context.__exit__(None, None, None)


def _monitor_loop(
    workers: Mapping[str, ManagedWorker],
    state_file: Path,
    state_lock: Path,
    stop: threading.Event,
) -> None:
    while not stop.wait(0.02):
        with suppress(Exception), _file_lock(state_lock):
            raw: object = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                state = cast(dict[str, object], raw)
                programs = cast(dict[str, str], state["programs"])
                pids = cast(dict[str, int | None], state["pids"])
                for name, worker in workers.items():
                    programs[name] = "RUNNING" if worker.process.poll() is None else "EXITED"
                    pids[name] = worker.process.pid
                _atomic_write_json(state_file, state)


__all__ = [
    "APP_PROGRAMS",
    "EXPECTED_PROGRAMS",
    "SITE_ID",
    "Phase8Site",
    "start_phase8_site",
]
