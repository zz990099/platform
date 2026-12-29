#!/usr/bin/env python3
"""Validate offline-bundle identity, environment, and host port inside the image."""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import re
import socket
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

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
REQUIRED_ENV_KEYS = (
    "COMPOSE_PROJECT_NAME",
    "PLATFORM_IMAGE",
    "SITE_CONFIG_DIR",
    "SITE_SECRETS_DIR",
    "WEB_BIND_IP",
    "WEB_PORT",
)
PROJECT_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class BundleCheckError(RuntimeError):
    """One offline-bundle preflight invariant failed."""


def _mapping(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise BundleCheckError(f"{label} must be a mapping")
    raw = cast(Mapping[object, object], value)
    result: dict[str, object] = {}
    for key, item in raw.items():
        if not isinstance(key, str):
            raise BundleCheckError(f"{label} keys must be strings")
        result[key] = item
    return result


def _string(value: object, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BundleCheckError(f"{label} must be a non-empty string")
    return value


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse the bundle's plain single-line KEY=value environment file."""
    if path.is_symlink() or not path.is_file():
        raise BundleCheckError(f".env is missing or not a regular file: {path}")
    values: dict[str, str] = {}
    for line_number, raw_line in enumerate(
        path.read_text(encoding="utf-8").splitlines(),
        start=1,
    ):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise BundleCheckError(f".env line {line_number} is malformed")
        name, raw_value = line.split("=", 1)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise BundleCheckError(f".env line {line_number} has an invalid key")
        value = raw_value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[name] = value
    for key in REQUIRED_ENV_KEYS:
        if not values.get(key, "").strip():
            raise BundleCheckError(f".env must set {key}")
    return values


def _validate_manifest(
    bundle_root: Path,
    *,
    image_ref: str,
    image_id: str,
    image_platform: str,
) -> dict[str, object]:
    manifest_path = bundle_root / "manifest.json"
    raw = _mapping(
        json.loads(manifest_path.read_text(encoding="utf-8")),
        label="manifest.json",
    )
    if raw.get("schema_version") != 1:
        raise BundleCheckError("manifest schema_version must be 1")
    if raw.get("bundle_type") != "command-platform-mock-offline":
        raise BundleCheckError("manifest bundle_type is not command-platform-mock-offline")
    if raw.get("platform") != "linux/amd64":
        raise BundleCheckError("manifest platform must be linux/amd64")
    if raw.get("platform") != image_platform:
        raise BundleCheckError(
            f"loaded image platform {image_platform!r} does not match manifest platform"
        )
    if (
        raw.get("version") == "latest"
        or _string(
            raw.get("version"),
            label="manifest version",
        )
        != image_ref.rsplit(":", 1)[-1]
    ):
        raise BundleCheckError("manifest version does not match the image reference")

    image = _mapping(raw.get("image"), label="manifest image")
    if image.get("reference") != image_ref:
        raise BundleCheckError(
            f".env PLATFORM_IMAGE {image_ref!r} does not match manifest image reference"
        )
    if image.get("id") != image_id:
        raise BundleCheckError(f"loaded image id {image_id!r} does not match manifest image id")
    if image.get("archive") != "command-platform.tar":
        raise BundleCheckError("manifest image archive must be command-platform.tar")

    configuration = _mapping(raw.get("configuration"), label="manifest configuration")
    template_hashes = _mapping(
        configuration.get("template_sha256"),
        label="manifest configuration.template_sha256",
    )
    if set(template_hashes) != set(EXPECTED_CONFIG_FILES):
        raise BundleCheckError("manifest config template inventory is incomplete")
    config_dir = bundle_root / "config"
    for name in sorted(EXPECTED_CONFIG_FILES):
        expected_hash = _string(
            template_hashes.get(name),
            label=f"config template hash for {name}",
        )
        if not SHA256_PATTERN.fullmatch(expected_hash):
            raise BundleCheckError(f"manifest config hash for {name} is invalid")
        path = config_dir / name
        if path.is_symlink() or not path.is_file():
            raise BundleCheckError(f"bundle config file is missing: {name}")
        if _sha256_file(path) != expected_hash:
            raise BundleCheckError(f"bundle config hash mismatch: {name}")
    return raw


def validate_environment(values: Mapping[str, str]) -> tuple[str, int]:
    """Validate project naming, bind address, and port syntax without binding."""
    project = _string(values.get("COMPOSE_PROJECT_NAME"), label="COMPOSE_PROJECT_NAME")
    if not PROJECT_PATTERN.fullmatch(project):
        raise BundleCheckError(
            "COMPOSE_PROJECT_NAME must contain lowercase letters, digits, '_' or '-'"
        )
    if _string(values.get("PLATFORM_IMAGE"), label="PLATFORM_IMAGE").endswith(":latest"):
        raise BundleCheckError("PLATFORM_IMAGE must not use the latest tag")
    bind_ip = _string(values.get("WEB_BIND_IP"), label="WEB_BIND_IP")
    try:
        parsed = ipaddress.ip_address(bind_ip)
    except ValueError as exc:
        raise BundleCheckError("WEB_BIND_IP must be one explicit IP address") from exc
    if parsed.is_unspecified:
        raise BundleCheckError("WEB_BIND_IP must not be a wildcard address")
    raw_port = _string(values.get("WEB_PORT"), label="WEB_PORT")
    if not raw_port.isdigit():
        raise BundleCheckError("WEB_PORT must be an integer from 1 to 65535")
    port = int(raw_port)
    if not 1 <= port <= 65535:
        raise BundleCheckError("WEB_PORT must be an integer from 1 to 65535")
    if not _string(values.get("SITE_CONFIG_DIR"), label="SITE_CONFIG_DIR"):
        raise BundleCheckError("SITE_CONFIG_DIR is missing")
    secrets_dir = _string(values.get("SITE_SECRETS_DIR"), label="SITE_SECRETS_DIR")
    if not secrets_dir.startswith("/"):
        raise BundleCheckError("SITE_SECRETS_DIR must be an absolute host path")
    return bind_ip, port


def check_port_available(host: str, port: int) -> None:
    """Bind the exact configured host address to prove the port is available."""
    parsed = ipaddress.ip_address(host)
    family = socket.AF_INET6 if parsed.version == 6 else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
    except OSError as exc:
        raise BundleCheckError(f"host port {host}:{port} is unavailable: {exc}") from exc
    finally:
        sock.close()


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle-root", required=True, type=Path)
    parser.add_argument("--image-ref", required=True)
    parser.add_argument("--image-id", required=True)
    parser.add_argument("--image-platform", required=True)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        bundle_root = cast(Path, args.bundle_root)
        image_ref = cast(str, args.image_ref)
        image_id = cast(str, args.image_id)
        image_platform = cast(str, args.image_platform)
        manifest = _validate_manifest(
            bundle_root,
            image_ref=image_ref,
            image_id=image_id,
            image_platform=image_platform,
        )
        env = parse_env_file(bundle_root / ".env")
        if env["PLATFORM_IMAGE"] != _mapping(manifest["image"], label="image")["reference"]:
            raise BundleCheckError("PLATFORM_IMAGE does not match the bundle manifest")
        bind_ip, port = validate_environment(env)
        check_port_available(bind_ip, port)
        print(
            f"bundle identity check passed: {image_ref} {image_id}; "
            f"host bind available: {bind_ip}:{port}"
        )
    except (
        BundleCheckError,
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
    ) as exc:
        print(f"bundle check failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
