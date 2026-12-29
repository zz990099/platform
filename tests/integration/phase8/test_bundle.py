"""A8-01 and A8-02 checks against a delivered offline bundle."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import socket
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from tests.support.phase8_bundle import (
    ensure_bundle_image,
    load_bundle_metadata,
    require_success,
    run_command,
    staged_bundle,
    start_bundle_site,
    write_site_env,
)

pytestmark = [pytest.mark.integration, pytest.mark.phase8_acceptance]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _refresh_bundle_digests(bundle_dir: Path) -> None:
    manifest_path = bundle_dir / "manifest.json"
    manifest = cast(dict[str, object], json.loads(manifest_path.read_text(encoding="utf-8")))
    configuration = cast(dict[str, object], manifest["configuration"])
    hashes = cast(dict[str, str], configuration["template_sha256"])
    config_dir = bundle_dir / "config"
    for name in sorted(hashes):
        hashes[name] = _sha256(config_dir / name)
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    lines = [
        f"{_sha256(path)}  {path.relative_to(bundle_dir).as_posix()}"
        for path in sorted(bundle_dir.rglob("*"))
        if path.is_file() and path.name != "SHA256SUMS"
    ]
    (bundle_dir / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _combined_output(result: subprocess.CompletedProcess[str]) -> str:
    return (result.stdout + "\n" + result.stderr).lower()


def test_a8_02_bundle_positive_preflight_and_existing_site_rejection(
    phase8_bundle_dir: Path,
    tmp_path: Path,
) -> None:
    """A8-02: verified identity preflight succeeds and refuses a second site."""
    metadata = load_bundle_metadata(phase8_bundle_dir)
    ensure_bundle_image(metadata)
    work = tmp_path / "positive"
    with start_bundle_site(
        phase8_bundle_dir,
        work,
        project_name="p8-a8-02-positive",
    ) as site:
        status = site.status(wait_seconds=60)
        require_success(status, label="site status")
        assert "READY:" in status.stdout

        duplicate = site.preflight()
        assert duplicate.returncode != 0
        assert "existing site container found" in _combined_output(duplicate)


def test_a8_02_bundle_invalid_cases_are_rejected_with_specific_reasons(
    phase8_bundle_dir: Path,
    tmp_path: Path,
) -> None:
    """A8-02: missing, tampered, unsafe and invalid configurations fail preflight."""
    metadata = load_bundle_metadata(phase8_bundle_dir)
    ensure_bundle_image(metadata)

    with staged_bundle(
        phase8_bundle_dir,
        tmp_path / "missing-env",
        image_id=metadata.image_id,
    ) as site:
        (site.bundle_dir / ".env").unlink()
        result = site.preflight()
        assert result.returncode != 0
        assert "missing .env" in _combined_output(result)

    with staged_bundle(
        phase8_bundle_dir,
        tmp_path / "tampered",
        image_id=metadata.image_id,
    ) as site:
        with (site.bundle_dir / "README.md").open("a", encoding="utf-8") as handle:
            handle.write("tampered\n")
        result = site.preflight()
        assert result.returncode != 0
        assert "checksum verification failed" in _combined_output(result)

    with staged_bundle(
        phase8_bundle_dir,
        tmp_path / "missing-secrets",
        image_id=metadata.image_id,
    ) as site:
        missing_secrets = site.work_dir / "absent-secrets"
        write_site_env(
            site.bundle_dir,
            project_name=site.project_name,
            bind_ip=site.bind_ip,
            port=site.port,
            secrets_dir=missing_secrets,
        )
        result = site.preflight()
        assert result.returncode != 0
        assert "site_secrets_dir is not a directory" in _combined_output(result)

    with staged_bundle(
        phase8_bundle_dir,
        tmp_path / "bad-image",
        image_id=metadata.image_id,
    ) as site:
        write_site_env(
            site.bundle_dir,
            project_name=site.project_name,
            bind_ip=site.bind_ip,
            port=site.port,
            secrets_dir=site.secrets_dir,
            overrides={"PLATFORM_IMAGE": "command-platform-mock:not-loaded"},
        )
        result = site.preflight()
        assert result.returncode != 0
        assert "image is not loaded" in _combined_output(result)

    with staged_bundle(
        phase8_bundle_dir,
        tmp_path / "wildcard",
        image_id=metadata.image_id,
    ) as site:
        write_site_env(
            site.bundle_dir,
            project_name=site.project_name,
            bind_ip=site.bind_ip,
            port=site.port,
            secrets_dir=site.secrets_dir,
            overrides={"WEB_BIND_IP": "0.0.0.0"},
        )
        result = site.preflight()
        assert result.returncode != 0
        assert "wildcard" in _combined_output(result)

    occupied = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        occupied.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        occupied_port = int(occupied.getsockname()[1])
        with staged_bundle(
            phase8_bundle_dir,
            tmp_path / "occupied-port",
            image_id=metadata.image_id,
            port=occupied_port,
        ) as site:
            result = site.preflight()
            assert result.returncode != 0
            output = _combined_output(result)
            assert "unavailable" in output
            assert "port" in output
    finally:
        occupied.close()

    with staged_bundle(
        phase8_bundle_dir,
        tmp_path / "invalid-config",
        image_id=metadata.image_id,
    ) as site:
        (site.bundle_dir / "config" / "frames.yaml").write_text(
            "default_frame: map1\n"
            "transforms:\n"
            "  - parent: map1\n"
            "    child: map1\n"
            "    translation: {x: 0.0, y: 0.0, z: 0.0}\n"
            "    rotation: {x: 0.0, y: 0.0, z: 0.0, w: 1.0}\n",
            encoding="utf-8",
        )
        _refresh_bundle_digests(site.bundle_dir)
        result = site.preflight()
        assert result.returncode != 0
        output = _combined_output(result)
        assert "site configuration or identity-material preflight failed" in output
        assert "cycle" in output or "invalid" in output or "frame" in output

    with staged_bundle(
        phase8_bundle_dir,
        tmp_path / "wrong-arch",
        image_id=metadata.image_id,
    ) as site:
        result = run_command(
            [
                "docker",
                "run",
                "--rm",
                "--pull=never",
                "--read-only",
                "--network",
                "host",
                "--mount",
                f"type=bind,source={site.bundle_dir},target=/bundle,readonly",
                "--entrypoint",
                "/opt/platform/venv/bin/python",
                metadata.image_id,
                "/bundle/bin/_bundle_check.py",
                "--bundle-root",
                "/bundle",
                "--image-ref",
                metadata.image_ref,
                "--image-id",
                metadata.image_id,
                "--image-platform",
                "linux/arm64",
            ],
            timeout=60.0,
        )
        assert result.returncode != 0
        assert "platform" in _combined_output(result)


@pytest.mark.filterwarnings("ignore:record_property is incompatible with junit_family 'xunit2'")
def test_a8_01_clean_offline_target_host_import(
    phase8_bundle_dir: Path,
    tmp_path: Path,
    record_property: Callable[[str, object], None],
) -> None:
    """A8-01: only run on an explicitly confirmed clean offline Ubuntu 22.04 host."""
    if os.environ.get("PHASE8_A8_01_TARGET") != "1":
        pytest.skip(
            "A8-01 requires an operator-confirmed clean Ubuntu 22.04 x86_64 target host; "
            "set PHASE8_A8_01_TARGET=1 after disconnecting external network and clearing "
            "Docker image cache"
        )
    os_release = platform.freedesktop_os_release()
    assert os_release.get("ID") == "ubuntu", os_release
    assert os_release.get("VERSION_ID") == "22.04", os_release
    assert platform.machine() == "x86_64", platform.machine()
    metadata = load_bundle_metadata(phase8_bundle_dir)
    inspect_before = run_command(
        ["docker", "image", "inspect", "--format", "{{.Id}}", metadata.image_id],
        timeout=30.0,
    )
    assert inspect_before.returncode != 0, "A8-01 requires an empty target image cache"
    ensure_bundle_image(metadata)
    with start_bundle_site(
        phase8_bundle_dir,
        tmp_path / "a8-01-site",
        project_name="p8-a8-01-target",
    ) as site:
        index = site.request("GET", "/")
        index.raise_for_status()
        html = index.text
        assets = re.findall(r'(?:src|href)="(/assets/[^"]+)"', html)
        assert assets, "delivered workbench HTML did not reference built assets"
        for asset in assets:
            response = site.request("GET", asset)
            response.raise_for_status()
        record_property(
            "a8_01_evidence",
            json.dumps(
                {
                    "host_distribution": os_release.get("PRETTY_NAME"),
                    "architecture": platform.machine(),
                    "image_ref": metadata.image_ref,
                    "image_id": metadata.image_id,
                    "source_commit": metadata.source_commit,
                    "asset_count": len(assets),
                    "operator_confirmed_offline": True,
                },
                sort_keys=True,
            ),
        )
