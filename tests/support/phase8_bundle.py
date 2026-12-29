"""Run an immutable delivered bundle in an isolated Compose project."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx

from tests.support.tls_router import generate_tls_material

ROOT = Path(__file__).resolve().parents[2]
EXPECTED_PROGRAMS = (
    "zenoh-router",
    "resource-manager",
    "device-manager",
    "task-control",
    "web-gateway",
)
ROLE_SECRET_SPECS = (
    ("router", 10001, "server.pem", "server.key"),
    ("resource-manager", 10002, "client.pem", "client.key"),
    ("device-manager", 10003, "client.pem", "client.key"),
    ("task-control", 10004, "client.pem", "client.key"),
    ("gateway", 10005, "client.pem", "client.key"),
)
METRICS_PORTS = {
    "resource-manager": 9102,
    "device-manager": 9103,
    "task-control": 9104,
    "web-gateway": 9105,
}
_METRIC_LINE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+([-+0-9.eE]+)$")


class BundleAcceptanceError(RuntimeError):
    """One delivered-bundle acceptance invariant failed."""


def _mapping(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise BundleAcceptanceError(f"{label} must be a JSON object")
    raw = cast(Mapping[object, object], value)
    result: dict[str, object] = {}
    for key, item in raw.items():
        if not isinstance(key, str):
            raise BundleAcceptanceError(f"{label} keys must be strings")
        result[key] = item
    return result


def _string(value: object, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BundleAcceptanceError(f"{label} must be a non-empty string")
    return value


def run_command(
    command: Sequence[str | Path],
    *,
    cwd: Path | None = None,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess[str]:
    """Run one non-interactive command with stdin closed."""
    rendered = [str(item) for item in command]
    return subprocess.run(
        rendered,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def require_success(
    result: subprocess.CompletedProcess[str],
    *,
    label: str,
) -> subprocess.CompletedProcess[str]:
    """Raise a bounded diagnostic when a command exits non-zero."""
    if result.returncode == 0:
        return result
    detail = (result.stdout + "\n" + result.stderr).strip()
    if len(detail) > 4000:
        detail = detail[-4000:]
    raise BundleAcceptanceError(f"{label} exited {result.returncode}:\n{detail}")


@dataclass(frozen=True, slots=True)
class BundleMetadata:
    """Immutable identity of one delivered offline bundle."""

    root: Path
    manifest: dict[str, object]
    version: str
    source_commit: str
    platform: str
    image_ref: str
    image_id: str
    archive: Path
    archive_sha256: str


def load_bundle_metadata(bundle_dir: Path) -> BundleMetadata:
    """Verify bundle checksums and return its manifest identity."""
    root = bundle_dir.expanduser().resolve()
    if not root.is_dir():
        raise BundleAcceptanceError(f"bundle directory does not exist: {root}")
    require_success(
        run_command(["sha256sum", "-c", "SHA256SUMS", "--quiet"], cwd=root, timeout=60.0),
        label="bundle SHA256SUMS",
    )
    manifest = _mapping(
        json.loads((root / "manifest.json").read_text(encoding="utf-8")),
        label="manifest.json",
    )
    if manifest.get("schema_version") != 1:
        raise BundleAcceptanceError("manifest schema_version must be 1")
    if manifest.get("bundle_type") != "command-platform-mock-offline":
        raise BundleAcceptanceError("manifest bundle_type is not command-platform-mock-offline")
    platform = _string(manifest.get("platform"), label="manifest platform")
    if platform != "linux/amd64":
        raise BundleAcceptanceError(f"bundle platform must be linux/amd64, got {platform!r}")
    version = _string(manifest.get("version"), label="manifest version")
    source_commit = _string(manifest.get("source_commit"), label="manifest source_commit")
    image = _mapping(manifest.get("image"), label="manifest image")
    image_ref = _string(image.get("reference"), label="manifest image reference")
    image_id = _string(image.get("id"), label="manifest image id")
    archive_name = _string(image.get("archive"), label="manifest image archive")
    archive_sha256 = _string(image.get("archive_sha256"), label="manifest image archive_sha256")
    archive = root / archive_name
    if archive.is_symlink() or not archive.is_file():
        raise BundleAcceptanceError(f"bundle image archive is missing: {archive_name}")
    actual_archive_sha256 = _sha256_file(archive)
    if actual_archive_sha256 != archive_sha256:
        raise BundleAcceptanceError("bundle image archive does not match manifest SHA-256")
    return BundleMetadata(
        root=root,
        manifest=manifest,
        version=version,
        source_commit=source_commit,
        platform=platform,
        image_ref=image_ref,
        image_id=image_id,
        archive=archive,
        archive_sha256=archive_sha256,
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _image_inspect(image: str) -> tuple[str, str] | None:
    result = run_command(
        ["docker", "image", "inspect", "--format", "{{.Id}} {{.Os}}/{{.Architecture}}", image],
        timeout=30.0,
    )
    if result.returncode != 0:
        return None
    fields = result.stdout.strip().split()
    if len(fields) != 2:
        raise BundleAcceptanceError(f"unexpected docker image inspect output for {image!r}")
    return fields[0], fields[1]


def ensure_bundle_image(metadata: BundleMetadata) -> None:
    """Load the archive when absent and verify exact image identity and platform."""
    current_ref = _image_inspect(metadata.image_ref)
    if current_ref is not None and current_ref[0] != metadata.image_id:
        raise BundleAcceptanceError(
            f"{metadata.image_ref} already points to {current_ref[0]}, expected {metadata.image_id}"
        )
    current_id = _image_inspect(metadata.image_id)
    if current_id is None:
        loaded = require_success(
            run_command(
                ["docker", "load", "--input", metadata.archive],
                timeout=600.0,
            ),
            label="docker load",
        )
        del loaded
    loaded_id = _image_inspect(metadata.image_id)
    if loaded_id is None:
        raise BundleAcceptanceError(f"bundle image is not loaded: {metadata.image_id}")
    if loaded_id != (metadata.image_id, metadata.platform):
        raise BundleAcceptanceError(
            f"loaded image is {loaded_id!r}, expected {(metadata.image_id, metadata.platform)!r}"
        )
    loaded_ref = _image_inspect(metadata.image_ref)
    if loaded_ref != loaded_id:
        raise BundleAcceptanceError(
            f"loaded image tag {metadata.image_ref} resolves to {loaded_ref!r}, "
            f"expected {loaded_id!r}"
        )


def reserve_host_port(bind_ip: str) -> int:
    """Reserve one free host TCP port on the configured explicit address."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind((bind_ip, 0))
        return int(listener.getsockname()[1])


