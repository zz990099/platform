#!/usr/bin/env python3
"""Container-local preflight and read-only readiness checks for one Mock site."""

from __future__ import annotations

import argparse
import configparser
import json
import math
import stat
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import zenoh

from command_platform_contracts.devices.v1.bindings import (
    DEVICE_CATALOG_SERVICE_BINDINGS,
)
from command_platform_contracts.resources.v1.bindings import RESOURCE_SERVICE_BINDINGS
from command_platform_contracts.tasks.v1.bindings import TASK_CONTROL_SERVICE_BINDINGS
from command_platform_runtime.site_control import (
    SiteControlError,
    SiteControlStore,
    SiteState,
)
from device_manager.config import load_device_manager_process_config
from resource_manager.config import load_resource_manager_config
from task_control.config import load_task_control_config
from web_gateway.config import load_gateway_config

DEFAULT_CONFIG_DIR = Path("/etc/command-platform/site")
DEFAULT_SECRETS_DIR = Path("/run/site-secrets")
DEFAULT_RUNTIME_DIR = Path("/run/command-platform")
DEFAULT_SUPERVISOR_CONFIG = Path("/etc/command-platform/supervisord.conf")
DEFAULT_SUPERVISORCTL = Path("/usr/bin/supervisorctl")
DEFAULT_GATEWAY_URL = "http://127.0.0.1:8080"
CONFIG_SECRETS_DIR = Path("/run/site-secrets")
DEFAULT_READY_TTL_S = 20.0

EXPECTED_PROGRAMS = (
    "zenoh-router",
    "resource-manager",
    "device-manager",
    "task-control",
    "web-gateway",
)
PROGRAM_USERS = {
    "zenoh-router": "router",
    "resource-manager": "resource-manager",
    "device-manager": "device-manager",
    "task-control": "task-control",
    "web-gateway": "web-gateway",
}


@dataclass(frozen=True, slots=True)
class RoleSecret:
    """One role's secret directory and fixed container UID."""

    role: str
    directory: str
    uid: int
    certificate: str
    private_key: str


ROLE_SECRETS = (
    RoleSecret("router", "router", 10001, "server.pem", "server.key"),
    RoleSecret(
        "resource-manager",
        "resource-manager",
        10002,
        "client.pem",
        "client.key",
    ),
    RoleSecret(
        "device-manager",
        "device-manager",
        10003,
        "client.pem",
        "client.key",
    ),
    RoleSecret(
        "task-control",
        "task-control",
        10004,
        "client.pem",
        "client.key",
    ),
    RoleSecret("gateway", "gateway", 10005, "client.pem", "client.key"),
)
ROLE_CONFIG_FILES = {
    "resource-manager": "zenoh-resource-manager.json5",
    "device-manager": "zenoh-device-manager.json5",
    "task-control": "zenoh-task-control.json5",
    "gateway": "zenoh-gateway.json5",
}
ROLE_SECRETS_BY_NAME = {item.role: item for item in ROLE_SECRETS}


class SiteCheckError(RuntimeError):
    """A concrete site configuration, permission, process, or readiness failure."""


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def _require_regular_file(path: Path, *, label: str) -> None:
    try:
        result = path.lstat()
    except OSError as exc:
        raise SiteCheckError(f"{label} is missing or unreadable: {exc}") from exc
    if not stat.S_ISREG(result.st_mode):
        raise SiteCheckError(f"{label} must be a regular file")


def _require_directory(path: Path, *, label: str) -> None:
    try:
        result = path.lstat()
    except OSError as exc:
        raise SiteCheckError(f"{label} is missing or unreadable: {exc}") from exc
    if not stat.S_ISDIR(result.st_mode):
        raise SiteCheckError(f"{label} must be a directory")


