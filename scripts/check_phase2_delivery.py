#!/usr/bin/env python3
"""Verify Phase 2 plugin and host delivery in isolated environments."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Literal, cast

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.check_contract_install import (  # noqa: E402
    EXPECTED_VERSION,
    FORBIDDEN_ARCHIVE_SUFFIXES,
    Artifact,
    archive_members,
    build_distributions,
    clean_environment,
    create_venv,
    find_one,
    git_source_identity,
    install_files,
    isolated_router,
    require_installed_workspace,
    require_mapping,
    require_pip_check,
    require_str,
    require_success,
    run,
    sha256_file,
    temporary_workspace,
)

PHASE2_DISTRIBUTIONS = (
    "command_platform_sdk",
    "command_platform_common_contracts",
    "command_platform_device_contracts",
    "command_platform_resource_contracts",
    "command_platform_runtime",
    "command_platform_device_devkit",
    "command_platform_device_manager",
    "command_platform_mock_adapter",
)
PLUGIN_DISTRIBUTIONS = (
    "command_platform_sdk",
    "command_platform_common_contracts",
    "command_platform_device_contracts",
    "command_platform_device_devkit",
    "command_platform_mock_adapter",
)
REQUIRED_ARCHIVE_MEMBERS: dict[str, tuple[str, ...]] = {
    "command_platform_sdk": (
        "command_platform_sdk/py.typed",
        "command_platform_sdk/platform/contract/v1/action_pb2.pyi",
        "command_platform_sdk/platform/contract/v1/error_pb2.pyi",
    ),
    "command_platform_common_contracts": (
        "command_platform/common/py.typed",
        "command_platform/common/v1/geometry_pb2.pyi",
        "command_platform/common/v1/task_pb2.pyi",
    ),
    "command_platform_device_contracts": (
        "command_platform/devices/py.typed",
        "command_platform/devices/v1/device_pb2.pyi",
        "command_platform/devices/v1/navigation_pb2.pyi",
    ),
    "command_platform_resource_contracts": (
        "command_platform/resources/py.typed",
        "command_platform/resources/v1/resource_pb2.pyi",
        "command_platform/resources/v1/bindings.py",
    ),
    "command_platform_device_devkit": (
        "device_devkit/py.typed",
        "device_devkit/api.py",
    ),
    "command_platform_runtime": (
        "command_platform_runtime/py.typed",
        "command_platform_runtime/site_control.py",
        "command_platform_runtime/metrics.py",
        "command_platform_runtime/structured_logging.py",
    ),
    "command_platform_device_manager": (
        "device_manager/py.typed",
        "device_manager/runtime.py",
    ),
    "command_platform_mock_adapter": (
        "mock_adapter/py.typed",
        "mock_adapter/adapter.py",
        "mock_adapter/contracts/v1/diagnostics_pb2.pyi",
    ),
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dist-dir",
        type=Path,
        default=None,
        help="Reuse an existing directory containing Phase 2 wheel and sdist artifacts",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="Optional path for a sanitized Phase 2 delivery manifest",
    )
    parser.add_argument(
        "--require-clean",
        action="store_true",
        help="Require a clean Git worktree before validating the candidate",
    )
    return parser.parse_args()


def validate_archive(
    path: Path,
    *,
    kind: Literal["wheel", "sdist"],
    distribution: str,
) -> None:
    members = archive_members(path, kind)
    for required in REQUIRED_ARCHIVE_MEMBERS[distribution]:
        if kind == "wheel":
            present = required in members
        else:
            present = any(
                member == f"{distribution}-{EXPECTED_VERSION}/src/{required}"
                or member.endswith(f"/src/{required}")
                for member in members
            )
        if not present:
            raise RuntimeError(f"{path.name} is missing required member {required}")
    for member in members:
        normalized = member.replace("\\", "/").lower()
        if normalized.endswith(FORBIDDEN_ARCHIVE_SUFFIXES) or Path(normalized).name in {
            ".env",
            "id_rsa",
        }:
            raise RuntimeError(f"{path.name} contains forbidden sensitive member {member}")


def collect_artifacts(dist_dir: Path) -> list[Artifact]:
    artifacts: list[Artifact] = []
    for distribution in PHASE2_DISTRIBUTIONS:
        wheel_path = find_one(
            sorted(dist_dir.glob(f"{distribution}-{EXPECTED_VERSION}-*.whl")),
            f"{distribution} wheel in {dist_dir}",
        )
        sdist_path = find_one(
            sorted(dist_dir.glob(f"{distribution}-{EXPECTED_VERSION}.tar.gz")),
            f"{distribution} sdist in {dist_dir}",
        )
        validate_archive(wheel_path, kind="wheel", distribution=distribution)
        validate_archive(sdist_path, kind="sdist", distribution=distribution)
        artifacts.extend(
            (
                Artifact(
                    name=wheel_path.name,
                    kind="wheel",
                    path=wheel_path,
                    sha256=sha256_file(wheel_path),
                ),
                Artifact(
                    name=sdist_path.name,
                    kind="sdist",
                    path=sdist_path,
                    sha256=sha256_file(sdist_path),
                ),
            )
        )
    return artifacts


def artifact_for(
    artifacts: list[Artifact],
    distribution: str,
    kind: Literal["wheel", "sdist"],
) -> Path:
    for artifact in artifacts:
        if artifact.kind == kind and artifact.name.startswith(f"{distribution}-"):
            return artifact.path
    raise RuntimeError(f"missing {kind} for {distribution}")


def run_json_example(
    python: Path,
    script: Path,
    *,
    arguments: list[str],
    cwd: Path,
    label: str,
) -> dict[str, object]:
    result = run(
        [str(python), "-I", str(script), *arguments],
        cwd=cwd,
        env=clean_environment(),
    )
    require_success(result, label)
    lines = [line for line in (result.stdout or "").splitlines() if line.strip()]
    if not lines:
        raise RuntimeError(f"{label} produced no JSON output")
    raw_payload: object = json.loads(lines[-1])
    if not isinstance(raw_payload, dict):
        raise RuntimeError(f"{label} did not produce a JSON object")
    return cast(dict[str, object], raw_payload)


def require_bool(value: object, label: str, *, expected: bool) -> None:
    if value is not expected:
        raise RuntimeError(f"{label} must be {expected!r}")


def validate_plugin_probe_result(summary: dict[str, object]) -> None:
    require_bool(summary.get("core_available"), "plugin core_available", expected=False)
    require_bool(summary.get("runtime_available"), "plugin runtime_available", expected=False)
    require_bool(summary.get("utils_available"), "plugin utils_available", expected=False)
    if summary.get("active_session_count_after_close") != 0:
        raise RuntimeError("plugin probe retained an active Mock session after close")
    if summary.get("event_device_id") != "UAV-001":
        raise RuntimeError("plugin probe event did not carry the source device_id")
    if summary.get("state_update_count") != 1:
        raise RuntimeError("plugin probe did not publish exactly one state update")
    device_info = require_mapping(summary.get("device_info"), "plugin device_info")
    if device_info.get("device_id") != "UAV-001":
        raise RuntimeError("plugin probe returned an unexpected device_id")
    if device_info.get("supported_actions") != ["navigation/navigate"]:
        raise RuntimeError("plugin probe returned unexpected supported_actions")
    if device_info.get("supported_services") != ["navigation/get_limits"]:
        raise RuntimeError("plugin probe returned unexpected supported_services")
    if device_info.get("supported_events") != ["mock/diagnostics"]:
        raise RuntimeError("plugin probe returned unexpected supported_events")
    entry_points = require_mapping(summary.get("entry_points"), "plugin entry_points")
    expected_entry_points = {
        "command_platform.adapters.mock": "mock_adapter.adapter:MockAdapter",
        "command_platform.resources.mock_discovery": "mock_adapter.resources:MockDiscovery",
        "command_platform.resources.mock_transport": "mock_adapter.resources:MockTransport",
    }
    if entry_points != expected_entry_points:
        raise RuntimeError(f"plugin probe loaded unexpected entry points: {entry_points!r}")
    require_site_origins(
        summary.get("module_origins"),
        "plugin module origins",
        expected_names={
            "common_geometry_pb2",
            "command_platform_sdk",
            "device_devkit",
            "device_pb2",
            "mock_adapter",
        },
    )
    versions = require_mapping(summary.get("versions"), "plugin versions")
    for package in (
        "command-platform-common-contracts",
        "command-platform-device-contracts",
        "command-platform-device-devkit",
        "command-platform-mock-adapter",
        "command-platform-sdk",
    ):
        if versions.get(package) != EXPECTED_VERSION:
            raise RuntimeError(f"plugin probe reported an unexpected version for {package}")


def require_site_origins(
    value: object,
    label: str,
    *,
    expected_names: set[str],
) -> dict[str, object]:
    origins = require_mapping(value, label)
    if set(origins) != expected_names:
        raise RuntimeError(
            f"{label} names are {sorted(origins)!r}, expected {sorted(expected_names)!r}"
        )
    for name, origin in origins.items():
        rendered = require_str(origin, f"{label}.{name}")
        if not rendered.startswith("site-packages/"):
            raise RuntimeError(f"{label}.{name} was not imported from site-packages")
    return origins


def validate_host_round_trip_result(summary: dict[str, object]) -> None:
    require_bool(
        summary.get("action_endpoint_matching"),
        "host action_endpoint_matching",
        expected=False,
    )
    require_bool(summary.get("utils_available"), "host utils_available", expected=False)
    if summary.get("action_submission_reason") != "NO_MATCHING_ACTION":
        raise RuntimeError("host ActionClient did not report NO_MATCHING_ACTION")
    if summary.get("command_dispatch_count") != 0:
        raise RuntimeError("host example dispatched an unexpected device command")
    if summary.get("device_ids") != ["UAV-001", "UAV-002"]:
        raise RuntimeError("host example returned unexpected device_ids")
    if summary.get("limits_max_speeds") != [2.0, 2.0]:
        raise RuntimeError("host example returned unexpected get_limits replies")
    if summary.get("diagnostics_device_id") != "UAV-001":
        raise RuntimeError("host example diagnostics event carried the wrong device_id")
    if summary.get("offline_reason") != "DEVICE_OFFLINE":
        raise RuntimeError("host example did not reject an offline realtime query")
    if summary.get("offline_snapshot") != {
        "battery_percent": 88.0,
        "connected": False,
        "device_id": "UAV-001",
        "observed_at": 100.0,
        "pose": {"frame_id": "map2", "x": 10.0, "y": 5.0, "z": 0.0},
    }:
        raise RuntimeError("host example lost its offline snapshot")
    if summary.get("snapshots") != {
        "UAV-001": {
            "battery_percent": 90.0,
            "connected": True,
            "device_id": "UAV-001",
            "observed_at": 300.0,
            "pose": {"frame_id": "map2", "x": 20.0, "y": 6.0, "z": 0.0},
        },
        "UAV-002": {
            "battery_percent": 77.0,
            "connected": True,
            "device_id": "UAV-002",
            "observed_at": 101.0,
            "pose": {"frame_id": "map1", "x": 10.0, "y": 10.0, "z": 0.0},
        },
    }:
        raise RuntimeError("host example returned unexpected final device snapshots")
    for field in (
        "runtime_closed",
        "node_closed",
        "session_open_after_runtime_close",
        "transport_closed",
        "discovery_closed",
    ):
        require_bool(summary.get(field), f"host {field}", expected=True)
    if summary.get("active_sessions_after_close") != 0:
        raise RuntimeError("host example retained an active Mock session after close")
    if summary.get("adapter_types") != ["mock_adapter.adapter.MockAdapter"]:
        raise RuntimeError("host example did not load MockAdapter through entry points")
    if summary.get("discovery_type") != "mock_adapter.resources.MockDiscovery":
        raise RuntimeError("host example did not load MockDiscovery through entry points")
    if summary.get("transport_type") != "mock_adapter.resources.MockTransport":
        raise RuntimeError("host example did not load MockTransport through entry points")
    require_site_origins(
        summary.get("module_origins"),
        "host module origins",
        expected_names={
            "common_geometry_pb2",
            "command_platform_sdk",
            "device_devkit",
            "device_manager",
            "device_pb2",
            "mock_adapter",
            "resource_pb2",
        },
    )
    versions = require_mapping(summary.get("versions"), "host versions")
    for package in (
        "command-platform-common-contracts",
        "command-platform-device-contracts",
        "command-platform-device-devkit",
        "command-platform-device-manager",
        "command-platform-mock-adapter",
        "command-platform-resource-contracts",
        "command-platform-sdk",
    ):
        if versions.get(package) != EXPECTED_VERSION:
            raise RuntimeError(f"host example reported an unexpected version for {package}")


def main() -> int:
    args = parse_args()
    try:
        source_identity = git_source_identity(require_clean=bool(args.require_clean))
        with temporary_workspace() as temp_dir:
            temporary_root = Path(temp_dir).resolve()
            if args.dist_dir is None:
                dist_dir = temporary_root / "dist"
                build_distributions(dist_dir)
            else:
                dist_dir = args.dist_dir.expanduser().resolve()
                if not dist_dir.is_dir():
                    raise RuntimeError(f"distribution directory does not exist: {dist_dir}")

            artifacts = collect_artifacts(dist_dir)
            examples_dir = temporary_root / "examples"
            shutil.copytree(ROOT / "examples" / "phase2", examples_dir)
            config_path = examples_dir / "device-manager.yaml"

            plugin_python = create_venv(temporary_root / "plugin-venv")
            install_files(
                plugin_python,
                [artifact_for(artifacts, "command_platform_mock_adapter", "wheel")],
                cwd=temporary_root,
                find_links=dist_dir,
                label="install plugin root with declared dependencies",
            )
            require_installed_workspace(
                plugin_python,
                tuple(name.replace("_", "-") for name in PLUGIN_DISTRIBUTIONS),
                cwd=temporary_root,
                label="Phase 2 plugin environment",
            )
            require_pip_check(
                plugin_python,
                cwd=temporary_root,
                label="Phase 2 plugin pip check",
            )
            plugin_result = run_json_example(
                plugin_python,
                examples_dir / "plugin_probe.py",
                arguments=[],
                cwd=examples_dir,
                label="run plugin-only probe",
            )
            validate_plugin_probe_result(plugin_result)

            host_python = create_venv(temporary_root / "host-venv")
            install_files(
                host_python,
                [
                    artifact_for(artifacts, "command_platform_device_manager", "wheel"),
                    artifact_for(artifacts, "command_platform_mock_adapter", "wheel"),
                ],
                cwd=temporary_root,
                find_links=dist_dir,
                label="install Phase 2 host roots with declared dependencies",
            )
            require_installed_workspace(
                host_python,
                tuple(name.replace("_", "-") for name in PHASE2_DISTRIBUTIONS),
                cwd=temporary_root,
                label="Phase 2 host environment",
            )
            require_pip_check(
                host_python,
                cwd=temporary_root,
                label="Phase 2 host pip check",
            )
            sdist_python = create_venv(temporary_root / "sdist-venv")
            install_files(
                sdist_python,
                [
                    artifact_for(artifacts, distribution, "sdist")
                    for distribution in PHASE2_DISTRIBUTIONS
                ],
                cwd=temporary_root,
                label="install Phase 2 source distributions",
            )
            require_installed_workspace(
                sdist_python,
                tuple(name.replace("_", "-") for name in PHASE2_DISTRIBUTIONS),
                cwd=temporary_root,
                label="Phase 2 sdist environment",
            )
            require_pip_check(
                sdist_python,
                cwd=temporary_root,
                label="Phase 2 sdist pip check",
            )

            with isolated_router() as router:
                host_result = run_json_example(
                    host_python,
                    examples_dir / "host_round_trip.py",
                    arguments=[
                        "--endpoint",
                        router.endpoint,
                        "--config",
                        str(config_path),
                    ],
                    cwd=examples_dir,
                    label="run wheel host round trip",
                )
                validate_host_round_trip_result(host_result)
                sdist_result = run_json_example(
                    sdist_python,
                    examples_dir / "host_round_trip.py",
                    arguments=[
                        "--endpoint",
                        router.endpoint,
                        "--config",
                        str(config_path),
                    ],
                    cwd=examples_dir,
                    label="run sdist host round trip",
                )
                validate_host_round_trip_result(sdist_result)

            plugin_versions = require_mapping(plugin_result.get("versions"), "plugin versions")
            host_versions = require_mapping(host_result.get("versions"), "host versions")
            versions = dict(host_versions)
            for key in ("eclipse-zenoh", "protobuf"):
                versions[key] = plugin_versions[key]
            report: dict[str, object] = {
                "schema_version": 1,
                "source": source_identity,
                "python_version": require_str(
                    plugin_result.get("python_version"),
                    "python_version",
                ),
                "versions": versions,
                "artifacts": [
                    {
                        "name": artifact.name,
                        "kind": artifact.kind,
                        "sha256": artifact.sha256,
                    }
                    for artifact in artifacts
                ],
                "plugin_entry_points": require_mapping(
                    plugin_result.get("entry_points"),
                    "plugin entry points",
                ),
                "module_origins": {
                    "plugin_only_wheels": require_mapping(
                        plugin_result.get("module_origins"),
                        "plugin module origins",
                    ),
                    "host_wheels": require_mapping(
                        host_result.get("module_origins"),
                        "host wheel module origins",
                    ),
                    "host_sdists": require_mapping(
                        sdist_result.get("module_origins"),
                        "host sdist module origins",
                    ),
                },
                "checks": {
                    "d11_plugin_without_core": True,
                    "d11_host_entrypoints_runtime_start_close": True,
                    "d11_sdist_isolated_install": True,
                    "d12_action_write_endpoint_absent": True,
                    "d12_independent_command_count": 0,
                    "metadata_dependency_closure": True,
                },
                "examples": {
                    "plugin_probe": plugin_result,
                    "host_wheel_round_trip": host_result,
                    "host_sdist_round_trip": sdist_result,
                },
            }
            if args.report is not None:
                report_path = args.report.expanduser()
                report_path.parent.mkdir(parents=True, exist_ok=True)
                report_path.write_text(
                    json.dumps(report, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
            print(
                "Phase 2 delivery check passed: "
                f"{len(artifacts)} artifacts, plugin without Core, host entry points, "
                "sdist host round trip, and zero Action write endpoints."
            )
    except (OSError, RuntimeError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