def _docker_mount(source: Path, target: str, *, readonly: bool = False) -> str:
    rendered = f"type=bind,source={source},target={target}"
    return f"{rendered},readonly" if readonly else rendered


def _prepare_secrets(work_dir: Path, image_id: str) -> Path:
    tls_source = work_dir / "tls-source"
    material = generate_tls_material(
        tls_source,
        client_roles=("resource-manager", "device-manager", "task-control", "gateway"),
    )
    target = work_dir / "secrets"
    target.mkdir(mode=0o755)
    shutil.copy2(material.ca_certificate, target / "ca.pem")
    (target / "ca.pem").chmod(0o444)
    commands = [
        "set -eu",
        "chown 0:0 /secrets /secrets/ca.pem",
        "chmod 0755 /secrets",
        "chmod 0444 /secrets/ca.pem",
    ]
    for role, uid, cert_name, key_name in ROLE_SECRET_SPECS:
        role_dir = target / role
        role_dir.mkdir(mode=0o700)
        if role == "router":
            certificate = material.server_certificate
            private_key = material.server_private_key
        else:
            certificate, private_key = material.client_identities[role]
        shutil.copy2(certificate, role_dir / cert_name)
        shutil.copy2(private_key, role_dir / key_name)
        commands.extend(
            [
                f"chown -R {uid}:{uid} /secrets/{role}",
                f"chmod 0500 /secrets/{role}",
                f"chmod 0400 /secrets/{role}/{cert_name} /secrets/{role}/{key_name}",
            ]
        )
    shutil.rmtree(tls_source)
    require_success(
        run_command(
            [
                "docker",
                "run",
                "--rm",
                "--pull=never",
                "--entrypoint",
                "/bin/sh",
                "--mount",
                _docker_mount(target, "/secrets"),
                image_id,
                "-c",
                " && ".join(commands),
            ],
            timeout=120.0,
        ),
        label="prepare site secrets",
    )
    return target


