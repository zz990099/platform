"""Start and stop an isolated Zenoh Router for each integration test."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

ROOT = Path(__file__).resolve().parents[2]
ROUTER_CONFIG = ROOT / "infra" / "router" / "router.json5"
ROUTER_COMPOSE = ROOT / "infra" / "router" / "compose.yaml"
LOCAL_ZENOHD = ROOT / ".artifacts" / "toolchain" / "zenohd" / "bin" / "zenohd"


@dataclass(frozen=True)
class RouterEndpoint:
    """Connection details for a router owned by the current test."""

    endpoint: str
    host: str
    port: int
    backend: Literal["native", "compose"]
    pid: int | None = None
    container_id: str | None = None


def reserve_loopback_port() -> int:
    """Reserve a free loopback port for one isolated router."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _read_log(path: Path) -> str:
    """Read captured router logs for actionable failure messages."""
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def _wait_for_tcp(
    *,
    host: str,
    port: int,
    timeout_s: float,
    process: subprocess.Popen[bytes] | None = None,
    log_path: Path | None = None,
) -> None:
    """Wait by polling the actual TCP listener instead of a fixed delay."""
    deadline = time.monotonic() + timeout_s
    while True:
        if process is not None and process.poll() is not None:
            log_text = _read_log(log_path) if log_path is not None else ""
            raise RuntimeError(f"router exited early with status {process.returncode}:\n{log_text}")
        try:
            with socket.create_connection((host, port), timeout=0.25):
                return
        except OSError:
            if time.monotonic() >= deadline:
                log_text = _read_log(log_path) if log_path is not None else ""
                raise RuntimeError(
                    f"router did not listen on {host}:{port} within {timeout_s}s:\n{log_text}"
                ) from None
            time.sleep(0.05)


@contextmanager
def _native_router(binary: Path, timeout_s: float) -> Generator[RouterEndpoint, None, None]:
    """Run a zenohd executable on an ephemeral loopback port."""
    if not binary.is_file():
        raise RuntimeError(f"router binary does not exist: {binary}")
    if not ROUTER_CONFIG.is_file():
        raise RuntimeError(f"router config does not exist: {ROUTER_CONFIG}")

    port = reserve_loopback_port()
    endpoint = f"tcp/127.0.0.1:{port}"
    source = ROUTER_CONFIG.read_text(encoding="utf-8")
    rendered = source.replace("tcp/0.0.0.0:7447", endpoint)
    if rendered == source:
        raise RuntimeError("router config does not contain the expected listen endpoint")
    with _native_router_from_config(
        binary,
        port=port,
        config_text=rendered,
        client_endpoint=lambda current_port: f"tcp/127.0.0.1:{current_port}",
        timeout_s=timeout_s,
    ) as router_endpoint:
        yield router_endpoint