def validate_secret_file(
    *,
    label: str,
    path: Path,
    expected_uid: int | None,
    expected_mode: int,
) -> None:
    """Validate one role secret without following a symlink."""
    try:
        result = path.lstat()
    except OSError as exc:
        raise SiteCheckError(f"{label} is missing: {exc}") from exc
    if not stat.S_ISREG(result.st_mode):
        raise SiteCheckError(f"{label} must be a regular file, not a symlink or directory")
    actual_mode = stat.S_IMODE(result.st_mode)
    if actual_mode != expected_mode:
        raise SiteCheckError(f"{label} mode is {actual_mode:04o}, expected {expected_mode:04o}")
    if expected_uid is not None and result.st_uid != expected_uid:
        raise SiteCheckError(f"{label} owner UID is {result.st_uid}, expected {expected_uid}")


def validate_role_directory(*, label: str, path: Path, expected_uid: int) -> None:
    """Require an owner-only role directory that the matching UID can traverse."""
    try:
        result = path.lstat()
    except OSError as exc:
        raise SiteCheckError(f"{label} is missing: {exc}") from exc
    if not stat.S_ISDIR(result.st_mode):
        raise SiteCheckError(f"{label} must be a directory, not a symlink or file")
    actual_mode = stat.S_IMODE(result.st_mode)
    if (actual_mode & 0o077) != 0 or (actual_mode & 0o500) != 0o500:
        raise SiteCheckError(
            f"{label} mode is {actual_mode:04o}, expected an owner-only 0500/0700 directory"
        )
    if result.st_uid != expected_uid:
        raise SiteCheckError(f"{label} owner UID is {result.st_uid}, expected {expected_uid}")


def check_secrets(secrets_dir: Path) -> None:
    """Verify the shared CA and one owner-only identity set for every role."""
    _require_directory(secrets_dir, label="site secrets directory")
    root_mode = _mode(secrets_dir)
    if (root_mode & 0o022) != 0 or (root_mode & 0o005) != 0o005:
        raise SiteCheckError(
            f"site secrets directory mode is {root_mode:04o}, "
            "expected non-writable and traversable by all container roles"
        )
    validate_secret_file(
        label=f"{secrets_dir.name}/ca.pem",
        path=secrets_dir / "ca.pem",
        expected_uid=None,
        expected_mode=0o444,
    )
    for role in ROLE_SECRETS:
        role_dir = secrets_dir / role.directory
        validate_role_directory(
            label=f"site secrets/{role.directory}",
            path=role_dir,
            expected_uid=role.uid,
        )
        validate_secret_file(
            label=f"site secrets/{role.directory}/{role.certificate}",
            path=role_dir / role.certificate,
            expected_uid=role.uid,
            expected_mode=0o400,
        )
        validate_secret_file(
            label=f"site secrets/{role.directory}/{role.private_key}",
            path=role_dir / role.private_key,
            expected_uid=role.uid,
            expected_mode=0o400,
        )


def check_supervisor_config(path: Path) -> None:
    """Validate the fixed five-program Supervisor policy before startup."""
    _require_regular_file(path, label="Supervisor config")
    parser = configparser.ConfigParser(interpolation=None)
    try:
        loaded = parser.read(path, encoding="utf-8")
    except (OSError, configparser.Error) as exc:
        raise SiteCheckError(f"Supervisor config could not be parsed: {exc}") from exc
    if not loaded:
        raise SiteCheckError(f"Supervisor config is empty: {path}")
    if not parser.has_section("unix_http_server") or not parser.has_section("supervisorctl"):
        raise SiteCheckError("Supervisor config must define unix_http_server and supervisorctl")
    socket_file = parser["unix_http_server"].get("file", "").strip()
    server_url = parser["supervisorctl"].get("serverurl", "").strip()
    if not socket_file or server_url != f"unix://{socket_file}":
        raise SiteCheckError("supervisorctl.serverurl must match unix_http_server.file")
    for program in EXPECTED_PROGRAMS:
        section = f"program:{program}"
        if not parser.has_section(section):
            raise SiteCheckError(f"Supervisor config is missing {section}")
        values = parser[section]
        if values.get("autostart", "").strip().lower() != "true":
            raise SiteCheckError(f"{section} must set autostart=true")
        if values.get("autorestart", "").strip().lower() != "false":
            raise SiteCheckError(f"{section} must set autorestart=false")
        if values.get("startretries", "").strip() != "0":
            raise SiteCheckError(f"{section} must set startretries=0")
        if values.get("user", "").strip() != PROGRAM_USERS[program]:
            raise SiteCheckError(f"{section} user must be {PROGRAM_USERS[program]!r}")