def _restore_secrets_ownership(secrets_dir: Path, image_id: str) -> None:
    if not secrets_dir.exists():
        return
    require_success(
        run_command(
            [
                "docker",
                "run",
                "--rm",
                "--pull=never",
                "--entrypoint",
                "/bin/sh",
                "--mount",
                _docker_mount(secrets_dir, "/secrets"),
                image_id,
                "-c",
                f"chown -R {os.getuid()}:{os.getgid()} /secrets && chmod -R u+rwX /secrets",
            ],
            timeout=120.0,
        ),
        label="restore temporary secret ownership",
    )
    shutil.rmtree(secrets_dir)


def write_site_env(
    bundle_dir: Path,
    *,
    project_name: str,
    bind_ip: str,
    port: int,
    secrets_dir: Path,
    overrides: Mapping[str, str] | None = None,
) -> None:
    """Render one isolated host environment from the bundle template."""
    replacements = {
        "COMPOSE_PROJECT_NAME": project_name,
        "WEB_BIND_IP": bind_ip,
        "WEB_PORT": str(port),
        "SITE_SECRETS_DIR": str(secrets_dir),
    }
    if overrides is not None:
        replacements.update(overrides)
    lines: list[str] = []
    seen: set[str] = set()
    for line in (bundle_dir / ".env.example").read_text(encoding="utf-8").splitlines():
        key = line.split("=", 1)[0] if "=" in line and not line.lstrip().startswith("#") else ""
        if key in replacements:
            if key in seen:
                raise BundleAcceptanceError(f".env.example contains duplicate key {key}")
            seen.add(key)
            lines.append(f"{key}={replacements[key]}")
        else:
            lines.append(line)
    missing = set(replacements) - seen
    if missing:
        raise BundleAcceptanceError(f".env.example is missing keys: {sorted(missing)!r}")
    env_path = bundle_dir / ".env"
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    env_path.chmod(0o600)


def parse_metric(
    text: str,
    name: str,
    *,
    labels: Mapping[str, str] | None = None,
    default: float | None = None,
) -> float:
    """Read one exact Prometheus gauge or counter sample."""
    expected_labels = {} if labels is None else dict(labels)
    for line in text.splitlines():
        match = _METRIC_LINE.match(line)
        if match is None or match.group(1) != name:
            continue
        raw_labels = match.group(2)
        parsed: dict[str, str] = {}
        if raw_labels:
            for item in raw_labels[1:-1].split(","):
                key, value = item.split("=", 1)
                parsed[key] = value.strip('"').replace('\\"', '"').replace("\\\\", "\\")
        if parsed == expected_labels:
            return float(match.group(3))
    if default is not None:
        return default
    raise BundleAcceptanceError(f"metric {name} with labels {expected_labels!r} was not found")


def parse_supervisor_statuses(text: str) -> dict[str, str]:
    """Parse `supervisorctl status` output into program -> state."""
    statuses: dict[str, str] = {}
    for line in text.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[0] in EXPECTED_PROGRAMS:
            statuses[fields[0]] = fields[1]
    return statuses


