#!/usr/bin/env python3
"""Build and validate the offline command-platform Mock site bundle."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast
from uuid import uuid4

import yaml

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy" / "mock"
ARTIFACT_ROOT = ROOT / ".artifacts" / "phase8"
BUNDLE_TYPE = "command-platform-mock-offline"
VERSION_PATTERN = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?$")
COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40}$")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")

EXPECTED_CONFIG_FILES = frozenset(
    {
        "device-manager.yaml",
        "frames.yaml",
        "gateway.yaml",
        "resource-manager.yaml",
        "router.json5",
        "task-control.yaml",
        "zenoh-device-manager.json5",
        "zenoh-gateway.json5",
        "zenoh-resource-manager.json5",
        "zenoh-task-control.json5",
    }
)
EXPECTED_GUIDE_FILES = frozenset(
    {
        "diagnostics.md",
        "operations.md",
        "site-secrets.md",
    }
)
EXPECTED_HOST_FILES = frozenset(
    {
        "_bundle_check.py",
        "common.sh",
        "preflight",
        "status",
        "stop-site",
    }
)
EXPECTED_REPORT_FILES = frozenset(
    {
        "evidence-index.md",
        "independent-signoff.md",
        "verification-summary.md",
    }
)
FORBIDDEN_SUFFIXES = frozenset({".key", ".p12", ".pem", ".pfx", ".pyc"})
SECRET_MARKERS = (
    b"-----BEGIN CERTIFICATE-----",
    b"-----BEGIN OPENSSH PRIVATE KEY-----",
    b"-----BEGIN PRIVATE KEY-----",
    b"-----BEGIN RSA PRIVATE KEY-----",
)


class PackagingError(RuntimeError):
    """A packaging invariant failed."""


def _mapping(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise PackagingError(f"{label} must be a mapping")
    raw = cast(Mapping[object, object], value)
    result: dict[str, object] = {}
    for key, item in raw.items():
        if not isinstance(key, str):
            raise PackagingError(f"{label} keys must be strings")
        result[key] = item
    return result


def _string(value: object, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PackagingError(f"{label} must be a non-empty string")
    return value


def validate_version(value: object) -> str:
    """Return a valid image and bundle version."""
    if not isinstance(value, str) or not VERSION_PATTERN.fullmatch(value):
        raise PackagingError(
            "version must use MAJOR.MINOR.PATCH with an optional hyphenated suffix"
        )
    return value


def sha256_file(path: Path) -> str:
    """Return one file's lowercase SHA-256 digest."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _run(
    command: Sequence[str],
    *,
    log_path: Path,
    timeout: float = 1800.0,
) -> subprocess.CompletedProcess[str]:
    rendered = [str(item) for item in command]
    try:
        result = subprocess.run(
            rendered,
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PackagingError(f"command failed to run: {rendered!r}: {exc}") from exc
    record = (
        f"$ {' '.join(rendered)}\n"
        f"exit={result.returncode}\n"
        f"--- stdout ---\n{result.stdout}\n"
        f"--- stderr ---\n{result.stderr}\n"
    )
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(record)
    if result.returncode != 0:
        detail = "\n".join(
            line for line in (result.stdout + "\n" + result.stderr).splitlines()[-40:] if line
        )
        raise PackagingError(
            f"command exited {result.returncode}: {rendered!r}; log={log_path}\n{detail}"
        )
    return result


def _require_clean_worktree() -> str:
    result = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise PackagingError(f"git status failed: {result.stderr.strip()}")
    if result.stdout.strip():
        raise PackagingError("working tree must be clean before packaging")
    commit_result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    commit = commit_result.stdout.strip()
    if commit_result.returncode != 0 or not COMMIT_PATTERN.fullmatch(commit):
        raise PackagingError(f"could not resolve a 40-character HEAD commit: {commit!r}")
    return commit


def collect_workspace_metadata(
    repo_root: Path,
) -> tuple[dict[str, str], dict[str, list[dict[str, str]]]]:
    """Return sorted workspace package versions and configured plugin entry points."""
    root_project = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    tool = _mapping(root_project.get("tool"), label="root tool table")
    uv = _mapping(tool.get("uv"), label="root uv table")
    workspace = _mapping(uv.get("workspace"), label="root uv workspace")
    raw_members = workspace.get("members")
    if not isinstance(raw_members, list):
        raise PackagingError("uv workspace members must be a list")
    member_values = cast(list[object], raw_members)
    members = [item for item in member_values if isinstance(item, str)]
    if len(members) != len(member_values):
        raise PackagingError("uv workspace members must all be strings")

    packages: dict[str, str] = {}
    plugins: dict[str, list[dict[str, str]]] = {
        "adapters": [],
        "resources": [],
        "tasks": [],
    }
    group_names = {
        "command_platform.adapters": "adapters",
        "command_platform.resources": "resources",
        "command_platform.tasks": "tasks",
    }
    for member in members:
        project_path = repo_root / member / "pyproject.toml"
        project_data = tomllib.loads(project_path.read_text(encoding="utf-8"))
        project = _mapping(project_data.get("project"), label=f"{member} project")
        package_name = _string(project.get("name"), label=f"{member} name")
        package_version = _string(project.get("version"), label=f"{member} version")
        packages[package_name] = package_version

        raw_entry_points = project.get("entry-points", {})
        entry_points = _mapping(raw_entry_points, label=f"{member} entry points")
        for group_name, plugin_group in group_names.items():
            raw_group = entry_points.get(group_name)
            if raw_group is None:
                continue
            entries = _mapping(raw_group, label=f"{member} {group_name}")
            for plugin_name, raw_target in entries.items():
                target = _string(raw_target, label=f"{member} {plugin_name} target")
                plugins[plugin_group].append(
                    {
                        "name": plugin_name,
                        "package": package_name,
                        "target": target,
                    }
                )
    for entries in plugins.values():
        entries.sort(key=lambda item: (item["name"], item["package"], item["target"]))
    return dict(sorted(packages.items())), plugins


def render_env_example(source: str, *, image_ref: str) -> str:
    """Render the package .env.example with the exact image reference."""
    rendered: list[str] = []
    found_image = False
    for line in source.splitlines():
        if line.startswith("PLATFORM_IMAGE="):
            if found_image:
                raise PackagingError(".env.example contains duplicate PLATFORM_IMAGE")
            rendered.append(f"PLATFORM_IMAGE={image_ref}")
            found_image = True
        else:
            rendered.append(line)
    if not found_image:
        raise PackagingError(".env.example does not define PLATFORM_IMAGE")
    return "\n".join(rendered) + "\n"


def _copy_regular_file(source: Path, target: Path, *, mode: int = 0o644) -> None:
    if source.is_symlink() or not source.is_file():
        raise PackagingError(f"expected regular file: {source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    target.chmod(mode)


def _copy_directory_files(
    source_dir: Path,
    target_dir: Path,
    *,
    expected: frozenset[str] | None = None,
    mode: int = 0o644,
) -> None:
    if source_dir.is_symlink() or not source_dir.is_dir():
        raise PackagingError(f"expected directory: {source_dir}")
    actual: set[str] = set()
    for path in sorted(source_dir.rglob("*")):
        if path.is_symlink():
            raise PackagingError(f"symlinks are not allowed in packaging inputs: {path}")
        relative = path.relative_to(source_dir).as_posix()
        if path.is_dir():
            continue
        if "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
            continue
        actual.add(relative)
        _copy_regular_file(path, target_dir / relative, mode=mode)
    if expected is not None and actual != set(expected):
        raise PackagingError(
            f"{source_dir} files are {sorted(actual)!r}, expected {sorted(expected)!r}"
        )


def config_summary(config_dir: Path, *, task_types: Sequence[str]) -> dict[str, object]:
    actual = {
        path.relative_to(config_dir).as_posix() for path in config_dir.rglob("*") if path.is_file()
    }
    if actual != set(EXPECTED_CONFIG_FILES):
        raise PackagingError(
            f"bundle config files are {sorted(actual)!r}, "
            f"expected {sorted(EXPECTED_CONFIG_FILES)!r}"
        )
    resource_data = _mapping(
        yaml.safe_load((config_dir / "resource-manager.yaml").read_text(encoding="utf-8")),
        label="resource-manager.yaml",
    )
    device_data = _mapping(
        yaml.safe_load((config_dir / "device-manager.yaml").read_text(encoding="utf-8")),
        label="device-manager.yaml",
    )
    frames_data = _mapping(
        yaml.safe_load((config_dir / "frames.yaml").read_text(encoding="utf-8")),
        label="frames.yaml",
    )
    raw_adapters = device_data.get("adapters")
    if not isinstance(raw_adapters, list):
        raise PackagingError("device-manager.yaml adapters must be a list")
    devices: list[str] = []
    for index, raw_adapter in enumerate(cast(list[object], raw_adapters)):
        adapter = _mapping(raw_adapter, label=f"device-manager.yaml adapter[{index}]")
        raw_config = adapter.get("config")
        if raw_config is None:
            continue
        config = _mapping(raw_config, label=f"device-manager.yaml adapter[{index}].config")
        raw_devices = config.get("devices", [])
        if not isinstance(raw_devices, list):
            raise PackagingError("device seed list must be a list")
        for device_index, raw_device in enumerate(cast(list[object], raw_devices)):
            device = _mapping(
                raw_device,
                label=f"device-manager.yaml adapter[{index}].devices[{device_index}]",
            )
            devices.append(_string(device.get("device_id"), label="seed device_id"))
    if not devices:
        raise PackagingError("device-manager.yaml must define at least one seed device")
    return {
        "default_frame": _string(frames_data.get("default_frame"), label="default_frame"),
        "devices": devices,
        "site_id": _string(resource_data.get("site_id"), label="site_id"),
        "task_types": list(task_types),
        "template_sha256": {
            name: sha256_file(config_dir / name) for name in sorted(EXPECTED_CONFIG_FILES)
        },
    }


def _image_metadata(image_manifest: Path) -> dict[str, object]:
    raw = _mapping(
        json.loads(image_manifest.read_text(encoding="utf-8")),
        label="image manifest",
    )
    required = (
        "base_digest",
        "base_image",
        "image_id",
        "image_ref",
        "platform",
        "pypi_index_url",
        "python_version",
        "requirements_sha256",
        "router_version",
        "source_commit",
        "supervisor_version",
        "version",
    )
    for key in required:
        _string(raw.get(key), label=f"image manifest {key}")
    return raw


def write_manifest(bundle_root: Path, payload: Mapping[str, object]) -> Path:
    manifest_path = bundle_root / "manifest.json"
    manifest_path.write_text(
        json.dumps(dict(payload), indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    manifest_path.chmod(0o644)
    return manifest_path


def write_checksums(bundle_root: Path) -> Path:
    """Write relative SHA-256 checksums for every bundle file except SHA256SUMS."""
    checksum_path = bundle_root / "SHA256SUMS"
    files = sorted(
        path for path in bundle_root.rglob("*") if path.is_file() and path != checksum_path
    )
    lines = [f"{sha256_file(path)}  {path.relative_to(bundle_root).as_posix()}" for path in files]
    checksum_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    checksum_path.chmod(0o644)
    return checksum_path


def validate_manifest(
    payload: object,
    *,
    bundle_root: Path,
    expected_image_id: str | None = None,
    expected_version: str | None = None,
) -> dict[str, object]:
    manifest = _mapping(payload, label="manifest.json")
    if manifest.get("schema_version") != 1:
        raise PackagingError("manifest schema_version must be 1")
    if manifest.get("bundle_type") != BUNDLE_TYPE:
        raise PackagingError(f"manifest bundle_type must be {BUNDLE_TYPE!r}")
    version = validate_version(manifest.get("version"))
    if expected_version is not None and version != expected_version:
        raise PackagingError(
            f"manifest version {version!r} does not match expected {expected_version!r}"
        )
    source_commit = _string(manifest.get("source_commit"), label="manifest source_commit")
    if not COMMIT_PATTERN.fullmatch(source_commit):
        raise PackagingError("manifest source_commit must be a 40-character lowercase SHA")
    if manifest.get("platform") != "linux/amd64":
        raise PackagingError("manifest platform must be linux/amd64")

    image = _mapping(manifest.get("image"), label="manifest image")
    expected_ref = f"command-platform-mock:{version}"
    if image.get("reference") != expected_ref:
        raise PackagingError(
            f"manifest image reference must be {expected_ref!r}, got {image.get('reference')!r}"
        )
    image_id = _string(image.get("id"), label="manifest image id")
    if not image_id.startswith("sha256:") or not SHA256_PATTERN.fullmatch(image_id[7:]):
        raise PackagingError("manifest image id must be sha256:<64 lowercase hex>")
    if expected_image_id is not None and image_id != expected_image_id:
        raise PackagingError(f"image id {expected_image_id!r} does not match manifest {image_id!r}")
    if image.get("archive") != "command-platform.tar":
        raise PackagingError("manifest image archive must be command-platform.tar")
    archive_sha256 = _string(
        image.get("archive_sha256"),
        label="manifest image archive_sha256",
    )
    if not SHA256_PATTERN.fullmatch(archive_sha256):
        raise PackagingError("manifest image archive_sha256 is invalid")

    sdk = _mapping(manifest.get("sdk"), label="manifest sdk")
    _string(sdk.get("name"), label="manifest sdk name")
    _string(sdk.get("version"), label="manifest sdk version")
    packages = _mapping(manifest.get("packages"), label="manifest packages")
    if not packages:
        raise PackagingError("manifest packages must not be empty")
    for name, package_version in packages.items():
        _string(name, label="package name")
        _string(package_version, label=f"package {name} version")

    plugins = _mapping(manifest.get("plugins"), label="manifest plugins")
    for group in ("adapters", "resources", "tasks"):
        raw_entries = plugins.get(group)
        if not isinstance(raw_entries, list):
            raise PackagingError(f"manifest plugins.{group} must be a list")
        for index, raw_entry in enumerate(cast(list[object], raw_entries)):
            entry = _mapping(raw_entry, label=f"manifest plugins.{group}[{index}]")
            for key in ("name", "package", "target"):
                _string(entry.get(key), label=f"manifest plugins.{group}[{index}].{key}")

    configuration = _mapping(manifest.get("configuration"), label="manifest configuration")
    _string(configuration.get("site_id"), label="manifest configuration.site_id")
    _string(configuration.get("default_frame"), label="manifest configuration.default_frame")
    for key in ("devices", "task_types"):
        raw_values = configuration.get(key)
        if not isinstance(raw_values, list) or not raw_values:
            raise PackagingError(f"manifest configuration.{key} must be a non-empty list")
        for item in cast(list[object], raw_values):
            _string(item, label=f"manifest configuration.{key} item")
    template_hashes = _mapping(
        configuration.get("template_sha256"),
        label="manifest configuration.template_sha256",
    )
    if set(template_hashes) != set(EXPECTED_CONFIG_FILES):
        raise PackagingError("manifest configuration template hashes are incomplete")
    for name in sorted(EXPECTED_CONFIG_FILES):
        expected_hash = _string(
            template_hashes.get(name),
            label=f"manifest configuration.template_sha256.{name}",
        )
        actual_hash = sha256_file(bundle_root / "config" / name)
        if actual_hash != expected_hash:
            raise PackagingError(f"config template hash mismatch for {name}")

    target_host = _mapping(manifest.get("target_host"), label="manifest target_host")
    if target_host.get("distribution") != "Ubuntu 22.04":
        raise PackagingError("manifest target_host.distribution must be Ubuntu 22.04")
    if target_host.get("architecture") != "x86_64":
        raise PackagingError("manifest target_host.architecture must be x86_64")
    raw_tested_hosts = manifest.get("tested_host_environments")
    if not isinstance(raw_tested_hosts, list):
        raise PackagingError("manifest tested_host_environments must be a list")
    return manifest


def validate_bundle(
    bundle_root: Path,
    *,
    expected_image_id: str | None = None,
) -> dict[str, object]:
    """Validate package inventory, manifest, sensitive-file boundaries and checksums."""
    if bundle_root.is_symlink() or not bundle_root.is_dir():
        raise PackagingError(f"bundle directory does not exist: {bundle_root}")
    required_files = {
        ".env.example",
        "README.md",
        "SHA256SUMS",
        "bin/_bundle_check.py",
        "bin/common.sh",
        "bin/preflight",
        "bin/status",
        "bin/stop-site",
        "command-platform.tar",
        "compose.yaml",
        "manifest.json",
        *{f"config/{name}" for name in EXPECTED_CONFIG_FILES},
        *{f"guide/{name}" for name in EXPECTED_GUIDE_FILES},
        *{f"reports/{name}" for name in EXPECTED_REPORT_FILES},
    }
    actual_files: set[str] = set()
    for path in sorted(bundle_root.rglob("*")):
        if path.is_symlink():
            raise PackagingError(f"bundle contains symlink: {path}")
        if path.is_dir():
            continue
        relative = path.relative_to(bundle_root).as_posix()
        actual_files.add(relative)
        if ".git" in path.parts or "__pycache__" in path.parts:
            raise PackagingError(f"bundle contains forbidden metadata: {relative}")
        if path.name == ".env" or path.name == "id_rsa":
            raise PackagingError(f"bundle contains forbidden secret file: {relative}")
        if path.suffix.lower() in FORBIDDEN_SUFFIXES:
            raise PackagingError(f"bundle contains forbidden file type: {relative}")
        if path.stat().st_size <= 10 * 1024 * 1024:
            content = path.read_bytes()
            for marker in SECRET_MARKERS:
                if marker in content:
                    raise PackagingError(f"bundle file contains credential marker: {relative}")
    missing = sorted(required_files - actual_files)
    if missing:
        raise PackagingError(f"bundle is missing required files: {missing!r}")

    manifest_path = bundle_root / "manifest.json"
    manifest = validate_manifest(
        json.loads(manifest_path.read_text(encoding="utf-8")),
        bundle_root=bundle_root,
        expected_image_id=expected_image_id,
    )
    image = _mapping(manifest.get("image"), label="manifest image")
    if sha256_file(bundle_root / "command-platform.tar") != image.get("archive_sha256"):
        raise PackagingError("command-platform.tar SHA-256 does not match manifest")
    env_example = (bundle_root / ".env.example").read_text(encoding="utf-8")
    expected_lines = (
        "COMPOSE_PROJECT_NAME=command-platform",
        f"PLATFORM_IMAGE={cast(str, image['reference'])}",
        "WEB_BIND_IP=127.0.0.1",
        "SITE_CONFIG_DIR=./config",
    )
    for expected_line in expected_lines:
        if expected_line not in env_example.splitlines():
            raise PackagingError(f"bundle .env.example is missing {expected_line!r}")

    checksum_path = bundle_root / "SHA256SUMS"
    entries: dict[str, str] = {}
    ordered_names: list[str] = []
    for line_number, line in enumerate(
        checksum_path.read_text(encoding="utf-8").splitlines(),
        start=1,
    ):
        if "  " not in line:
            raise PackagingError(f"SHA256SUMS line {line_number} is malformed")
        expected_hash, relative = line.split("  ", 1)
        if not SHA256_PATTERN.fullmatch(expected_hash):
            raise PackagingError(f"SHA256SUMS line {line_number} has an invalid digest")
        candidate = Path(relative)
        if candidate.is_absolute() or ".." in candidate.parts or relative == "SHA256SUMS":
            raise PackagingError(f"SHA256SUMS line {line_number} has an unsafe path")
        if relative in entries:
            raise PackagingError(f"SHA256SUMS contains duplicate path {relative!r}")
        entries[relative] = expected_hash
        ordered_names.append(relative)
    if ordered_names != sorted(ordered_names):
        raise PackagingError("SHA256SUMS paths must be sorted")
    expected_names = actual_files - {"SHA256SUMS"}
    if set(entries) != expected_names:
        raise PackagingError("SHA256SUMS does not cover exactly the bundle files")
    for relative, expected_hash in entries.items():
        if sha256_file(bundle_root / relative) != expected_hash:
            raise PackagingError(f"SHA256SUMS mismatch for {relative}")
    return manifest


def _build_image(
    *,
    version: str,
    work_root: Path,
    log_path: Path,
) -> tuple[str, dict[str, object]]:
    image_ref = f"command-platform-mock:{version}"
    image_build_dir = work_root / "image-build"
    _run(
        [
            "bash",
            str(ROOT / "scripts" / "build_mock_image.sh"),
            "--version",
            version,
            "--output",
            str(image_build_dir),
            "--tag",
            image_ref,
        ],
        log_path=log_path,
    )
    metadata = _image_metadata(image_build_dir / "image.json")
    if metadata.get("image_ref") != image_ref:
        raise PackagingError("built image reference does not match requested version")
    if metadata.get("platform") != "linux/amd64":
        raise PackagingError("built image platform must be linux/amd64")
    expected_id = _string(metadata.get("image_id"), label="built image id")
    inspected_id = _run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image_ref],
        log_path=log_path,
    ).stdout.strip()
    if inspected_id != expected_id:
        raise PackagingError(
            f"docker image id {inspected_id!r} does not match build manifest {expected_id!r}"
        )
    return image_ref, metadata


def build_bundle(*, version: str, output: Path) -> dict[str, object]:
    """Build one validated offline bundle at a previously absent output path."""
    validated_version = validate_version(version)
    output_path = output.expanduser().resolve()
    if output_path.exists():
        raise PackagingError(f"output path already exists: {output_path}")
    source_commit = _require_clean_worktree()
    packages, plugins = collect_workspace_metadata(ROOT)
    if "command-platform-sdk" not in packages:
        raise PackagingError("workspace must contain command-platform-sdk")
    task_types = sorted(entry["name"] for entry in plugins["tasks"])
    if not task_types:
        raise PackagingError("workspace must register at least one task plugin")

    ARTIFACT_ROOT.mkdir(parents=True, exist_ok=True)
    work_root = Path(
        tempfile.mkdtemp(
            prefix=f"package-mock-{validated_version}-",
            dir=ARTIFACT_ROOT,
        )
    )
    log_path = work_root / "package.log"
    image_ref, image_metadata = _build_image(
        version=validated_version,
        work_root=work_root,
        log_path=log_path,
    )
    if image_metadata.get("source_commit") != source_commit:
        raise PackagingError("image source commit does not match clean HEAD")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    staging = output_path.parent / f".{output_path.name}.staging-{uuid4().hex}"
    published = False
    try:
        staging.mkdir(mode=0o755)
        _copy_regular_file(DEPLOY / "README.md", staging / "README.md")
        _copy_regular_file(DEPLOY / "compose.yaml", staging / "compose.yaml")
        env_source = (DEPLOY / ".env.example").read_text(encoding="utf-8")
        env_target = staging / ".env.example"
        env_target.write_text(
            render_env_example(env_source, image_ref=image_ref),
            encoding="utf-8",
        )
        env_target.chmod(0o644)

        _copy_directory_files(DEPLOY / "config", staging / "config")
        _copy_regular_file(ROOT / "configs" / "frames.yaml", staging / "config" / "frames.yaml")
        _copy_directory_files(
            DEPLOY / "guide",
            staging / "guide",
            expected=EXPECTED_GUIDE_FILES,
        )
        host_files = {path.name for path in (DEPLOY / "host").iterdir() if path.is_file()}
        if host_files != set(EXPECTED_HOST_FILES):
            raise PackagingError(
                f"host template files are {sorted(host_files)!r}, "
                f"expected {sorted(EXPECTED_HOST_FILES)!r}"
            )
        for name, mode in (
            ("_bundle_check.py", 0o644),
            ("common.sh", 0o644),
            ("preflight", 0o755),
            ("status", 0o755),
            ("stop-site", 0o755),
        ):
            _copy_regular_file(
                DEPLOY / "host" / name,
                staging / "bin" / name,
                mode=mode,
            )
        _copy_directory_files(
            DEPLOY / "reports",
            staging / "reports",
            expected=EXPECTED_REPORT_FILES,
        )

        image_archive = staging / "command-platform.tar"
        _run(
            ["docker", "save", "--output", str(image_archive), image_ref],
            log_path=log_path,
            timeout=900.0,
        )
        image_archive.chmod(0o644)
        if image_archive.stat().st_size == 0:
            raise PackagingError("exported image archive is empty")

        image_id = _string(image_metadata.get("image_id"), label="image id")
        manifest_payload: dict[str, object] = {
            "schema_version": 1,
            "bundle_type": BUNDLE_TYPE,
            "version": validated_version,
            "source_commit": source_commit,
            "platform": "linux/amd64",
            "image": {
                "archive": "command-platform.tar",
                "archive_sha256": sha256_file(image_archive),
                "base_digest": _string(
                    image_metadata.get("base_digest"),
                    label="base digest",
                ),
                "base_image": _string(image_metadata.get("base_image"), label="base image"),
                "id": image_id,
                "python_version": _string(
                    image_metadata.get("python_version"),
                    label="python version",
                ),
                "reference": image_ref,
                "requirements_sha256": _string(
                    image_metadata.get("requirements_sha256"),
                    label="requirements digest",
                ),
                "router_version": _string(
                    image_metadata.get("router_version"),
                    label="router version",
                ),
                "supervisor_version": _string(
                    image_metadata.get("supervisor_version"),
                    label="supervisor version",
                ),
            },
            "sdk": {
                "name": "command-platform-sdk",
                "version": packages["command-platform-sdk"],
            },
            "packages": packages,
            "plugins": plugins,
            "configuration": config_summary(staging / "config", task_types=task_types),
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
        write_manifest(staging, manifest_payload)
        write_checksums(staging)
        validate_bundle(staging, expected_image_id=image_id)
        if output_path.exists():
            raise PackagingError(f"output path appeared during packaging: {output_path}")
        os.replace(staging, output_path)
        published = True
        return {
            "bundle": str(output_path),
            "image_id": image_id,
            "image_ref": image_ref,
            "manifest": str(output_path / "manifest.json"),
            "source_commit": source_commit,
            "work_dir": str(work_root),
        }
    finally:
        if not published and staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse packaging arguments."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True, help="Release version, for example 0.1.0")
    parser.add_argument(
        "--output",
        required=True,
        type=Path,
        help="New output directory for the completed offline bundle",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Build the bundle and print one JSON summary."""
    args = parse_args(argv)
    try:
        result = build_bundle(version=cast(str, args.version), output=cast(Path, args.output))
    except (OSError, PackagingError, ValueError) as exc:
        print(f"package-mock failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