def _run_compose(
    project_name: str,
    args: list[str],
    *,
    compose_file: Path = ROUTER_COMPOSE,
) -> subprocess.CompletedProcess[str]:
    """Run one Compose command against the isolated router project."""
    return subprocess.run(
        [
            "docker",
            "compose",
            "--ansi",
            "never",
            "-f",
            str(compose_file),
            "-p",
            project_name,
            *args,
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )


def _compose_logs(project_name: str, *, compose_file: Path = ROUTER_COMPOSE) -> str:
    """Capture logs for a failed isolated Compose router."""
    result = _run_compose(
        project_name,
        ["logs", "--no-color", "--no-log-prefix"],
        compose_file=compose_file,
    )
    return (result.stdout + result.stderr).strip()


def _compose_container_status(
    project_name: str,
    *,
    compose_file: Path = ROUTER_COMPOSE,
) -> tuple[str | None, str | None]:
    """Return container ID and Docker state for an isolated Compose service."""
    lookup = _run_compose(project_name, ["ps", "-q"], compose_file=compose_file)
    container_id = lookup.stdout.strip().splitlines()[-1] if lookup.stdout.strip() else None
    if container_id is None:
        return None, None
    inspect = subprocess.run(
        ["docker", "inspect", "--format", "{{.State.Status}}", container_id],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    status = inspect.stdout.strip() if inspect.returncode == 0 else None
    return container_id, status


@contextmanager
def _compose_router_from_file(
    compose_file: Path,
    *,
    client_endpoint: Callable[[int], str],
    timeout_s: float,
    project_prefix: str = "cp-router-test-",
) -> Generator[RouterEndpoint, None, None]:
    """Start one isolated Compose Router from an explicit Compose file."""
    port = reserve_loopback_port()
    project_name = f"{project_prefix}{uuid.uuid4().hex[:12]}"
    env = os.environ.copy()
    env["ZENOH_TEST_PORT"] = str(port)

    start = subprocess.run(
        [
            "docker",
            "compose",
            "--ansi",
            "never",
            "-f",
            str(compose_file),
            "-p",
            project_name,
            "up",
            "--detach",
            "--no-build",
        ],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    if start.returncode != 0:
        cleanup = _run_compose(
            project_name,
            ["down", "--volumes", "--remove-orphans", "--timeout", "5"],
            compose_file=compose_file,
        )
        raise RuntimeError(
            f"failed to start Compose router:\n{start.stdout}\n{start.stderr}\n"
            f"cleanup output:\n{cleanup.stdout}\n{cleanup.stderr}"
        )

    active_error: BaseException | None = None
    try:
        deadline = time.monotonic() + timeout_s
        while True:
            container_id, status = _compose_container_status(
                project_name,
                compose_file=compose_file,
            )
            if container_id is not None and status in {"exited", "dead"}:
                raise RuntimeError(
                    f"Compose router exited with status {status}:\n"
                    f"{_compose_logs(project_name, compose_file=compose_file)}"
                )
            if status == "running":
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                        break
                except OSError:
                    pass
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"Compose router did not listen on port {port} within {timeout_s}s:\n"
                    f"{_compose_logs(project_name, compose_file=compose_file)}"
                )
            time.sleep(0.05)

        yield RouterEndpoint(
            endpoint=client_endpoint(port),
            host="127.0.0.1",
            port=port,
            backend="compose",
            container_id=container_id,
        )
    except BaseException as exc:
        active_error = exc
        raise
    finally:
        cleanup = _run_compose(
            project_name,
            ["down", "--volumes", "--remove-orphans", "--timeout", "5"],
            compose_file=compose_file,
        )
        if cleanup.returncode != 0 and active_error is None:
            raise RuntimeError(
                f"failed to clean up Compose router:\n{cleanup.stdout}\n{cleanup.stderr}"
            )


@contextmanager
def _compose_router(timeout_s: float) -> Generator[RouterEndpoint, None, None]:
    """Start the repository Compose Router in a unique project."""
    with _compose_router_from_file(
        ROUTER_COMPOSE,
        client_endpoint=lambda port: f"tcp/127.0.0.1:{port}",
        timeout_s=timeout_s,
    ) as endpoint:
        yield endpoint


def _resolve_router_backend() -> tuple[str, Path | None]:
    """Resolve the requested Router backend and optional native binary."""
    requested = os.environ.get("ROUTER_BACKEND", "auto").strip().lower()
    if requested not in {"auto", "native", "compose"}:
        raise RuntimeError("ROUTER_BACKEND must be auto, native, or compose")

    binary_env = os.environ.get("ZENOHD_BIN")
    binary: Path | None
    if binary_env:
        binary = Path(binary_env).expanduser().resolve()
    elif requested in {"auto", "native"} and LOCAL_ZENOHD.is_file():
        binary = LOCAL_ZENOHD
    else:
        binary = None

    if binary_env and (binary is None or not binary.is_file()):
        raise RuntimeError(f"ZENOHD_BIN does not point to a file: {binary_env}")
    if requested == "native" and binary is None:
        raise RuntimeError("ROUTER_BACKEND=native requires ZENOHD_BIN or a local zenohd")
    return requested, binary


@contextmanager
def _native_router_from_config(
    binary: Path,
    *,
    port: int,
    config_text: str,
    client_endpoint: Callable[[int], str],
    timeout_s: float,
) -> Generator[RouterEndpoint, None, None]:
    """Run native zenohd with an already rendered configuration."""
    with tempfile.TemporaryDirectory(prefix="cp-test-router-") as temp_dir:
        temp_root = Path(temp_dir)
        temp_config = temp_root / "router.json5"
        log_path = temp_root / "zenohd.log"
        temp_config.write_text(config_text, encoding="utf-8")

        with log_path.open("wb") as log_handle:
            process = subprocess.Popen(
                [str(binary), "--config", str(temp_config)],
                cwd=ROOT,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
            )
            try:
                _wait_for_tcp(
                    host="127.0.0.1",
                    port=port,
                    timeout_s=timeout_s,
                    process=process,
                    log_path=log_path,
                )
                yield RouterEndpoint(
                    endpoint=client_endpoint(port),
                    host="127.0.0.1",
                    port=port,
                    backend="native",
                    pid=process.pid,
                )
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)


@contextmanager
def start_isolated_router(
    timeout_s: float = 15.0,
) -> Generator[RouterEndpoint, None, None]:
    """Start one isolated router, using native zenohd when available."""
    requested, binary = _resolve_router_backend()

    if requested != "compose" and binary is not None:
        with _native_router(binary, timeout_s) as endpoint:
            yield endpoint
    else:
        with _compose_router(timeout_s) as endpoint:
            yield endpoint


@contextmanager
def start_isolated_router_with_config(
    *,
    render_native: Callable[[int], str],
    render_compose: Callable[[], str],
    client_endpoint: Callable[[int], str],
    compose_volumes: tuple[tuple[Path, str], ...] = (),
    timeout_s: float = 15.0,
) -> Generator[RouterEndpoint, None, None]:
    """Start one isolated Router with caller-rendered native and Compose configs."""
    requested, binary = _resolve_router_backend()
    if requested != "compose" and binary is not None:
        port = reserve_loopback_port()
        with _native_router_from_config(
            binary,
            port=port,
            config_text=render_native(port),
            client_endpoint=client_endpoint,
            timeout_s=timeout_s,
        ) as endpoint:
            yield endpoint
        return

    with tempfile.TemporaryDirectory(prefix="cp-test-custom-router-") as temp_dir:
        temp_root = Path(temp_dir)
        config_path = temp_root / "router.json5"
        config_path.write_text(render_compose(), encoding="utf-8")
        compose_lines = [
            "services:",
            "  zenoh-router:",
            "    image: eclipse/zenoh:1.10.2",
            "    command:",
            '      - "--config"',
            '      - "/etc/zenoh/router.json5"',
            "    ports:",
            '      - "127.0.0.1:${ZENOH_TEST_PORT:-17447}:7447"',
            "    read_only: true",
            '    restart: "no"',
            "    tmpfs:",
            "      - /tmp",
            "    volumes:",
            f"      - {json.dumps(f'{config_path}:/etc/zenoh/router.json5:ro')}",
        ]
        for host_path, container_path in compose_volumes:
            mount = f"{host_path}:{container_path}:ro"
            compose_lines.append(f"      - {json.dumps(mount)}")
        compose_file = temp_root / "compose.yaml"
        compose_file.write_text("\n".join(compose_lines) + "\n", encoding="utf-8")

        with _compose_router_from_file(
            compose_file,
            client_endpoint=client_endpoint,
            timeout_s=timeout_s,
            project_prefix="cp-custom-router-",
        ) as endpoint:
            yield endpoint