def check_control_directory(runtime_dir: Path) -> None:
    """Verify the shared root-only marker directory is readable by service UIDs."""
    site_dir = runtime_dir / "site"
    _require_directory(site_dir, label="site control directory")
    actual_mode = _mode(site_dir)
    if (actual_mode & 0o022) != 0 or (actual_mode & 0o005) != 0o005:
        raise SiteCheckError(
            f"site control directory mode is {actual_mode:04o}, "
            "expected 0755 with no group/other write access"
        )


def _config_file(config_dir: Path, name: str) -> Path:
    path = config_dir / name
    _require_regular_file(path, label=f"config file {name}")
    return path


def _get_config_value(config: zenoh.Config, key: str) -> Any:
    try:
        encoded = cast(str, config.get_json(key))
        return json.loads(encoded)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise SiteCheckError(f"Zenoh config is missing {key}: {exc}") from exc


def check_site_configs(config_dir: Path) -> tuple[str, str]:
    """Parse all site configs, enforce one site/Router, and verify role TLS."""
    try:
        resource_config = load_resource_manager_config(
            _config_file(config_dir, "resource-manager.yaml")
        )
        device_config = load_device_manager_process_config(
            _config_file(config_dir, "device-manager.yaml")
        )
        task_config = load_task_control_config(_config_file(config_dir, "task-control.yaml"))
        gateway_config = load_gateway_config(_config_file(config_dir, "gateway.yaml"))
    except SiteCheckError:
        raise
    except Exception as exc:
        raise SiteCheckError(f"site configuration is invalid: {exc}") from exc

    site_ids = {
        resource_config.site_id,
        device_config.site_id,
        gateway_config.site_id,
    }
    if len(site_ids) != 1:
        raise SiteCheckError(f"site_id values do not match: {sorted(site_ids)!r}")
    site_id = resource_config.site_id
    endpoints = {
        resource_config.router_endpoint,
        device_config.router_endpoint,
        task_config.router_endpoint,
        gateway_config.router_endpoint,
    }
    if len(endpoints) != 1:
        raise SiteCheckError(f"router.endpoint values do not match: {sorted(endpoints)!r}")
    endpoint = resource_config.router_endpoint
    if not endpoint.startswith("tls/"):
        raise SiteCheckError(f"router.endpoint must use tls/: {endpoint!r}")

    router_path = _config_file(config_dir, "router.json5")
    try:
        router_config = zenoh.Config.from_file(str(router_path))
    except Exception as exc:
        raise SiteCheckError(f"Router config is invalid: {exc}") from exc
    if _get_config_value(router_config, "mode") != "router":
        raise SiteCheckError("Router config mode must be 'router'")
    if _get_config_value(router_config, "listen/endpoints") != [endpoint]:
        raise SiteCheckError("Router listen endpoint does not match service configs")
    if _get_config_value(router_config, "transport/link/protocols") != ["tls"]:
        raise SiteCheckError("Router must enable TLS")
    if _get_config_value(router_config, "transport/link/tls/enable_mtls") is not True:
        raise SiteCheckError("Router must enable mTLS")
    if _get_config_value(router_config, "transport/link/tls/root_ca_certificate") != str(
        CONFIG_SECRETS_DIR / "ca.pem"
    ):
        raise SiteCheckError("Router CA path does not match /run/site-secrets/ca.pem")
    if _get_config_value(router_config, "transport/link/tls/listen_certificate") != str(
        CONFIG_SECRETS_DIR / "router" / "server.pem"
    ):
        raise SiteCheckError("Router certificate path does not match role layout")
    if _get_config_value(router_config, "transport/link/tls/listen_private_key") != str(
        CONFIG_SECRETS_DIR / "router" / "server.key"
    ):
        raise SiteCheckError("Router private key path does not match role layout")
    acl = _get_config_value(router_config, "access_control")
    if not isinstance(acl, Mapping) or acl.get("enabled") is not True:
        raise SiteCheckError("Router access_control must be enabled")
    if acl.get("default_permission") != "deny":
        raise SiteCheckError("Router access_control must default to deny")
    subjects = acl.get("subjects")
    expected_subjects = {"gateway", "task-control", "device-manager", "resource-manager"}
    actual_subjects = (
        {item.get("id") for item in subjects if isinstance(item, Mapping)}
        if isinstance(subjects, list)
        else set()
    )
    if actual_subjects != expected_subjects:
        raise SiteCheckError(f"Router ACL subjects are {sorted(cast(set[str], actual_subjects))!r}")

    for role, config_name in ROLE_CONFIG_FILES.items():
        role_path = _config_file(config_dir, config_name)
        try:
            role_config = zenoh.Config.from_file(str(role_path))
        except Exception as exc:
            raise SiteCheckError(f"{config_name} is invalid: {exc}") from exc
        if _get_config_value(role_config, "mode") != "client":
            raise SiteCheckError(f"{config_name} mode must be 'client'")
        if _get_config_value(role_config, "connect/endpoints") != [endpoint]:
            raise SiteCheckError(f"{config_name} endpoint does not match site configs")
        if _get_config_value(role_config, "transport/link/protocols") != ["tls"]:
            raise SiteCheckError(f"{config_name} must enable TLS")
        if _get_config_value(role_config, "transport/link/tls/enable_mtls") is not True:
            raise SiteCheckError(f"{config_name} must enable mTLS")
        if _get_config_value(role_config, "transport/link/tls/verify_name_on_connect") is not True:
            raise SiteCheckError(f"{config_name} must verify the Router name")
        secret = ROLE_SECRETS_BY_NAME[role]
        expected_ca = str(CONFIG_SECRETS_DIR / "ca.pem")
        expected_cert = str(CONFIG_SECRETS_DIR / secret.directory / secret.certificate)
        expected_key = str(CONFIG_SECRETS_DIR / secret.directory / secret.private_key)
        if _get_config_value(role_config, "transport/link/tls/root_ca_certificate") != expected_ca:
            raise SiteCheckError(f"{config_name} CA path must be {expected_ca}")
        certificate = _get_config_value(
            role_config,
            "transport/link/tls/connect_certificate",
        )
        if certificate != expected_cert:
            raise SiteCheckError(f"{config_name} certificate path must be {expected_cert}")
        if _get_config_value(role_config, "transport/link/tls/connect_private_key") != expected_key:
            raise SiteCheckError(f"{config_name} private key path must be {expected_key}")
    return site_id, endpoint


