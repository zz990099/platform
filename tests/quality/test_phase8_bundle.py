"""Offline bundle packaging, manifest, checksum, and host-script checks."""

from __future__ import annotations

import copy
import importlib.util
import json
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest
from scripts import package_mock

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy" / "mock"
HOST = DEPLOY / "host"
IMAGE_ID = "sha256:" + "a" * 64
IMAGE_REF = "command-platform-mock:0.1.0"


def _load_bundle_check() -> Any:
    name = "phase8_bundle_check_helper"
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(name, HOST / "_bundle_check.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _manifest_payload(bundle_root: Path) -> dict[str, object]:
    packages, plugins = package_mock.collect_workspace_metadata(ROOT)
    archive = bundle_root / "command-platform.tar"
    return {
        "schema_version": 1,
        "bundle_type": package_mock.BUNDLE_TYPE,
        "version": "0.1.0",
        "source_commit": "b" * 40,
        "platform": "linux/amd64",
        "image": {
            "archive": "command-platform.tar",
            "archive_sha256": package_mock.sha256_file(archive),
            "base_digest": "m.daocloud.io/docker.io/library/python@sha256:" + "c" * 64,
            "base_image": "m.daocloud.io/docker.io/library/python:3.12.13-slim-bookworm",
            "id": IMAGE_ID,
            "python_version": "Python 3.12.13",
            "reference": IMAGE_REF,
            "requirements_sha256": "d" * 64,
            "router_version": "zenohd v1.10.2",
            "supervisor_version": "4.2.5",
        },
        "sdk": {"name": "command-platform-sdk", "version": "0.1.0"},
        "packages": packages,
        "plugins": plugins,
        "configuration": package_mock.config_summary(
            bundle_root / "config",
            task_types=["move_to"],
        ),
        "target_host": {
            "architecture": "x86_64",
            "container_runtime": "Docker Engine with Compose v2",
            "distribution": "Ubuntu 22.04",
        },
        "tested_host_environments": [],
        "entrypoints": {
            "preflight": "bin/preflight",
            "status": "bin/status",
            "stop_site": "bin/stop-site",
        },
    }


def _write_bundle(root: Path) -> None:
    shutil.copy2(DEPLOY / "README.md", root / "README.md")
    shutil.copy2(DEPLOY / "compose.yaml", root / "compose.yaml")
    env_source = (DEPLOY / ".env.example").read_text(encoding="utf-8")
    (root / ".env.example").write_text(
        package_mock.render_env_example(env_source, image_ref=IMAGE_REF),
        encoding="utf-8",
    )
    shutil.copytree(DEPLOY / "config", root / "config")
    shutil.copy2(ROOT / "configs" / "frames.yaml", root / "config" / "frames.yaml")
    shutil.copytree(DEPLOY / "guide", root / "guide")
    shutil.copytree(
        HOST,
        root / "bin",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
    shutil.copytree(DEPLOY / "reports", root / "reports")
    (root / "command-platform.tar").write_bytes(b"fake-image-archive")
    package_mock.write_manifest(root, _manifest_payload(root))
    package_mock.write_checksums(root)


def test_workspace_metadata_env_rendering_and_version_validation() -> None:
    """Packaging reads package and plugin truth from workspace metadata."""
    packages, plugins = package_mock.collect_workspace_metadata(ROOT)
    assert len(packages) == 24
    assert packages["command-platform-sdk"] == "0.1.0"
    assert packages["command-platform-action-utils"] == "0.1.0"
    assert packages["command-platform-behavior-tree"] == "0.1.0"
    assert packages["command-platform-spatial"] == "0.1.0"
    assert packages["command-platform-builtin-task-contracts"] == "0.1.0"
    assert packages["command-platform-common-contracts"] == "0.1.0"
    assert packages["command-platform-device-bt-nodes"] == "0.1.0"
    assert packages["command-platform-device-contracts"] == "0.1.0"
    assert packages["command-platform-example-contracts"] == "0.1.0"
    assert packages["command-platform-inspection-contracts"] == "0.1.0"
    assert packages["command-platform-inspection-server"] == "0.1.0"
    assert packages["command-platform-resource-contracts"] == "0.1.0"
    assert packages["command-platform-resource-bt-nodes"] == "0.1.0"
    assert packages["command-platform-task-contracts"] == "0.1.0"
    assert packages["command-platform-web-gateway-contracts"] == "0.1.0"
    assert {entry["name"] for entry in plugins["resources"]} == {
        "mock_discovery",
        "mock_transport",
    }
    assert plugins["adapters"] == [
        {
            "name": "mock",
            "package": "command-platform-mock-adapter",
            "target": "mock_adapter.adapter:MockAdapter",
        }
    ]
    assert plugins["tasks"] == [
        {
            "name": "move_to",
            "package": "command-platform-builtin-tasks",
            "target": "builtin_tasks.move_to:MoveToTask",
        }
    ]

    rendered = package_mock.render_env_example(
        (DEPLOY / ".env.example").read_text(encoding="utf-8"),
        image_ref="command-platform-mock:2.4.6",
    )
    lines = rendered.splitlines()
    assert "PLATFORM_IMAGE=command-platform-mock:2.4.6" in lines
    assert "COMPOSE_PROJECT_NAME=command-platform" in lines
    assert "WEB_BIND_IP=127.0.0.1" in lines

    assert package_mock.validate_version("0.1.0") == "0.1.0"
    assert package_mock.validate_version("1.2.3-rc.1") == "1.2.3-rc.1"
    for invalid in ("", "latest", "1.2", "1.2.3+build", "1.2.3/next"):
        with pytest.raises(package_mock.PackagingError, match="version"):
            package_mock.validate_version(invalid)


def test_bundle_validator_accepts_complete_inventory_and_rejects_tampering(
    tmp_path: Path,
) -> None:
    """Bundle checks require exact checksums, inventory, and non-secret content."""
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    _write_bundle(bundle)
    manifest = package_mock.validate_bundle(bundle, expected_image_id=IMAGE_ID)
    assert manifest["version"] == "0.1.0"

    readme = bundle / "README.md"
    original_readme = readme.read_bytes()
    readme.write_bytes(original_readme + b"tampered\n")
    with pytest.raises(package_mock.PackagingError, match="SHA256SUMS mismatch"):
        package_mock.validate_bundle(bundle)
    readme.write_bytes(original_readme)

    (bundle / "extra.txt").write_text("unlisted\n", encoding="utf-8")
    with pytest.raises(package_mock.PackagingError, match="does not cover exactly"):
        package_mock.validate_bundle(bundle)
    (bundle / "extra.txt").unlink()

    (bundle / "operator.key").write_text("placeholder", encoding="utf-8")
    with pytest.raises(package_mock.PackagingError, match="forbidden file type"):
        package_mock.validate_bundle(bundle)
    (bundle / "operator.key").unlink()

    readme.write_bytes(original_readme + b"-----BEGIN PRIVATE KEY-----\n")
    with pytest.raises(package_mock.PackagingError, match="credential marker"):
        package_mock.validate_bundle(bundle)
    readme.write_bytes(original_readme)

    archive = bundle / "command-platform.tar"
    original_archive = archive.read_bytes()
    archive.write_bytes(original_archive + b"changed")
    with pytest.raises(package_mock.PackagingError, match=r"command-platform\.tar SHA-256"):
        package_mock.validate_bundle(bundle)


def test_manifest_validator_rejects_identity_and_platform_drift(tmp_path: Path) -> None:
    """Manifest identity fields cannot drift from the candidate image or config."""
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    _write_bundle(bundle)
    payload = cast(
        dict[str, object],
        json.loads((bundle / "manifest.json").read_text(encoding="utf-8")),
    )
    package_mock.validate_manifest(
        payload,
        bundle_root=bundle,
        expected_image_id=IMAGE_ID,
    )

    wrong_platform = copy.deepcopy(payload)
    wrong_platform["platform"] = "linux/arm64"
    with pytest.raises(package_mock.PackagingError, match="platform"):
        package_mock.validate_manifest(wrong_platform, bundle_root=bundle)

    with pytest.raises(package_mock.PackagingError, match="image id"):
        package_mock.validate_manifest(
            payload,
            bundle_root=bundle,
            expected_image_id="sha256:" + "e" * 64,
        )

    wrong_image = copy.deepcopy(payload)
    image = cast(dict[str, object], wrong_image["image"])
    image["reference"] = "command-platform-mock:latest"
    with pytest.raises(package_mock.PackagingError, match="image reference"):
        package_mock.validate_manifest(wrong_image, bundle_root=bundle)

    wrong_config = copy.deepcopy(payload)
    configuration = cast(dict[str, object], wrong_config["configuration"])
    hashes = cast(dict[str, object], configuration["template_sha256"])
    hashes["frames.yaml"] = "0" * 64
    with pytest.raises(package_mock.PackagingError, match="template hash"):
        package_mock.validate_manifest(wrong_config, bundle_root=bundle)


def test_bundle_check_helper_validates_env_manifest_and_host_port(tmp_path: Path) -> None:
    """The in-image preflight helper rejects unsafe env and occupied ports."""
    helper = _load_bundle_check()
    env_path = tmp_path / ".env"
    env_path.write_text(
        "\n".join(
            [
                "COMPOSE_PROJECT_NAME=command-platform",
                f"PLATFORM_IMAGE={IMAGE_REF}",
                "WEB_BIND_IP=127.0.0.1",
                "WEB_PORT=8080",
                "SITE_CONFIG_DIR=./config",
                "SITE_SECRETS_DIR=/tmp/site-secrets",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    values = helper.parse_env_file(env_path)
    assert values["PLATFORM_IMAGE"] == IMAGE_REF
    assert helper.validate_environment(values) == ("127.0.0.1", 8080)

    missing = env_path.read_text(encoding="utf-8").replace("WEB_PORT=8080\n", "")
    env_path.write_text(missing, encoding="utf-8")
    with pytest.raises(helper.BundleCheckError, match="WEB_PORT"):
        helper.parse_env_file(env_path)

    with pytest.raises(helper.BundleCheckError, match="wildcard"):
        helper.validate_environment({**values, "WEB_BIND_IP": "0.0.0.0"})
    with pytest.raises(helper.BundleCheckError, match="WEB_PORT"):
        helper.validate_environment({**values, "WEB_PORT": "0"})
    with pytest.raises(helper.BundleCheckError, match="COMPOSE_PROJECT_NAME"):
        helper.validate_environment({**values, "COMPOSE_PROJECT_NAME": "Bad Name"})
    with pytest.raises(helper.BundleCheckError, match="absolute"):
        helper.validate_environment({**values, "SITE_SECRETS_DIR": "./secrets"})

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = int(listener.getsockname()[1])
        with pytest.raises(helper.BundleCheckError, match="unavailable"):
            helper.check_port_available("127.0.0.1", port)
    helper.check_port_available("127.0.0.1", port)


def test_bundle_check_helper_validates_manifest_identity(tmp_path: Path) -> None:
    """Loaded image ID, reference, platform, and config hashes must match."""
    helper = _load_bundle_check()
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    _write_bundle(bundle)
    values = {
        "COMPOSE_PROJECT_NAME": "command-platform",
        "PLATFORM_IMAGE": IMAGE_REF,
        "WEB_BIND_IP": "127.0.0.1",
        "WEB_PORT": "8080",
        "SITE_CONFIG_DIR": "./config",
        "SITE_SECRETS_DIR": "/tmp/site-secrets",
    }
    (bundle / ".env").write_text(
        "\n".join(f"{key}={value}" for key, value in values.items()) + "\n",
        encoding="utf-8",
    )
    manifest = helper._validate_manifest(
        bundle,
        image_ref=IMAGE_REF,
        image_id=IMAGE_ID,
        image_platform="linux/amd64",
    )
    assert manifest["version"] == "0.1.0"
    with pytest.raises(helper.BundleCheckError, match="platform"):
        helper._validate_manifest(
            bundle,
            image_ref=IMAGE_REF,
            image_id=IMAGE_ID,
            image_platform="linux/arm64",
        )
    with pytest.raises(helper.BundleCheckError, match="image id"):
        helper._validate_manifest(
            bundle,
            image_ref=IMAGE_REF,
            image_id="sha256:" + "f" * 64,
            image_platform="linux/amd64",
        )
    with pytest.raises(helper.BundleCheckError, match="reference"):
        helper._validate_manifest(
            bundle,
            image_ref="command-platform-mock:other",
            image_id=IMAGE_ID,
            image_platform="linux/amd64",
        )


def test_host_scripts_are_syntax_valid_and_enforce_bundle_boundaries() -> None:
    """Host scripts stay thin, avoid destructive fallback, and require preflight proof."""
    scripts = (
        ROOT / "scripts" / "package-mock.sh",
        HOST / "common.sh",
        HOST / "preflight",
        HOST / "status",
        HOST / "stop-site",
    )
    for script in scripts:
        result = subprocess.run(
            ["bash", "-n", str(script)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"{script}: {result.stderr}"

    preflight = (HOST / "preflight").read_text(encoding="utf-8")
    assert "sha256sum -c SHA256SUMS --quiet" in preflight
    assert "--pull=never" in preflight
    assert "--network none" in preflight
    assert "/bundle/bin/_bundle_check.py" in preflight
    assert "/opt/platform/bin/check-site" in preflight
    assert "existing_containers" in preflight

    status = (HOST / "status").read_text(encoding="utf-8")
    for label in (
        "READY",
        "STARTING",
        "UNREADY",
        "DRAINING",
        "FAULT",
        "STOPPED",
        "NOT_STARTED",
    ):
        assert label in status
    assert "--wait" in status
    assert "/opt/platform/bin/check-site" in status
    assert "</dev/null" in status

    stop_site = (HOST / "stop-site").read_text(encoding="utf-8")
    assert "/opt/platform/bin/stop-site" in stop_site
    assert "compose stop --timeout 30" in stop_site
    assert "compose down" not in stop_site
    assert "timeout -k 10s 120s" in stop_site
    assert "</dev/null" in stop_site

    for path in DEPLOY.rglob("*"):
        if "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        assert path.suffix not in {".pem", ".key"}, path
        assert path.name not in {".env", "id_rsa"}, path
        if path.is_file() and path != DEPLOY / "README.md":
            content = path.read_bytes()
            for marker in package_mock.SECRET_MARKERS:
                assert marker not in content, path

    assert not (DEPLOY / "bin" / "preflight").exists()


def test_handover_templates_cover_same_candidate_matrix_and_external_signoff() -> None:
    """Handover templates require every acceptance item and immutable-bundle evidence."""
    summary = (DEPLOY / "reports" / "verification-summary.md").read_text(encoding="utf-8")
    evidence = (DEPLOY / "reports" / "evidence-index.md").read_text(encoding="utf-8")
    signoff = (DEPLOY / "reports" / "independent-signoff.md").read_text(encoding="utf-8")

    for index in range(1, 11):
        assert f"A7-{index:02d}" in evidence
    for index in range(1, 10):
        assert f"A8-{index:02d}" in evidence

    for template in (summary, evidence, signoff):
        assert "SHA256SUMS" in template
        assert "manifest.json" in template
        assert "BLOCKED" in template
        assert "FAIL" in template
        assert "原包" in template

    assert "同一候选" in summary
    assert "NOT_RUN" in summary
    assert "同候选" in evidence
    assert "NOT_STARTED" in evidence
    assert "实际候选镜像" in evidence
    assert "A8-08" in signoff
    assert "独立人员" in signoff


def test_phase8_docs_match_local_scope_and_configured_supervisor_socket() -> None:
    """Current deployment guides describe the local Mock scope and correct socket."""
    supervisor_docs = (
        DEPLOY / "README.md",
        DEPLOY / "guide" / "operations.md",
        DEPLOY / "guide" / "diagnostics.md",
        DEPLOY / "reports" / "independent-signoff.md",
        ROOT / "docs" / "stage1" / "design" / "09.mock-delivery.md",
        ROOT / "docs" / "stage1" / "implementation" / "08.phase8-mock-delivery.md",
    )
    for doc in supervisor_docs:
        text = doc.read_text(encoding="utf-8")
        assert "exec -T command-platform supervisorctl status" not in text
        if "supervisorctl" in text:
            assert "/usr/bin/supervisorctl -c /etc/command-platform/supervisord.conf" in text

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "当前阶段" in readme
    assert "本机单容器部署、本机浏览器访问与三台 Mock 设备" in readme
    assert "完整 Phase 8 外场交付项" in readme

    summary = (DEPLOY / "reports" / "verification-summary.md").read_text(encoding="utf-8")
    assert "当前本机 Mock 阶段" in summary
    assert "当前阶段不要求" in summary
