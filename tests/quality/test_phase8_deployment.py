"""Static and failure-path checks for the Phase 8 Mock site deployment."""

from __future__ import annotations

import configparser
import contextlib
import importlib.util
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import zipfile
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import yaml

from command_platform.devices.v1.bindings import (
    DEVICE_CATALOG_SERVICE_BINDINGS as dev,
)
from command_platform.resources.v1.bindings import (
    RESOURCE_SERVICE_BINDINGS as res,
)
from command_platform.tasks.v1.bindings import (
    TASK_CONTROL_SERVICE_BINDINGS as tasks,
)
from command_platform_runtime import SiteControlStore, SiteState
from command_platform_sdk import action_endpoints
from device_manager import load_device_manager_process_config
from resource_manager import load_resource_manager_config
from task_control import load_task_control_config
from tests.support.tls_router import generate_tls_material
from web_gateway import load_gateway_config

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy" / "mock"
CONFIG_DIR = DEPLOY / "config"


def _check_site_module() -> Any:
    module_name = "phase8_check_site"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(
        module_name,
        DEPLOY / "bin" / "check_site.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _installed_package_checker() -> Any:
    module_name = "phase8_installed_packages"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(
        module_name,
        DEPLOY / "bin" / "check_installed_packages.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _write_metadata_wheel(
    directory: Path,
    *,
    name: str,
    version: str,
    entry_points: tuple[tuple[str, str, str], ...] = (),
) -> Path:
    normalized = name.replace("-", "_")
    dist_info = f"{normalized}-{version}.dist-info"
    path = directory / f"{normalized}-{version}-py3-none-any.whl"
    grouped: dict[str, list[str]] = {}
    for group, entry_name, value in entry_points:
        grouped.setdefault(group, []).append(f"{entry_name} = {value}")
    entry_text = "\n\n".join(
        section + "\n" + "\n".join(entries)
        for section, entries in (
            (f"[{group}]", values) for group, values in sorted(grouped.items())
        )
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            f"{dist_info}/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        )
        if entry_text:
            archive.writestr(f"{dist_info}/entry_points.txt", entry_text + "\n")
    return path


def _expected_access_control() -> dict[str, object]:
    roles = ("gateway", "task-control", "device-manager", "resource-manager")
    rules: list[dict[str, object]] = []
    policy_rules: dict[str, list[str]] = {role: [] for role in roles}

    def allow(
        rule_id: str,
        subjects: tuple[str, ...],
        flows: tuple[str, ...],
        messages: tuple[str, ...],
        uids: tuple[str, ...],
    ) -> None:
        rules.append(
            {
                "id": rule_id,
                "permission": "allow",
                "flows": list(flows),
                "messages": list(messages),
                "key_exprs": list(uids),
            }
        )
        for subject in subjects:
            policy_rules[subject].append(rule_id)

    def allow_service(
        prefix: str,
        uid: str,
        server: str,
        clients: tuple[str, ...],
    ) -> None:
        allow(f"{prefix}_query_in", clients, ("ingress",), ("query",), (uid,))
        allow(f"{prefix}_declare_in", (server,), ("ingress",), ("declare_queryable",), (uid,))
        allow(f"{prefix}_declare_out", clients, ("egress",), ("declare_queryable",), (uid,))
        allow(f"{prefix}_query_out", (server,), ("egress",), ("query",), (uid,))
        allow(f"{prefix}_reply_in", (server,), ("ingress",), ("reply",), (uid,))
        allow(f"{prefix}_reply_out", clients, ("egress",), ("reply",), (uid,))

    def allow_live(
        prefix: str,
        uid: str,
        publisher: str,
        subscribers: tuple[str, ...],
    ) -> None:
        allow(f"{prefix}_sub_in", subscribers, ("ingress",), ("declare_subscriber",), (uid,))
        allow(f"{prefix}_sub_out", (publisher,), ("egress",), ("declare_subscriber",), (uid,))
        allow(f"{prefix}_put_in", (publisher,), ("ingress",), ("put",), (uid,))
        allow(f"{prefix}_put_out", subscribers, ("egress",), ("put",), (uid,))

    allow_service("res_acquire", res.acquire.uid, "resource-manager", ("device-manager",))
    allow_service("res_release", res.release.uid, "resource-manager", ("device-manager",))
    allow_service("res_withdraw", res.withdraw.uid, "resource-manager", ("device-manager",))
    allow_service("res_get", res.get.uid, "resource-manager", ("gateway", "device-manager"))
    allow_service("res_get_claim", res.get_claim.uid, "resource-manager", ("device-manager",))
    allow_service("dev_list", dev.list.uid, "device-manager", ("gateway",))
    allow_service("dev_get", dev.get.uid, "device-manager", ("gateway",))
    allow_service("task_submit", tasks.submit.uid, "task-control", ("gateway",))
    allow_service("task_get", tasks.get.uid, "task-control", ("gateway",))
    allow_service("task_list", tasks.list.uid, "task-control", ("gateway",))
    allow_service("task_cancel", tasks.cancel.uid, "task-control", ("gateway",))
    allow_service("task_list_types", tasks.list_types.uid, "task-control", ("gateway",))
    nav = action_endpoints("navigation/navigate")
    allow_service("action_submit", nav.submit, "device-manager", ("task-control",))
    allow_service("action_cancel", nav.cancel, "device-manager", ("task-control",))
    allow_service("action_get_result", nav.get_result, "device-manager", ("task-control",))
    allow_live("device_state", dev.state_uid, "device-manager", ("gateway",))
    allow_live("task_state", tasks.state_uid, "task-control", ("gateway",))
    allow_live("action_feedback", nav.feedback, "device-manager", ("task-control",))
    allow_live("action_status", nav.status, "device-manager", ("task-control",))
    return {
        "enabled": True,
        "default_permission": "deny",
        "rules": rules,
        "subjects": [{"id": role, "cert_common_names": [role]} for role in roles],
        "policies": [
            {
                "id": f"policy_{role}",
                "subjects": [role],
                "rules": policy_rules[role],
            }
            for role in roles
        ],
    }


def _prepare_config_copy(tmp_path: Path) -> Path:
    config = tmp_path / "config"
    shutil.copytree(CONFIG_DIR, config)
    shutil.copy2(ROOT / "configs" / "frames.yaml", config / "frames.yaml")
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<!doctype html><html></html>\n", encoding="utf-8")
    gateway_path = config / "gateway.yaml"
    gateway = yaml.safe_load(gateway_path.read_text(encoding="utf-8"))
    gateway["static_dir"] = str(web)
    gateway_path.write_text(yaml.safe_dump(gateway, sort_keys=False), encoding="utf-8")
    return config


def test_router_config_uses_mtls_and_exact_production_role_acl() -> None:
    """The checked-in Router ACL contains every required edge and no test grants."""
    router = json.loads((CONFIG_DIR / "router.json5").read_text(encoding="utf-8"))
    assert router["mode"] == "router"
    assert router["listen"]["endpoints"] == ["tls/127.0.0.1:7447"]
    tls = router["transport"]["link"]["tls"]
    assert router["transport"]["link"]["protocols"] == ["tls"]
    assert tls["enable_mtls"] is True
    assert tls["root_ca_certificate"] == "/run/site-secrets/ca.pem"
    assert tls["listen_certificate"] == "/run/site-secrets/router/server.pem"
    assert tls["listen_private_key"] == "/run/site-secrets/router/server.key"
    assert router["access_control"] == _expected_access_control()
    serialized = json.dumps(router)
    assert "test/" not in serialized
    assert "restricted" not in serialized


def test_site_templates_load_with_three_devices_and_role_tls(tmp_path: Path) -> None:
    """Deployment templates parse as one site and one Router with three Mock devices."""
    config = _prepare_config_copy(tmp_path)
    resource = load_resource_manager_config(config / "resource-manager.yaml")
    device = load_device_manager_process_config(config / "device-manager.yaml")
    task = load_task_control_config(config / "task-control.yaml")
    gateway = load_gateway_config(config / "gateway.yaml")
    assert {resource.site_id, device.site_id, gateway.site_id} == {"phase8-site"}
    assert {
        resource.router_endpoint,
        device.router_endpoint,
        task.router_endpoint,
        gateway.router_endpoint,
    } == {"tls/127.0.0.1:7447"}

    adapter = next(item for item in device.manager.adapters if item.name == "site")
    raw_devices = adapter.settings["devices"]
    assert isinstance(raw_devices, list)
    devices = [cast(dict[str, object], item) for item in cast(list[object], raw_devices)]
    assert [item["device_id"] for item in devices] == ["ROBOT-001", "UAV-001", "DOG-001"]
    by_id = {cast(str, item["device_id"]): item for item in devices}
    assert by_id["ROBOT-001"]["supported_actions"] == ["navigation/navigate"]
    assert by_id["UAV-001"]["supported_actions"] == ["navigation/navigate"]
    assert by_id["DOG-001"]["supported_actions"] == []
    assert by_id["DOG-001"]["supported_services"] == []
    assert by_id["DOG-001"]["supported_events"] == []

    check_site = _check_site_module()
    check_site.check_supervisor_config(DEPLOY / "supervisord.conf")
    assert check_site.check_site_configs(config) == ("phase8-site", "tls/127.0.0.1:7447")


def test_supervisor_compose_and_image_enforce_role_policy() -> None:
    """Five role users, no restart, loopback publishing, and read-only mounts agree."""
    supervisor = configparser.ConfigParser(interpolation=None)
    supervisor.read(DEPLOY / "supervisord.conf", encoding="utf-8")
    programs = [section for section in supervisor.sections() if section.startswith("program:")]
    assert set(programs) == {
        "program:zenoh-router",
        "program:resource-manager",
        "program:device-manager",
        "program:task-control",
        "program:web-gateway",
    }
    expected_users = {
        "program:zenoh-router": "router",
        "program:resource-manager": "resource-manager",
        "program:device-manager": "device-manager",
        "program:task-control": "task-control",
        "program:web-gateway": "web-gateway",
    }
    expected_tls_roles = {
        "program:resource-manager": "resource-manager",
        "program:device-manager": "device-manager",
        "program:task-control": "task-control",
        "program:web-gateway": "gateway",
    }
    expected_metrics_ports = {
        "program:resource-manager": "9102",
        "program:device-manager": "9103",
        "program:task-control": "9104",
        "program:web-gateway": "9105",
    }
    for section in programs:
        values = supervisor[section]
        assert values["autostart"] == "true"
        assert values["autorestart"] == "false"
        assert values["startretries"] == "0"
        assert values["user"] == expected_users[section]
        assert "/etc/command-platform/site/" in values["command"]
        if section != "program:zenoh-router":
            assert 'ZENOH_CONFIG="/etc/command-platform/site/' in values["environment"]
            tls_role = expected_tls_roles[section]
            assert "--tls-ca /run/site-secrets/ca.pem" in values["command"]
            assert f"--tls-cert /run/site-secrets/{tls_role}/client.pem" in values["command"]
            assert f"--tls-key /run/site-secrets/{tls_role}/client.key" in values["command"]
            assert "--control-dir /run/command-platform" in values["command"]
            assert f"--metrics-port {expected_metrics_ports[section]}" in values["command"]
        if section in {
            "program:resource-manager",
            "program:device-manager",
            "program:task-control",
        }:
            assert "--ready-file /run/command-platform/" in values["command"]

    compose = yaml.safe_load((DEPLOY / "compose.yaml").read_text(encoding="utf-8"))
    assert set(compose["services"]) == {"command-platform"}
    service = compose["services"]["command-platform"]
    assert service["image"] == "${PLATFORM_IMAGE:?set PLATFORM_IMAGE}"
    assert service["platform"] == "linux/amd64"
    assert service["restart"] == "no"
    assert service["read_only"] is True
    assert service["ports"] == ["${WEB_BIND_IP:-127.0.0.1}:${WEB_PORT:-8080}:8080"]
    assert service["healthcheck"]["test"] == ["CMD", "/opt/platform/bin/check-site"]
    assert len(service["volumes"]) == 2
    assert all(item["read_only"] is True for item in service["volumes"])
    assert all(item["bind"]["create_host_path"] is False for item in service["volumes"])
    assert any(item["target"] == "/etc/command-platform/site" for item in service["volumes"])
    assert any(
        item.startswith("/run/command-platform/resource-manager:") for item in service["tmpfs"]
    )
    assert any(item.startswith("/run/command-platform/site:") for item in service["tmpfs"])
    assert not any(item.startswith("/run/command-platform:") for item in service["tmpfs"])

    env_example = (DEPLOY / ".env.example").read_text(encoding="utf-8")
    assert "WEB_BIND_IP=127.0.0.1" in env_example
    assert "SITE_CONFIG_DIR=./config" in env_example
    assert "SITE_SECRETS_DIR=/absolute/path/to/site-secrets" in env_example

    dockerfile = (DEPLOY / "Dockerfile").read_text(encoding="utf-8")
    users = {
        group: int(uid)
        for uid, group in re.findall(
            r"--uid\s+(\d+)\s+--gid\s+([a-z-]+)",
            dockerfile,
        )
    }
    assert users == {
        "router": 10001,
        "resource-manager": 10002,
        "device-manager": 10003,
        "task-control": 10004,
        "web-gateway": 10005,
    }
    assert 'ENTRYPOINT ["/opt/platform/bin/site-entrypoint"]' in dockerfile
    assert "/opt/platform/bin/stop-site" in dockerfile
    assert "/run/command-platform/site" in dockerfile
    assert "/opt/platform/venv/bin/pip check" in dockerfile
    assert "/opt/platform/bin/check_installed_packages.py /tmp/wheels/*.whl" in dockerfile
    assert "COPY . " not in dockerfile


def test_image_package_checker_matches_selected_wheels_and_rejects_drift(
    tmp_path: Path,
) -> None:
    """The image check requires exact workspace closure and plugin entry points."""
    checker = _installed_package_checker()
    entries = (
        (
            "command_platform.tasks",
            "move_to",
            "builtin_tasks.move_to:MoveToTask",
        ),
    )
    root_wheel = _write_metadata_wheel(
        tmp_path,
        name="command-platform-builtin-tasks",
        version="0.1.0",
        entry_points=entries,
    )
    dependency_wheel = _write_metadata_wheel(
        tmp_path,
        name="command-platform-sdk",
        version="0.1.0",
    )
    root = checker.InstalledDistribution(
        name="command-platform-builtin-tasks",
        version="0.1.0",
        plugin_entry_points=entries,
    )
    dependency = checker.InstalledDistribution(
        name="command-platform-sdk",
        version="0.1.0",
        plugin_entry_points=(),
    )
    external = checker.InstalledDistribution(
        name="eclipse-zenoh",
        version="1.10.2",
        plugin_entry_points=(),
    )

    assert (
        checker.validate_installed_packages(
            [root_wheel, dependency_wheel],
            [root, dependency, external],
        )
        == 2
    )

    with pytest.raises(checker.InstalledPackageError, match=r"extra=.*example"):
        checker.validate_installed_packages(
            [root_wheel, dependency_wheel],
            [
                root,
                dependency,
                checker.InstalledDistribution(
                    name="command-platform-example-contracts",
                    version="0.1.0",
                    plugin_entry_points=(),
                ),
            ],
        )

    without_entry_point = checker.InstalledDistribution(
        name="command-platform-builtin-tasks",
        version="0.1.0",
        plugin_entry_points=(),
    )
    with pytest.raises(checker.InstalledPackageError, match="entry points"):
        checker.validate_installed_packages(
            [root_wheel, dependency_wheel],
            [without_entry_point, dependency],
        )

    forbidden_wheel = _write_metadata_wheel(
        tmp_path,
        name="command-platform-example-contracts",
        version="0.1.0",
    )
    with pytest.raises(checker.InstalledPackageError, match="forbidden development wheel"):
        checker.validate_installed_packages([forbidden_wheel], [external])


def test_wait_for_port_execs_after_tcp_and_mtls_readiness(tmp_path: Path) -> None:
    """The readiness helper supports plain TCP and role-certificate mTLS probes."""
    helper = DEPLOY / "bin" / "wait_for_port.py"
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = int(listener.getsockname()[1])
    accepted: list[BaseException] = []

    def accept_tcp() -> None:
        try:
            connection, _address = listener.accept()
            connection.close()
        except BaseException as exc:
            accepted.append(exc)

    thread = threading.Thread(target=accept_tcp, daemon=True)
    thread.start()
    try:
        result = subprocess.run(
            [
                sys.executable,
                str(helper),
                "127.0.0.1",
                str(port),
                "2",
                sys.executable,
                "-c",
                "print('tcp-ready')",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,
        )
    finally:
        listener.close()
        thread.join(timeout=5.0)
    assert result.returncode == 0
    assert result.stdout.strip() == "tcp-ready"
    assert accepted == []

    material = generate_tls_material(tmp_path / "tls", client_roles=("gateway",))
    gateway_certificate, gateway_key = material.client_identities["gateway"]
    tls_listener = socket.socket()
    tls_listener.bind(("127.0.0.1", 0))
    tls_listener.listen(1)
    tls_port = int(tls_listener.getsockname()[1])
    server_errors: list[BaseException] = []
    handshakes: list[bool] = []
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(
        certfile=str(material.server_certificate),
        keyfile=str(material.server_private_key),
    )
    context.load_verify_locations(cafile=str(material.ca_certificate))
    context.verify_mode = ssl.CERT_REQUIRED

    def accept_tls() -> None:
        try:
            connection, _address = tls_listener.accept()
            with context.wrap_socket(connection, server_side=True) as secure:
                handshakes.append(True)
                with contextlib.suppress(OSError):
                    secure.recv(1)
        except BaseException as exc:
            server_errors.append(exc)

    tls_thread = threading.Thread(target=accept_tls, daemon=True)
    tls_thread.start()
    try:
        tls_result = subprocess.run(
            [
                sys.executable,
                str(helper),
                "--tls-ca",
                str(material.ca_certificate),
                "--tls-cert",
                str(gateway_certificate),
                "--tls-key",
                str(gateway_key),
                "127.0.0.1",
                str(tls_port),
                "2",
                sys.executable,
                "-c",
                "print('mtls-ready')",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,
        )
    finally:
        tls_listener.close()
        tls_thread.join(timeout=5.0)
    assert tls_result.returncode == 0
    assert tls_result.stdout.strip() == "mtls-ready"
    assert handshakes == [True]
    assert server_errors == []

    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        unused_port = int(unused.getsockname()[1])
    timeout_result = subprocess.run(
        [
            sys.executable,
            str(helper),
            "127.0.0.1",
            str(unused_port),
            "0",
            sys.executable,
            "-c",
            "print('unexpected')",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=5.0,
    )
    assert timeout_result.returncode == 1
    assert "was not ready" in timeout_result.stderr


def test_deployment_tree_has_no_private_key_or_certificate_material() -> None:
    """Deployment templates never embed private keys or generated certificates."""
    forbidden_markers = (
        "BEGIN PRIVATE KEY",
        "BEGIN RSA PRIVATE KEY",
        "BEGIN EC PRIVATE KEY",
        "BEGIN CERTIFICATE",
    )
    for path in DEPLOY.rglob("*"):
        if not path.is_file():
            continue
        assert path.suffix not in {".pem", ".key"}
        content = path.read_text(encoding="utf-8", errors="ignore")
        assert not any(marker in content for marker in forbidden_markers), path


def test_check_site_secret_and_supervisor_failure_paths(tmp_path: Path) -> None:
    """Permission and process checks reject concrete missing or unsafe states."""
    check_site = _check_site_module()
    secret = tmp_path / "role.key"
    secret.write_text("placeholder", encoding="utf-8")
    secret.chmod(0o400)
    check_site.validate_secret_file(
        label="role.key",
        path=secret,
        expected_uid=os.geteuid(),
        expected_mode=0o400,
    )
    with pytest.raises(check_site.SiteCheckError, match="owner UID"):
        check_site.validate_secret_file(
            label="role.key",
            path=secret,
            expected_uid=os.geteuid() + 1,
            expected_mode=0o400,
        )
    secret.chmod(0o600)
    with pytest.raises(check_site.SiteCheckError, match="mode"):
        check_site.validate_secret_file(
            label="role.key",
            path=secret,
            expected_uid=os.geteuid(),
            expected_mode=0o400,
        )
    link = tmp_path / "linked.key"
    link.symlink_to(secret)
    with pytest.raises(check_site.SiteCheckError, match="regular file"):
        check_site.validate_secret_file(
            label="linked.key",
            path=link,
            expected_uid=os.geteuid(),
            expected_mode=0o400,
        )

    running = "\n".join(
        f"{name} RUNNING pid 1, uptime 0:00:01"
        for name in (
            "zenoh-router",
            "resource-manager",
            "device-manager",
            "task-control",
            "web-gateway",
        )
    )
    assert check_site.parse_supervisor_status(running) == {
        "zenoh-router": "RUNNING",
        "resource-manager": "RUNNING",
        "device-manager": "RUNNING",
        "task-control": "RUNNING",
        "web-gateway": "RUNNING",
    }

    def fake_runner(*_args: object, **_kwargs: object) -> Any:
        return SimpleNamespace(returncode=0, stdout=running, stderr="")

    statuses = check_site.check_supervisor_running(
        supervisorctl=Path("/usr/bin/supervisorctl"),
        supervisor_config=DEPLOY / "supervisord.conf",
        runner=fake_runner,
    )
    assert set(statuses) == set(check_site.EXPECTED_PROGRAMS)

    failed_output = running.replace("device-manager RUNNING", "device-manager FATAL")

    def failing_runner(*_args: object, **_kwargs: object) -> Any:
        return SimpleNamespace(returncode=0, stdout=failed_output, stderr="")

    with pytest.raises(check_site.SiteCheckError, match="device-manager=FATAL"):
        check_site.check_supervisor_running(
            supervisorctl=Path("/usr/bin/supervisorctl"),
            supervisor_config=DEPLOY / "supervisord.conf",
            runner=failing_runner,
        )

    broken_supervisor = tmp_path / "supervisord.conf"
    broken_supervisor.write_text(
        (DEPLOY / "supervisord.conf")
        .read_text(encoding="utf-8")
        .replace(
            "serverurl=unix:///run/command-platform/supervisor/supervisor.sock",
            "serverurl=unix:///run/command-platform/supervisor.sock",
        ),
        encoding="utf-8",
    )
    with pytest.raises(check_site.SiteCheckError, match="serverurl"):
        check_site.check_supervisor_config(broken_supervisor)


def test_check_site_control_markers_keep_first_fault_and_never_reenable_ready(
    tmp_path: Path,
) -> None:
    """Supervisor failure records one durable fault while startup waits do not fault."""
    check_site = _check_site_module()
    runtime = tmp_path / "runtime"
    site_dir = runtime / "site"
    site_dir.mkdir(parents=True)
    site_dir.chmod(0o775)
    with pytest.raises(check_site.SiteCheckError, match="mode"):
        check_site.check_control_directory(runtime)
    site_dir.chmod(0o755)
    check_site.check_control_directory(runtime)

    store = SiteControlStore(runtime)
    programs = tuple(check_site.EXPECTED_PROGRAMS)
    initial_statuses = {name: "STOPPED" for name in programs}
    with pytest.raises(check_site.SiteCheckError, match="still starting"):
        check_site.inspect_supervisor_readiness(
            store,
            statuses=initial_statuses,
            exit_code=3,
        )
    assert store.read_fault() is None

    assert (
        store.write_ready(
            site_id="phase8-site",
            router_endpoint="tls/127.0.0.1:7447",
            ttl_s=20.0,
            programs=programs,
            now=100.0,
        )
        is not None
    )
    running = {name: "RUNNING" for name in programs}
    assert (
        check_site.inspect_supervisor_readiness(
            store,
            statuses=running,
            exit_code=0,
        )
        == running
    )
    assert store.snapshot(now=101.0).state is SiteState.READY

    first_failure = {**running, "device-manager": "FATAL"}
    with pytest.raises(check_site.SiteCheckError, match="site fault recorded"):
        check_site.inspect_supervisor_readiness(
            store,
            statuses=first_failure,
            exit_code=3,
            stderr="exited",
        )
    fault = store.read_fault()
    assert fault is not None
    assert fault["program"] == "device-manager"
    assert fault["reason"] == "PROCESS_NOT_RUNNING"
    assert "status=FATAL" in cast(str, fault["detail"])

    second_failure = {**running, "resource-manager": "EXITED"}
    with pytest.raises(check_site.SiteCheckError, match="site fault recorded"):
        check_site.inspect_supervisor_readiness(
            store,
            statuses=second_failure,
            exit_code=3,
        )
    assert store.read_fault() == fault
    assert store.snapshot(now=102.0).state is SiteState.FAULT
    assert (
        store.write_ready(
            site_id="phase8-site",
            router_endpoint="tls/127.0.0.1:7447",
            ttl_s=20.0,
            programs=programs,
            now=103.0,
        )
        is None
    )


def test_check_site_startup_supervisor_socket_race_is_not_a_fault(tmp_path: Path) -> None:
    """An unavailable Supervisor socket is startup, not a process fault."""
    check_site = _check_site_module()
    runtime = tmp_path / "runtime"
    site_dir = runtime / "site"
    site_dir.mkdir(parents=True)
    site_dir.chmod(0o755)
    store = SiteControlStore(runtime)

    with pytest.raises(check_site.SiteCheckError, match="still starting"):
        check_site.inspect_supervisor_readiness(
            store,
            statuses={},
            exit_code=4,
        )
    assert store.read_fault() is None

    assert (
        store.write_ready(
            site_id="phase8-site",
            router_endpoint="tls/127.0.0.1:7447",
            ttl_s=20.0,
            programs=tuple(check_site.EXPECTED_PROGRAMS),
            now=100.0,
        )
        is not None
    )
    with pytest.raises(check_site.SiteCheckError, match="site fault recorded"):
        check_site.inspect_supervisor_readiness(
            store,
            statuses={},
            exit_code=4,
        )
    fault = store.read_fault()
    assert fault is not None
    assert fault["program"] == "zenoh-router"
    assert fault["reason"] == "PROCESS_NOT_RUNNING"
    assert "status=MISSING" in cast(str, fault["detail"])


def test_check_site_ready_records_detect_missing_registration(tmp_path: Path) -> None:
    """Ready files must describe the exact service and event endpoints."""
    check_site = _check_site_module()
    runtime = tmp_path / "runtime"
    for role in ("resource-manager", "device-manager", "task-control"):
        (runtime / role).mkdir(parents=True)
    (runtime / "resource-manager" / "ready.json").write_text(
        json.dumps(
            {
                "site_id": "phase8-site",
                "router_endpoint": "tls/127.0.0.1:7447",
                "services": [
                    res.acquire.uid,
                    res.release.uid,
                    res.withdraw.uid,
                    res.get.uid,
                    res.get_claim.uid,
                ],
            }
        ),
        encoding="utf-8",
    )
    (runtime / "device-manager" / "ready.json").write_text(
        json.dumps(
            {
                "site_id": "phase8-site",
                "router_endpoint": "tls/127.0.0.1:7447",
                "services": [dev.list.uid, dev.get.uid],
                "state_uid": dev.state_uid,
            }
        ),
        encoding="utf-8",
    )
    (runtime / "task-control" / "ready.json").write_text(
        json.dumps(
            {
                "router_endpoint": "tls/127.0.0.1:7447",
                "services": [
                    tasks.submit.uid,
                    tasks.get.uid,
                    tasks.list.uid,
                    tasks.cancel.uid,
                    tasks.list_types.uid,
                ],
                "state_uid": tasks.state_uid,
            }
        ),
        encoding="utf-8",
    )
    check_site.check_ready_files(
        runtime,
        site_id="phase8-site",
        endpoint="tls/127.0.0.1:7447",
    )
    (runtime / "task-control" / "ready.json").write_text(
        json.dumps(
            {
                "router_endpoint": "tls/127.0.0.1:7447",
                "services": [tasks.submit.uid],
                "state_uid": tasks.state_uid,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(check_site.SiteCheckError, match="services"):
        check_site.check_ready_files(
            runtime,
            site_id="phase8-site",
            endpoint="tls/127.0.0.1:7447",
        )


def _start_test_http(
    payloads: dict[str, tuple[str, bytes]],
) -> tuple[ThreadingHTTPServer, threading.Thread, Callable[[dict[str, tuple[str, bytes]]], None]]:
    class Handler(BaseHTTPRequestHandler):
        route_payloads = payloads

        def do_GET(self) -> None:
            content_type, body = self.route_payloads[self.path]
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            del format, args
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def replace_responses(new_payloads: dict[str, tuple[str, bytes]]) -> None:
        Handler.route_payloads = new_payloads

    return server, thread, replace_responses


def test_check_site_read_only_http_accepts_empty_and_rejects_partial_failure() -> None:
    """HTTP readiness checks must inspect resource/state errors, not only status."""
    check_site = _check_site_module()
    payloads: dict[str, tuple[str, bytes]] = {
        "/": ("text/html", b"<!doctype html><html><body></body></html>"),
        "/api/v1/frames": (
            "application/json",
            b'{"default_frame":"map1","transforms":[]}',
        ),
        "/api/v1/task-types": (
            "application/json",
            b'{"types":[{"task_type":"move_to"}]}',
        ),
        "/api/v1/tasks": ("application/json", b'{"tasks":[]}'),
        "/api/v1/devices": ("application/json", b'{"devices":[]}'),
    }
    server, thread, replace_responses = _start_test_http(payloads)
    base_url = f"http://127.0.0.1:{server.server_port}"
    try:
        assert check_site.check_read_only_http(base_url) == 0

        valid_device = {
            "device_id": "UAV-001",
            "state_error": None,
            "resource_error": None,
            "resource": {"status": "FREE"},
        }
        payloads["/api/v1/devices"] = (
            "application/json",
            json.dumps({"devices": [valid_device]}).encode("utf-8"),
        )
        replace_responses(payloads)
        assert check_site.check_read_only_http(base_url) == 1

        unknown_resource = {
            **valid_device,
            "resource": {"status": "UNKNOWN"},
        }
        payloads["/api/v1/devices"] = (
            "application/json",
            json.dumps({"devices": [unknown_resource]}).encode("utf-8"),
        )
        replace_responses(payloads)
        with pytest.raises(check_site.SiteCheckError, match="resource status"):
            check_site.check_read_only_http(base_url)

        failed_state = {
            **valid_device,
            "state_error": {"code": "TIMEOUT", "message": "state read failed"},
        }
        payloads["/api/v1/devices"] = (
            "application/json",
            json.dumps({"devices": [failed_state]}).encode("utf-8"),
        )
        replace_responses(payloads)
        with pytest.raises(check_site.SiteCheckError, match="state read failed"):
            check_site.check_read_only_http(base_url)

        payloads["/api/v1/task-types"] = (
            "application/json",
            b'{"types":[{"task_type":"move_to"},{"task_type":"unexpected"}]}',
        )
        replace_responses(payloads)
        with pytest.raises(check_site.SiteCheckError, match="task-types"):
            check_site.check_read_only_http(base_url)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


@pytest.mark.parametrize(
    ("file_name", "fragment"),
    [
        ("frames.yaml", "invalid"),
        ("zenoh-gateway.json5", "missing"),
        ("router.json5", "missing"),
    ],
)
def test_check_site_configs_identifies_missing_or_invalid_files(
    tmp_path: Path,
    file_name: str,
    fragment: str,
) -> None:
    """Preflight reports the concrete missing or invalid site configuration."""
    config = _prepare_config_copy(tmp_path)
    path = config / file_name
    if file_name == "frames.yaml":
        path.write_text(
            "default_frame: map1\ntransforms:\n  - parent: map1\n    child: map1\n",
            encoding="utf-8",
        )
    else:
        path.unlink()
    check_site = _check_site_module()
    with pytest.raises(check_site.SiteCheckError, match=fragment):
        check_site.check_site_configs(config)


def test_check_site_configs_rejects_plaintext_or_mismatched_site(tmp_path: Path) -> None:
    """Templates cannot silently fall back to plaintext or a different site."""
    config = _prepare_config_copy(tmp_path)
    resource_path = config / "resource-manager.yaml"
    resource = yaml.safe_load(resource_path.read_text(encoding="utf-8"))
    assert isinstance(resource, dict)
    resource["router"]["endpoint"] = "tcp/127.0.0.1:7447"
    resource_path.write_text(yaml.safe_dump(resource, sort_keys=False), encoding="utf-8")
    check_site = _check_site_module()
    with pytest.raises(check_site.SiteCheckError, match="do not match"):
        check_site.check_site_configs(config)

    for file_name in (
        "resource-manager.yaml",
        "device-manager.yaml",
        "task-control.yaml",
        "gateway.yaml",
    ):
        path = config / file_name
        mapping = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(mapping, dict)
        mapping["router"]["endpoint"] = "tcp/127.0.0.1:7447"
        path.write_text(yaml.safe_dump(mapping, sort_keys=False), encoding="utf-8")
    with pytest.raises(check_site.SiteCheckError, match="use tls"):
        check_site.check_site_configs(config)

    for file_name in (
        "resource-manager.yaml",
        "device-manager.yaml",
        "task-control.yaml",
        "gateway.yaml",
    ):
        path = config / file_name
        mapping = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(mapping, dict)
        mapping["router"]["endpoint"] = "tls/127.0.0.1:7447"
        path.write_text(yaml.safe_dump(mapping, sort_keys=False), encoding="utf-8")

    resource = yaml.safe_load(resource_path.read_text(encoding="utf-8"))
    assert isinstance(resource, dict)
    resource["site_id"] = "other-site"
    resource_path.write_text(yaml.safe_dump(resource, sort_keys=False), encoding="utf-8")
    with pytest.raises(check_site.SiteCheckError, match="site_id"):
        check_site.check_site_configs(config)