def _load_json_object(path: Path, *, label: str) -> dict[str, object]:
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SiteCheckError(f"{label} is missing or invalid: {exc}") from exc
    if not isinstance(raw, dict):
        raise SiteCheckError(f"{label} must contain a JSON object")
    return cast(dict[str, object], raw)


def _expect_equal_sequence(
    payload: Mapping[str, object],
    *,
    key: str,
    expected: Sequence[str],
    label: str,
) -> None:
    raw = payload.get(key)
    if not isinstance(raw, list) or raw != list(expected):
        raise SiteCheckError(f"{label}.{key} is {raw!r}, expected {list(expected)!r}")


def check_ready_files(runtime_dir: Path, *, site_id: str, endpoint: str) -> None:
    """Verify each server's local registration record before probing HTTP."""
    resource_key = RESOURCE_SERVICE_BINDINGS
    device_key = DEVICE_CATALOG_SERVICE_BINDINGS
    task_key = TASK_CONTROL_SERVICE_BINDINGS

    resource_path = runtime_dir / "resource-manager" / "ready.json"
    resource = _load_json_object(resource_path, label="resource-manager ready record")
    if resource.get("site_id") != site_id or resource.get("router_endpoint") != endpoint:
        raise SiteCheckError("resource-manager ready record does not match site config")
    _expect_equal_sequence(
        resource,
        key="services",
        expected=(
            resource_key.acquire.uid,
            resource_key.release.uid,
            resource_key.withdraw.uid,
            resource_key.get.uid,
            resource_key.get_claim.uid,
        ),
        label="resource-manager ready record",
    )

    device_path = runtime_dir / "device-manager" / "ready.json"
    device = _load_json_object(device_path, label="device-manager ready record")
    if device.get("site_id") != site_id or device.get("router_endpoint") != endpoint:
        raise SiteCheckError("device-manager ready record does not match site config")
    _expect_equal_sequence(
        device,
        key="services",
        expected=(device_key.list.uid, device_key.get.uid),
        label="device-manager ready record",
    )
    if device.get("state_uid") != device_key.state_uid:
        raise SiteCheckError("device-manager ready record has the wrong state_uid")

    task_path = runtime_dir / "task-control" / "ready.json"
    task = _load_json_object(task_path, label="task-control ready record")
    if task.get("router_endpoint") != endpoint:
        raise SiteCheckError("task-control ready record does not match site config")
    _expect_equal_sequence(
        task,
        key="services",
        expected=(
            task_key.submit.uid,
            task_key.get.uid,
            task_key.list.uid,
            task_key.cancel.uid,
            task_key.list_types.uid,
        ),
        label="task-control ready record",
    )
    if task.get("state_uid") != task_key.state_uid:
        raise SiteCheckError("task-control ready record has the wrong state_uid")