@dataclass(slots=True)
class Phase8BundleSite:
    """One real isolated site started from a delivered offline bundle copy."""

    metadata: BundleMetadata
    work_dir: Path
    bundle_dir: Path
    secrets_dir: Path
    project_name: str
    bind_ip: str
    port: int

    @property
    def url(self) -> str:
        host = f"[{self.bind_ip}]" if ":" in self.bind_ip else self.bind_ip
        return f"http://{host}:{self.port}"

    def compose(
        self,
        *arguments: str,
        timeout: float = 120.0,
    ) -> subprocess.CompletedProcess[str]:
        return run_command(
            [
                "docker",
                "compose",
                "--env-file",
                ".env",
                "-f",
                "compose.yaml",
                *arguments,
            ],
            cwd=self.bundle_dir,
            timeout=timeout,
        )

    def run_script(
        self,
        name: str,
        *arguments: str,
        timeout: float = 180.0,
    ) -> subprocess.CompletedProcess[str]:
        return run_command(
            ["bash", f"bin/{name}", *arguments],
            cwd=self.bundle_dir,
            timeout=timeout,
        )

    def compose_exec(
        self,
        command: Sequence[str],
        *,
        timeout: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        return self.compose(
            "exec",
            "-T",
            "command-platform",
            *command,
            timeout=timeout,
        )

    def container_ids(self) -> list[str]:
        result = self.compose("ps", "-a", "-q", "command-platform", timeout=30.0)
        require_success(result, label="compose ps")
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def container_id(self) -> str:
        ids = self.container_ids()
        if len(ids) != 1:
            raise BundleAcceptanceError(f"expected one site container, found {ids!r}")
        return ids[0]

    def container_state(self) -> str:
        result = run_command(
            [
                "docker",
                "inspect",
                "--format",
                "{{.State.Status}}",
                self.container_id(),
            ],
            timeout=30.0,
        )
        require_success(result, label="inspect container state")
        return result.stdout.strip()

    def port_bindings(self) -> list[str]:
        result = run_command(
            ["docker", "port", self.container_id(), "8080/tcp"],
            timeout=30.0,
        )
        require_success(result, label="docker port")
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def preflight(self) -> subprocess.CompletedProcess[str]:
        return self.run_script("preflight", timeout=120.0)

    def start(self) -> None:
        preflight = self.preflight()
        require_success(preflight, label="bundle preflight")
        require_success(
            self.compose(
                "up",
                "-d",
                "--no-build",
                "--pull",
                "never",
                timeout=180.0,
            ),
            label="compose up",
        )
        status = self.run_script("status", "--wait", "60", timeout=90.0)
        require_success(status, label="site status")
        if "READY:" not in status.stdout:
            raise BundleAcceptanceError(f"site status did not report READY: {status.stdout}")
        self.wait_for_admission(timeout_s=20.0)

    def wait_for_admission(self, *, timeout_s: float = 20.0) -> None:
        """Wait until Task Control and Gateway have both observed READY markers."""
        probe = (
            "import json, time; from pathlib import Path; "
            "tc_path=Path('/run/command-platform/task-control/admission.json'); "
            "gw_path=Path('/run/command-platform/web-gateway/status.json'); "
            f"deadline=time.monotonic()+{timeout_s!r}; "
            "admitted=False\n"
            "while time.monotonic() < deadline:\n"
            "    try:\n"
            "        tc=json.loads(tc_path.read_text()); gw=json.loads(gw_path.read_text())\n"
            "    except (OSError, ValueError):\n"
            "        pass\n"
            "    else:\n"
            "        admitted=(tc.get('accepting') is True and tc.get('state') == 'READY' "
            "and gw.get('site_state') == 'READY' and gw.get('closed') is False)\n"
            "        if admitted: break\n"
            "    time.sleep(0.05)\n"
            "raise SystemExit(0 if admitted else 1)"
        )
        result = self.compose_exec(
            ["/opt/platform/venv/bin/python", "-c", probe],
            timeout=timeout_s + 10.0,
        )
        require_success(result, label="site admission propagation")

    def status(self, wait_seconds: int = 0) -> subprocess.CompletedProcess[str]:
        return self.run_script("status", "--wait", str(wait_seconds), timeout=wait_seconds + 30.0)

    def stop_site(
        self,
        *arguments: str,
        timeout: float = 150.0,
    ) -> subprocess.CompletedProcess[str]:
        return self.run_script("stop-site", *arguments, timeout=timeout)

    def compose_down(self) -> None:
        self.compose("down", "--remove-orphans", "--timeout", "5", timeout=90.0)

    def supervisor_statuses(self) -> dict[str, str]:
        result = self.compose_exec(
            [
                "/usr/bin/supervisorctl",
                "-c",
                "/etc/command-platform/supervisord.conf",
                "status",
            ]
        )
        if result.returncode not in {0, 3}:
            raise BundleAcceptanceError(
                f"supervisorctl status exited {result.returncode}:\n"
                f"{result.stdout}\n{result.stderr}"
            )
        return parse_supervisor_statuses(result.stdout)

    def supervisor_pid(self, program: str) -> int:
        if program not in EXPECTED_PROGRAMS:
            raise BundleAcceptanceError(f"unknown managed program: {program}")
        result = require_success(
            self.compose_exec(
                [
                    "/usr/bin/supervisorctl",
                    "-c",
                    "/etc/command-platform/supervisord.conf",
                    "pid",
                    program,
                ]
            ),
            label=f"supervisorctl pid {program}",
        )
        try:
            return int(result.stdout.strip())
        except ValueError as exc:
            raise BundleAcceptanceError(f"invalid PID for {program}: {result.stdout!r}") from exc

    def kill_pid(self, pid: int) -> None:
        require_success(
            self.compose_exec(
                [
                    "/opt/platform/venv/bin/python",
                    "-c",
                    f"import os, signal; os.kill({pid}, signal.SIGKILL)",
                ]
            ),
            label=f"kill PID {pid}",
        )

    def metrics(self, role: str) -> str:
        try:
            port = METRICS_PORTS[role]
        except KeyError as exc:
            raise BundleAcceptanceError(f"unknown metrics role: {role}") from exc
        result = require_success(
            self.compose_exec(
                [
                    "/opt/platform/venv/bin/python",
                    "-c",
                    "import urllib.request; "
                    f"print(urllib.request.urlopen("
                    f"'http://127.0.0.1:{port}/metrics', timeout=2).read().decode())",
                ],
                timeout=15.0,
            ),
            label=f"metrics {role}",
        )
        return result.stdout

    def logs(self) -> str:
        result = require_success(
            self.compose("logs", "--no-color", "command-platform", timeout=60.0),
            label="compose logs",
        )
        return result.stdout + result.stderr

    def request(
        self,
        method: str,
        path: str,
        *,
        payload: Mapping[str, object] | None = None,
        timeout: float = 5.0,
    ) -> httpx.Response:
        return httpx.request(
            method,
            f"{self.url}{path}",
            json=dict(payload) if payload is not None else None,
            timeout=timeout,
        )

    def get_json(self, path: str, *, timeout: float = 5.0) -> dict[str, object]:
        response = self.request("GET", path, timeout=timeout)
        response.raise_for_status()
        raw: object = response.json()
        if not isinstance(raw, Mapping):
            raise BundleAcceptanceError(f"GET {path} did not return a JSON object")
        return dict(cast(Mapping[str, object], raw))

    def submit_move(
        self,
        *,
        device_id: str = "UAV-001",
        frame_id: str = "map2",
        x: float,
        y: float,
        speed_mps: float,
        request_id: str | None = None,
    ) -> tuple[str, dict[str, object]]:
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
        if not isinstance(raw, Mapping):
            raise BundleAcceptanceError("task submission did not return a JSON object")
        return resolved_request_id, dict(cast(Mapping[str, object], raw))

    def task(self, task_id: str) -> dict[str, object]:
        return self.get_json(f"/api/v1/tasks/{task_id}")

    def wait_until[ResultT](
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
                raise BundleAcceptanceError(f"timed out after {timeout_s:g}s waiting for {label}")
            time.sleep(0.05)

    def wait_for_task(
        self,
        task_id: str,
        statuses: set[str] | frozenset[str] | str,
        *,
        timeout_s: float = 45.0,
    ) -> dict[str, object]:
        allowed = {statuses} if isinstance(statuses, str) else set(statuses)

        def reached() -> dict[str, object] | None:
            payload = self.task(task_id)
            summary = cast(Mapping[str, object], payload.get("summary"))
            return payload if summary.get("status") in allowed else None

        return self.wait_until(
            reached,
            timeout_s=timeout_s,
            label=f"task {task_id} status in {sorted(allowed)!r}",
        )

    def wait_for_resource(
        self,
        device_id: str,
        *,
        status: str,
        owner_task_id: str | None = None,
        ref_count: int | None = None,
        timeout_s: float = 30.0,
    ) -> dict[str, object]:
        def reached() -> dict[str, object] | None:
            payload = self.get_json(f"/api/v1/devices/{device_id}")
            resource = cast(Mapping[str, object], payload.get("resource"))
            if resource.get("status") != status:
                return None
            if owner_task_id is not None and resource.get("owner_task_id") != owner_task_id:
                return None
            if ref_count is not None and resource.get("ref_count") != ref_count:
                return None
            return payload

        return self.wait_until(
            reached,
            timeout_s=timeout_s,
            label=f"{device_id} resource {status}",
        )

    def wait_for_program_state(
        self,
        program: str,
        expected: set[str] | frozenset[str] | str,
        *,
        timeout_s: float = 20.0,
    ) -> str:
        allowed = {expected} if isinstance(expected, str) else set(expected)

        def reached() -> str | None:
            state = self.supervisor_statuses().get(program)
            return state if state in allowed else None

        return str(
            self.wait_until(
                reached,
                timeout_s=timeout_s,
                label=f"{program} supervisor state {sorted(allowed)!r}",
            )
        )


@contextmanager
def staged_bundle(
    bundle_dir: Path,
    work_dir: Path,
    *,
    image_id: str,
    bind_ip: str = "127.0.0.1",
    port: int | None = None,
    project_name: str | None = None,
    overrides: Mapping[str, str] | None = None,
) -> Generator[Phase8BundleSite, None, None]:
    """Copy a bundle, prepare temporary secrets and `.env`, then clean them up."""
    work_dir.mkdir(parents=True, exist_ok=True)
    metadata = load_bundle_metadata(bundle_dir)
    if metadata.image_id != image_id:
        raise BundleAcceptanceError(
            f"bundle image id {metadata.image_id} does not match loaded image {image_id}"
        )
    site_bundle = work_dir / "bundle"
    shutil.copytree(metadata.root, site_bundle)
    (site_bundle / ".env").unlink(missing_ok=True)
    try:
        secrets = _prepare_secrets(work_dir, image_id)
        resolved_port = port if port is not None else reserve_host_port(bind_ip)
        resolved_project = project_name or f"p8-accept-{uuid4().hex[:10]}"
        write_site_env(
            site_bundle,
            project_name=resolved_project,
            bind_ip=bind_ip,
            port=resolved_port,
            secrets_dir=secrets,
            overrides=overrides,
        )
        yield Phase8BundleSite(
            metadata=metadata,
            work_dir=work_dir,
            bundle_dir=site_bundle,
            secrets_dir=secrets,
            project_name=resolved_project,
            bind_ip=bind_ip,
            port=resolved_port,
        )
    finally:
        secrets_path = work_dir / "secrets"
        if secrets_path.exists():
            _restore_secrets_ownership(secrets_path, image_id)


@contextmanager
def start_bundle_site(
    bundle_dir: Path,
    work_dir: Path,
    *,
    bind_ip: str = "127.0.0.1",
    port: int | None = None,
    project_name: str | None = None,
    overrides: Mapping[str, str] | None = None,
) -> Generator[Phase8BundleSite, None, None]:
    """Start one isolated delivered-bundle site and always clean it up."""
    metadata = load_bundle_metadata(bundle_dir)
    ensure_bundle_image(metadata)
    with staged_bundle(
        bundle_dir,
        work_dir,
        image_id=metadata.image_id,
        bind_ip=bind_ip,
        port=port,
        project_name=project_name,
        overrides=overrides,
    ) as site:
        try:
            site.start()
            yield site
        finally:
            if site.container_ids():
                site.compose_down()


__all__ = [
    "EXPECTED_PROGRAMS",
    "METRICS_PORTS",
    "BundleAcceptanceError",
    "BundleMetadata",
    "Phase8BundleSite",
    "ensure_bundle_image",
    "load_bundle_metadata",
    "parse_metric",
    "parse_supervisor_statuses",
    "require_success",
    "reserve_host_port",
    "run_command",
    "staged_bundle",
    "start_bundle_site",
    "write_site_env",
]