def parse_supervisor_status(output: str) -> dict[str, str]:
    """Parse the fixed program-state rows printed by supervisorctl."""
    statuses: dict[str, str] = {}
    for line in output.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in EXPECTED_PROGRAMS:
            statuses[parts[0]] = parts[1]
    return statuses


def check_supervisor_running(
    *,
    supervisorctl: Path,
    supervisor_config: Path,
    runner: Any = subprocess.run,
) -> dict[str, str]:
    """Require all five managed programs to report RUNNING."""
    try:
        result = runner(
            [str(supervisorctl), "-c", str(supervisor_config), "status"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SiteCheckError(f"supervisorctl could not run: {exc}") from exc
    statuses = parse_supervisor_status(result.stdout)
    failures = [
        f"{program}={statuses.get(program, 'MISSING')}"
        for program in EXPECTED_PROGRAMS
        if statuses.get(program) != "RUNNING"
    ]
    if failures or result.returncode != 0:
        detail = ", ".join(failures) if failures else f"exit {result.returncode}"
        stderr = result.stderr.strip()
        if stderr:
            detail = f"{detail}; {stderr}"
        raise SiteCheckError(f"Supervisor programs are not ready: {detail}")
    return statuses


def read_supervisor_statuses(
    *,
    supervisorctl: Path,
    supervisor_config: Path,
    runner: Any = subprocess.run,
) -> tuple[dict[str, str], int, str]:
    """Return parsed program states, exit status, and bounded stderr."""
    try:
        result = runner(
            [str(supervisorctl), "-c", str(supervisor_config), "status"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SiteCheckError(f"supervisorctl could not run: {exc}") from exc
    return (
        parse_supervisor_status(result.stdout),
        int(result.returncode),
        result.stderr.strip()[:500],
    )


def inspect_supervisor_readiness(
    store: SiteControlStore,
    *,
    statuses: Mapping[str, str],
    exit_code: int,
    stderr: str = "",
) -> dict[str, str]:
    """Require all programs RUNNING; record a durable fault for exit or startup failure."""
    not_running = {
        program: statuses.get(program, "MISSING")
        for program in EXPECTED_PROGRAMS
        if statuses.get(program) != "RUNNING"
    }
    if not_running:
        ever_ready = store.read_ready() is not None
        candidates = [
            (program, not_running[program])
            for program in EXPECTED_PROGRAMS
            if program in not_running
        ]
        if not ever_ready:
            if not statuses and exit_code != 0:
                raise SiteCheckError(
                    f"site is still starting: supervisorctl unavailable (exit {exit_code})"
                )
            failed = [
                (program, status)
                for program, status in candidates
                if status not in {"BACKOFF", "STARTING", "STOPPED"}
            ]
            if not failed:
                rendered = ", ".join(f"{program}={status}" for program, status in candidates)
                raise SiteCheckError(f"site is still starting: {rendered}")
            program, status = failed[0]
        else:
            program, status = candidates[0]
        detail = f"status={status}; supervisorctl_exit={exit_code}"
        if stderr:
            detail = f"{detail}; stderr={stderr}"
        try:
            store.record_fault(
                program=program,
                reason="PROCESS_NOT_RUNNING",
                detail=detail,
            )
        except SiteControlError as exc:
            raise SiteCheckError(
                f"Supervisor program {program}={status}; fault marker not written: {exc}"
            ) from None
        except OSError as exc:
            raise SiteCheckError(
                f"Supervisor program {program}={status}; fault write failed: {exc}"
            ) from None
        raise SiteCheckError(
            f"site fault recorded: {program}={status} (supervisorctl exit {exit_code})"
        )
    if exit_code != 0:
        detail = f"supervisorctl exited {exit_code}"
        if stderr:
            detail = f"{detail}; {stderr}"
        raise SiteCheckError(f"Supervisor status failed despite RUNNING programs: {detail}")
    return {program: statuses.get(program, "RUNNING") for program in EXPECTED_PROGRAMS}


def _get_json(
    base_url: str,
    path: str,
    *,
    timeout: float = 2.0,
) -> dict[str, object]:
    url = f"{base_url.rstrip('/')}{path}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            status = response.status
            content_type = response.headers.get_content_type()
            body = response.read()
    except (OSError, urllib.error.URLError, TimeoutError) as exc:
        raise SiteCheckError(f"GET {path} failed: {exc}") from exc
    if status != 200:
        raise SiteCheckError(f"GET {path} returned HTTP {status}")
    if content_type != "application/json":
        raise SiteCheckError(f"GET {path} returned {content_type!r}, expected JSON")
    try:
        payload: object = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SiteCheckError(f"GET {path} returned invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise SiteCheckError(f"GET {path} must return one JSON object")
    return cast(dict[str, object], payload)


def check_read_only_http(base_url: str) -> int:
    """Verify static hosting and all read-only APIs, including partial failures."""
    try:
        with urllib.request.urlopen(f"{base_url.rstrip('/')}/", timeout=2.0) as response:
            status = response.status
            content_type = response.headers.get_content_type()
            body = response.read()
    except (OSError, urllib.error.URLError, TimeoutError) as exc:
        raise SiteCheckError(f"GET / failed: {exc}") from exc
    if status != 200 or content_type != "text/html" or b"<html" not in body.lower():
        raise SiteCheckError("GET / did not return the built HTML workbench")

    frames = _get_json(base_url, "/api/v1/frames")
    if (
        not isinstance(frames.get("default_frame"), str)
        or not frames["default_frame"].strip()
        or not isinstance(frames.get("transforms"), list)
    ):
        raise SiteCheckError("GET /api/v1/frames returned an invalid frame graph")

    task_types = _get_json(base_url, "/api/v1/task-types")
    raw_types = task_types.get("types")
    if not isinstance(raw_types, list):
        raise SiteCheckError("GET /api/v1/task-types did not return a types list")
    names = sorted(
        item.get("task_type")
        for item in raw_types
        if isinstance(item, Mapping) and isinstance(item.get("task_type"), str)
    )
    if names != ["move_to"]:
        raise SiteCheckError(f"GET /api/v1/task-types returned {names!r}, expected ['move_to']")

    tasks = _get_json(base_url, "/api/v1/tasks")
    if not isinstance(tasks.get("tasks"), list):
        raise SiteCheckError("GET /api/v1/tasks did not return a tasks list")

    devices = _get_json(base_url, "/api/v1/devices")
    raw_devices = devices.get("devices")
    if not isinstance(raw_devices, list):
        raise SiteCheckError("GET /api/v1/devices did not return a devices list")
    for index, raw_device in enumerate(raw_devices):
        if not isinstance(raw_device, Mapping):
            raise SiteCheckError(f"device[{index}] is not an object")
        device_id = raw_device.get("device_id")
        label = (
            device_id if isinstance(device_id, str) and device_id.strip() else f"device[{index}]"
        )
        if raw_device.get("state_error") is not None:
            raise SiteCheckError(f"{label} state read failed: {raw_device['state_error']!r}")
        if raw_device.get("resource_error") is not None:
            raise SiteCheckError(f"{label} resource read failed: {raw_device['resource_error']!r}")
        resource = raw_device.get("resource")
        if not isinstance(resource, Mapping) or resource.get("status") not in {
            "FREE",
            "OCCUPIED",
        }:
            raise SiteCheckError(f"{label} resource status is not authoritative")
    return len(raw_devices)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse container-local checks."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
    parser.add_argument("--secrets-dir", type=Path, default=DEFAULT_SECRETS_DIR)
    parser.add_argument("--runtime-dir", type=Path, default=DEFAULT_RUNTIME_DIR)
    parser.add_argument("--supervisor-config", type=Path, default=DEFAULT_SUPERVISOR_CONFIG)
    parser.add_argument("--supervisorctl", type=Path, default=DEFAULT_SUPERVISORCTL)
    parser.add_argument("--gateway-url", default=DEFAULT_GATEWAY_URL)
    parser.add_argument("--ready-ttl-s", type=float, default=DEFAULT_READY_TTL_S)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Run preflight or complete read-only readiness checks."""
    args = parse_args(argv)
    try:
        if not math.isfinite(args.ready_ttl_s) or args.ready_ttl_s <= 0.0:
            raise SiteCheckError("--ready-ttl-s must be a positive finite number")
        check_secrets(args.secrets_dir)
        check_supervisor_config(args.supervisor_config)
        check_control_directory(args.runtime_dir)
        site_id, endpoint = check_site_configs(args.config_dir)
        if args.preflight:
            print("site preflight passed")
            return 0
        store = SiteControlStore(args.runtime_dir)
        try:
            snapshot = store.snapshot(
                expected_site_id=site_id,
                expected_router_endpoint=endpoint,
            )
        except SiteControlError as exc:
            raise SiteCheckError(f"site control markers are invalid: {exc}") from None
        if snapshot.state is SiteState.FAULT:
            fault = store.read_fault()
            detail = (
                f"{fault.get('program', 'unknown')}: {fault.get('reason', 'FAULT')}"
                if fault is not None
                else snapshot.reason
            )
            raise SiteCheckError(f"site fault already recorded: {detail}")
        if snapshot.state is SiteState.DRAINING:
            raise SiteCheckError("site is draining; readiness cannot be renewed")

        statuses, exit_code, stderr = read_supervisor_statuses(
            supervisorctl=args.supervisorctl,
            supervisor_config=args.supervisor_config,
        )
        inspect_supervisor_readiness(
            store,
            statuses=statuses,
            exit_code=exit_code,
            stderr=stderr,
        )
        check_ready_files(args.runtime_dir, site_id=site_id, endpoint=endpoint)
        device_count = check_read_only_http(args.gateway_url)
        ready = store.write_ready(
            site_id=site_id,
            router_endpoint=endpoint,
            ttl_s=args.ready_ttl_s,
            programs=EXPECTED_PROGRAMS,
        )
        if ready is None:
            raise SiteCheckError("site admission closed while readiness checks were running")
        print(f"site ready: {len(EXPECTED_PROGRAMS)} processes, {device_count} devices")
    except SiteCheckError as exc:
        print(f"site check failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"site check failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
