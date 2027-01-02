#!/usr/bin/env python3
"""Verify inspection example wheel/sdist delivery in isolated external environments."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import zipfile
from email.parser import Parser
from email.policy import compat32
from pathlib import Path
from typing import Literal, cast

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.check_contract_install import (  # noqa: E402
    EXPECTED_VERSION,
    FORBIDDEN_ARCHIVE_SUFFIXES,
    Artifact,
    archive_members,
    build_distributions,
    build_wheel_from_sdist,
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
    run_json_program,
    sha256_file,
    temporary_workspace,
    wheel_record_paths,
)

SERVER_DISTRIBUTION = "command-platform-inspection-server"
SERVER_ARTIFACT_PREFIX = "command_platform_inspection_server"
CONTRACTS_DISTRIBUTION = "command-platform-inspection-contracts"
CONTRACTS_ARTIFACT_PREFIX = "command_platform_inspection_contracts"

PUBLIC_WORKSPACE_CLOSURE = (
    "command-platform-behavior-tree",
    "command-platform-common-contracts",
    "command-platform-device-bt-nodes",
    "command-platform-device-contracts",
    "command-platform-inspection-contracts",
    "command-platform-inspection-server",
    "command-platform-sdk",
)
SERVER_DEPENDENCIES = {
    "command-platform-behavior-tree": "==0.1.0",
    "command-platform-common-contracts": "==0.1.0",
    "command-platform-device-bt-nodes": "==0.1.0",
    "command-platform-device-contracts": "==0.1.0",
    "command-platform-inspection-contracts": "==0.1.0",
    "command-platform-sdk": "==0.1.0",
    "py-trees": "==2.3.0",
}
CONTRACTS_DEPENDENCIES = {
    "command-platform-common-contracts": "==0.1.0",
    "command-platform-sdk": "==0.1.0",
    "protobuf": "==7.37.1",
}
SERVER_ARCHIVE_MEMBERS = (
    "inspection_server/__init__.py",
    "inspection_server/__main__.py",
    "inspection_server/config.py",
    "inspection_server/inspection-server.json",
    "inspection_server/inspection-tree.xml",
    "inspection_server/py.typed",
    "inspection_server/server.py",
)
CONTRACTS_ARCHIVE_MEMBERS = (
    "command_platform/inspection/__init__.py",
    "command_platform/inspection/__init__.pyi",
    "command_platform/inspection/py.typed",
    "command_platform/inspection/v1/__init__.py",
    "command_platform/inspection/v1/__init__.pyi",
    "command_platform/inspection/v1/bindings.py",
    "command_platform/inspection/v1/inspection_pb2.py",
    "command_platform/inspection/v1/inspection_pb2.pyi",
)
CONTRACTS_PROTO_SOURCE = "command_platform/inspection/v1/inspection.proto"

PROBE_PROGRAM = """\
import asyncio
import json
import platform
import sys
from importlib.resources import files
from importlib.metadata import requires, version
from importlib.util import find_spec
from pathlib import Path

import command_platform_behavior_tree as behavior_tree
import command_platform_device_bt_nodes
import command_platform_sdk as sdk
import inspection_server
import py_trees
import zenoh
from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform.inspection.v1 import bindings, inspection_pb2
from inspection_server import InspectionServer, InspectionServerSettings
from inspection_server.__main__ import parse_args


def site_relative(path: Path) -> str:
    parts = path.resolve().parts
    index = parts.index("site-packages")
    return "/".join(parts[index:])


expected_versions = {
    "command-platform-behavior-tree": "0.1.0",
    "command-platform-common-contracts": "0.1.0",
    "command-platform-device-bt-nodes": "0.1.0",
    "command-platform-device-contracts": "0.1.0",
    "command-platform-inspection-contracts": "0.1.0",
    "command-platform-inspection-server": "0.1.0",
    "command-platform-sdk": "0.1.0",
    "protobuf": "7.37.1",
    "py_trees": "2.3.0",
    "eclipse-zenoh": "1.10.2",
}
for distribution, expected in expected_versions.items():
    assert version(distribution) == expected, (distribution, version(distribution))

assert set(requires("command-platform-inspection-contracts") or []) == {
    "command-platform-common-contracts==0.1.0",
    "command-platform-sdk==0.1.0",
    "protobuf==7.37.1",
}
assert set(requires("command-platform-inspection-server") or []) == {
    "command-platform-behavior-tree==0.1.0",
    "command-platform-common-contracts==0.1.0",
    "command-platform-device-bt-nodes==0.1.0",
    "command-platform-device-contracts==0.1.0",
    "command-platform-inspection-contracts==0.1.0",
    "command-platform-sdk==0.1.0",
    "py-trees==2.3.0",
}

for forbidden in (
    "builtin_tasks",
    "command_platform.builtin_tasks",
    "command_platform.examples",
    "command_platform.resources",
    "command_platform.tasks",
    "command_platform_action_utils",
    "command_platform_runtime",
    "command_platform_spatial",
    "device_devkit",
    "device_manager",
    "mock_adapter",
    "command_platform_resource_bt_nodes",
    "resource_manager",
    "task_control",
    "task_devkit",
    "web_gateway",
):
    assert find_spec(forbidden) is None, forbidden

managed_modules = {
    "command_platform_behavior_tree": behavior_tree,
    "command_platform_device_bt_nodes": command_platform_device_bt_nodes,
    "command_platform_sdk": sdk,
    "inspection_server": inspection_server,
    "py_trees": py_trees,
    "zenoh": zenoh,
}
origins = {
    name: site_relative(Path(module.__file__))
    for name, module in managed_modules.items()
}
origins["command_platform.inspection"] = site_relative(
    Path(inspection_pb2.__file__)
)
origins["command_platform.common"] = site_relative(Path(geometry_pb2.__file__))
origins["command_platform.devices"] = site_relative(Path(navigation_pb2.__file__))

first = geometry_pb2.Position(
    local=geometry_pb2.LocalPosition(frame_id="map2", x=10.25, y=5.0, z=0.0)
)
installed_tree = Path(str(files("inspection_server").joinpath("inspection-tree.xml")))
assert installed_tree.is_file()
assert "<BehaviorTrees" in installed_tree.read_text(encoding="utf-8")
goal = inspection_pb2.InspectionGoal(
    header=task_pb2.TaskHeader(task_id="external-delivery"),
    device_id="UAV-001",
    first=first,
    behavior_tree_url=str(installed_tree),
)
assert inspection_pb2.InspectionGoal.FromString(goal.SerializeToString()) == goal
assert not goal.HasField("second")
assert goal.behavior_tree_url == str(installed_tree)
assert bindings.INSPECTION_EXECUTE_UID == "inspection/execute"
assert bindings.INSPECTION_EXECUTE_SPEC.contract == (
    "command_platform.inspection.v1.Inspection.Execute"
)
assert InspectionServer.__module__ == "inspection_server.server"
assert InspectionServerSettings().max_concurrent_goals == 4
assert parse_args(["--endpoint", "tcp/127.0.0.1:7447"]).endpoint == "tcp/127.0.0.1:7447"
assert (
    parse_args(
        ["--endpoint", "tcp/127.0.0.1:7447", "--xml", str(installed_tree)]
    ).xml
    == installed_tree
)

for entry in sys.path:
    normalized = entry.replace("\\\\", "/")
    assert not normalized.endswith(
        (
            "/applications/inspection/contracts/src",
            "/applications/inspection/server/src",
            "/middleware/sdk/src",
            "/modules/common/behavior_tree/src",
            "/modules/common/contracts/src",
            "/modules/device_manager/bt_nodes/src",
            "/modules/device_manager/contracts/src",
        )
    )

print(
    json.dumps(
        {
            "module_origins": origins,
            "packaged_behavior_tree": site_relative(installed_tree),
            "python_version": platform.python_version(),
            "versions": expected_versions,
        },
        sort_keys=True,
    )
)
"""

INSTALLED_XML_PROBE = """\
import json
from importlib.resources import files
from pathlib import Path

resource = files("inspection_server").joinpath("inspection-tree.xml")
path = Path(str(resource)).resolve()
assert path.is_file()
parts = path.parts
index = parts.index("site-packages")
print(
    json.dumps(
        {
            "origin": "/".join(parts[index:]),
            "path": str(path),
        },
        sort_keys=True,
    )
)
"""

EXTERNAL_MATCH_PROBE = """\
import asyncio
import json
import sys

from command_platform.inspection.v1.bindings import (
    INSPECTION_EXECUTE_SPEC,
    INSPECTION_EXECUTE_UID,
)
from command_platform_sdk import Node, client_session_config, open_session


async def run(endpoint: str) -> bool:
    session = await open_session(client_session_config(endpoint))
    try:
        async with Node("inspection-external-probe", session) as node:
            client = node.create_action_client(
                INSPECTION_EXECUTE_UID,
                INSPECTION_EXECUTE_SPEC,
            )
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 5.0
            while not client.is_matching:
                if loop.time() >= deadline:
                    raise TimeoutError("external inspection server did not become visible")
                await asyncio.sleep(0.01)
            return client.is_matching
    finally:
        if not session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            session.close()  # pyright: ignore[reportUnknownMemberType]


print(json.dumps({"root_matching": asyncio.run(run(sys.argv[1]))}, sort_keys=True))
"""


def parse_args() -> argparse.Namespace:
    """Parse artifact, report, and clean-source options."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dist-dir",
        type=Path,
        default=None,
        help="Reuse an existing directory containing all workspace distributions",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="Optional path for a sanitized inspection delivery manifest",
    )
    parser.add_argument(
        "--require-clean",
        action="store_true",
        help="Require a clean Git worktree before validating the candidate",
    )
    return parser.parse_args()


def _validate_archive(
    path: Path,
    *,
    kind: Literal["wheel", "sdist"],
    distribution: str,
    required_members: tuple[str, ...],
    proto_source: str | None = None,
) -> None:
    members = archive_members(path, kind)
    for required in required_members:
        present = (
            required in members
            if kind == "wheel"
            else any(member.endswith(f"/src/{required}") for member in members)
        )
        if not present:
            raise RuntimeError(f"{path.name} is missing required member {required}")
    if (
        proto_source is not None
        and kind == "sdist"
        and not any(member.endswith(f"/proto/{proto_source}") for member in members)
    ):
        raise RuntimeError(f"{path.name} is missing required Proto source {proto_source}")
    for member in members:
        normalized = member.replace("\\", "/").lower()
        if normalized.endswith(FORBIDDEN_ARCHIVE_SUFFIXES) or Path(normalized).name in {
            ".env",
            "id_rsa",
        }:
            raise RuntimeError(f"{path.name} contains forbidden sensitive member {member}")
    if distribution == CONTRACTS_DISTRIBUTION and kind == "wheel":
        owned = wheel_record_paths(path)
        foreign = sorted(
            member for member in owned if not member.startswith("command_platform/inspection/")
        )
        if foreign:
            raise RuntimeError(f"{path.name} owns foreign members: {foreign!r}")
    if distribution == SERVER_DISTRIBUTION and kind == "wheel":
        owned = wheel_record_paths(path)
        foreign = sorted(member for member in owned if not member.startswith("inspection_server/"))
        if foreign:
            raise RuntimeError(f"{path.name} owns foreign members: {foreign!r}")


def _validate_wheel_metadata(
    path: Path,
    *,
    distribution: str,
    expected_dependencies: dict[str, str],
) -> None:
    try:
        with zipfile.ZipFile(path) as archive:
            metadata_members = sorted(
                name
                for name in archive.namelist()
                if name.count("/") == 1 and name.endswith(".dist-info/METADATA")
            )
            if len(metadata_members) != 1:
                raise RuntimeError(f"{path.name} must contain exactly one METADATA member")
            raw_metadata = archive.read(metadata_members[0])
    except (OSError, zipfile.BadZipFile) as exc:
        raise RuntimeError(f"cannot read {path.name} metadata: {exc}") from exc
    metadata = Parser(policy=compat32).parsestr(raw_metadata.decode("utf-8"))
    if metadata.get("Name") != distribution:
        raise RuntimeError(f"{path.name} has unexpected Name metadata")
    if metadata.get("Version") != EXPECTED_VERSION:
        raise RuntimeError(f"{path.name} has unexpected Version metadata")
    requirements = [Requirement(raw) for raw in metadata.get_all("Requires-Dist", [])]
    actual = {
        str(canonicalize_name(requirement.name)): str(requirement.specifier)
        for requirement in requirements
    }
    if actual != expected_dependencies:
        raise RuntimeError(
            f"{path.name} dependencies are {actual!r}, expected {expected_dependencies!r}"
        )


def _artifact(path: Path, *, kind: Literal["wheel", "sdist"]) -> Artifact:
    return Artifact(
        name=path.name,
        kind=kind,
        path=path,
        sha256=sha256_file(path),
    )


def _collect_new_artifacts(dist_dir: Path) -> tuple[Artifact, Artifact, Artifact, Artifact]:
    server_wheel = find_one(
        sorted(dist_dir.glob(f"{SERVER_ARTIFACT_PREFIX}-{EXPECTED_VERSION}-*.whl")),
        f"{SERVER_DISTRIBUTION} wheel in {dist_dir}",
    )
    server_sdist = find_one(
        sorted(dist_dir.glob(f"{SERVER_ARTIFACT_PREFIX}-{EXPECTED_VERSION}.tar.gz")),
        f"{SERVER_DISTRIBUTION} sdist in {dist_dir}",
    )
    contracts_wheel = find_one(
        sorted(dist_dir.glob(f"{CONTRACTS_ARTIFACT_PREFIX}-{EXPECTED_VERSION}-*.whl")),
        f"{CONTRACTS_DISTRIBUTION} wheel in {dist_dir}",
    )
    contracts_sdist = find_one(
        sorted(dist_dir.glob(f"{CONTRACTS_ARTIFACT_PREFIX}-{EXPECTED_VERSION}.tar.gz")),
        f"{CONTRACTS_DISTRIBUTION} sdist in {dist_dir}",
    )
    _validate_archive(
        server_wheel,
        kind="wheel",
        distribution=SERVER_DISTRIBUTION,
        required_members=SERVER_ARCHIVE_MEMBERS,
    )
    _validate_archive(
        server_sdist,
        kind="sdist",
        distribution=SERVER_DISTRIBUTION,
        required_members=SERVER_ARCHIVE_MEMBERS,
    )
    _validate_archive(
        contracts_wheel,
        kind="wheel",
        distribution=CONTRACTS_DISTRIBUTION,
        required_members=CONTRACTS_ARCHIVE_MEMBERS,
    )
    _validate_archive(
        contracts_sdist,
        kind="sdist",
        distribution=CONTRACTS_DISTRIBUTION,
        required_members=CONTRACTS_ARCHIVE_MEMBERS,
        proto_source=CONTRACTS_PROTO_SOURCE,
    )
    _validate_wheel_metadata(
        server_wheel,
        distribution=SERVER_DISTRIBUTION,
        expected_dependencies=SERVER_DEPENDENCIES,
    )
    _validate_wheel_metadata(
        contracts_wheel,
        distribution=CONTRACTS_DISTRIBUTION,
        expected_dependencies=CONTRACTS_DEPENDENCIES,
    )
    return (
        _artifact(server_wheel, kind="wheel"),
        _artifact(server_sdist, kind="sdist"),
        _artifact(contracts_wheel, kind="wheel"),
        _artifact(contracts_sdist, kind="sdist"),
    )


def _find_closure_wheel(dist_dir: Path, distribution: str) -> Path:
    prefix = distribution.replace("-", "_")
    return find_one(
        sorted(dist_dir.glob(f"{prefix}-{EXPECTED_VERSION}-*.whl")),
        f"{distribution} wheel in {dist_dir}",
    )


def _validate_probe(summary: dict[str, object], *, label: str) -> None:
    versions = require_mapping(summary.get("versions"), f"{label} versions")
    expected_versions = {
        "command-platform-behavior-tree": "0.1.0",
        "command-platform-common-contracts": "0.1.0",
        "command-platform-device-bt-nodes": "0.1.0",
        "command-platform-device-contracts": "0.1.0",
        "command-platform-inspection-contracts": "0.1.0",
        "command-platform-inspection-server": "0.1.0",
        "command-platform-sdk": "0.1.0",
        "protobuf": "7.37.1",
        "py_trees": "2.3.0",
        "eclipse-zenoh": "1.10.2",
    }
    if versions != expected_versions:
        raise RuntimeError(f"{label} versions are {versions!r}")
    origins = require_mapping(summary.get("module_origins"), f"{label} module origins")
    expected_origins = {
        "command_platform.inspection",
        "command_platform.common",
        "command_platform.devices",
        "command_platform_behavior_tree",
        "command_platform_device_bt_nodes",
        "command_platform_sdk",
        "inspection_server",
        "py_trees",
        "zenoh",
    }
    if set(origins) != expected_origins:
        raise RuntimeError(f"{label} module origins are {sorted(origins)!r}")
    for name, raw_origin in origins.items():
        origin = require_str(raw_origin, f"{label} origin {name}")
        if not origin.startswith("site-packages/"):
            raise RuntimeError(f"{label} module {name} did not import from site-packages")
    require_str(summary.get("python_version"), f"{label} python_version")
    packaged_tree = require_str(
        summary.get("packaged_behavior_tree"),
        f"{label} packaged_behavior_tree",
    )
    if packaged_tree != "site-packages/inspection_server/inspection-tree.xml":
        raise RuntimeError(f"{label} packaged behavior tree is {packaged_tree!r}")


def _install_probe(
    *,
    python: Path,
    local_wheels: list[Path],
    dist_dir: Path,
    temporary_root: Path,
    label: str,
) -> dict[str, object]:
    install_files(
        python,
        local_wheels,
        cwd=temporary_root,
        find_links=dist_dir,
        label=f"{label} isolated install",
    )
    require_installed_workspace(
        python,
        PUBLIC_WORKSPACE_CLOSURE,
        cwd=temporary_root,
        label=f"{label} workspace closure",
    )
    require_pip_check(python, cwd=temporary_root, label=f"{label} pip check")
    summary = run_json_program(
        python,
        PROBE_PROGRAM,
        cwd=temporary_root,
        label=f"{label} installed example probe",
    )
    _validate_probe(summary, label=label)
    return summary


def _wait_ready(
    *,
    ready_file: Path,
    process: subprocess.Popen[bytes],
    log_path: Path,
    timeout_s: float = 15.0,
) -> dict[str, object]:
    deadline = time.monotonic() + timeout_s
    while not ready_file.is_file():
        if process.poll() is not None:
            detail = log_path.read_text(encoding="utf-8", errors="replace")
            raise RuntimeError(
                f"external inspection server exited with status {process.returncode}:\n{detail}"
            )
        if time.monotonic() >= deadline:
            detail = log_path.read_text(encoding="utf-8", errors="replace")
            raise RuntimeError(f"external inspection server did not become ready:\n{detail}")
        time.sleep(0.02)
    raw: object = json.loads(ready_file.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise RuntimeError("external inspection readiness marker must be a JSON object")
    return cast(dict[str, object], raw)


def _stop_process(process: subprocess.Popen[bytes], *, log_path: Path) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5.0)
            raise RuntimeError("external inspection server did not stop gracefully") from None
    if process.returncode != 0:
        detail = log_path.read_text(encoding="utf-8", errors="replace")
        raise RuntimeError(f"external inspection server returned {process.returncode}:\n{detail}")


def _exercise_external_start(
    python: Path,
    *,
    temporary_root: Path,
    endpoint: str,
) -> dict[str, object]:
    temporary_root.mkdir(parents=True, exist_ok=True)
    ready_file = temporary_root / "external-ready.json"
    log_path = temporary_root / "external-server.log"
    installed_xml_probe = run_json_program(
        python,
        INSTALLED_XML_PROBE,
        cwd=temporary_root,
        label="installed inspection XML probe",
    )
    installed_xml = require_str(
        installed_xml_probe.get("path"),
        "installed inspection XML path",
    )
    installed_xml_origin = require_str(
        installed_xml_probe.get("origin"),
        "installed inspection XML origin",
    )
    if not installed_xml_origin.startswith("site-packages/inspection_server/"):
        raise RuntimeError(
            f"installed inspection XML resolved outside site-packages: {installed_xml_origin!r}"
        )
    environment = clean_environment()
    environment.pop("ZENOH_CONFIG", None)
    with log_path.open("wb") as log_handle:
        process = subprocess.Popen(
            [
                str(python),
                "-I",
                "-m",
                "inspection_server",
                "--endpoint",
                endpoint,
                "--xml",
                installed_xml,
                "--ready-file",
                str(ready_file),
            ],
            cwd=temporary_root,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
        try:
            ready = _wait_ready(
                ready_file=ready_file,
                process=process,
                log_path=log_path,
            )
            match = run_json_program(
                python,
                EXTERNAL_MATCH_PROBE,
                cwd=temporary_root,
                label="external inspection server matching probe",
                arguments=(endpoint,),
            )
            if match != {"root_matching": True}:
                raise RuntimeError(f"external inspection matching probe returned {match!r}")
        finally:
            _stop_process(process, log_path=log_path)
    return {
        "outside_repository_cwd": True,
        "packaged_xml_origin": installed_xml_origin,
        "packaged_xml_used": True,
        "pid_present": isinstance(ready.get("pid"), int),
        "root_matching": True,
        "ready_action_uid": ready.get("action_uid"),
    }


def _verify_missing_dependency_negative(
    *,
    server_wheel: Artifact,
    temporary_root: Path,
) -> dict[str, object]:
    python = create_venv(temporary_root / "missing-dependency-venv")
    install_files(
        python,
        [server_wheel.path],
        cwd=temporary_root,
        label="missing-dependency negative install",
        no_deps=True,
    )
    result = subprocess.run(
        [str(python), "-I", "-c", "import inspection_server"],
        cwd=temporary_root,
        env=clean_environment(),
        capture_output=True,
        text=True,
        check=False,
    )
    output = (result.stdout or "") + (result.stderr or "")
    if result.returncode == 0 or "No module named" not in output:
        raise RuntimeError("missing-dependency negative unexpectedly imported inspection_server")
    return {
        "exit_code_nonzero": True,
        "missing_dependency_reported": True,
    }


def main() -> int:
    """Build or reuse candidate artifacts and verify both inspection delivery paths."""
    args = parse_args()
    try:
        source_identity = git_source_identity(require_clean=bool(args.require_clean))
        with temporary_workspace() as temp_dir:
            temporary_root = Path(temp_dir)
            if args.dist_dir is None:
                dist_dir = temporary_root / "dist"
                build_distributions(dist_dir)
            else:
                dist_dir = cast(Path, args.dist_dir).expanduser().resolve()

            server_wheel, server_sdist, contracts_wheel, contracts_sdist = _collect_new_artifacts(
                dist_dir
            )
            rebuilt_root = temporary_root / "rebuild-root"
            rebuilt_server = build_wheel_from_sdist(
                server_sdist.path,
                out_dir=rebuilt_root / "server",
                cwd=temporary_root,
            )
            rebuilt_contracts = build_wheel_from_sdist(
                contracts_sdist.path,
                out_dir=rebuilt_root / "contracts",
                cwd=temporary_root,
            )
            _validate_archive(
                rebuilt_server,
                kind="wheel",
                distribution=SERVER_DISTRIBUTION,
                required_members=SERVER_ARCHIVE_MEMBERS,
            )
            _validate_archive(
                rebuilt_contracts,
                kind="wheel",
                distribution=CONTRACTS_DISTRIBUTION,
                required_members=CONTRACTS_ARCHIVE_MEMBERS,
            )
            _validate_wheel_metadata(
                rebuilt_server,
                distribution=SERVER_DISTRIBUTION,
                expected_dependencies=SERVER_DEPENDENCIES,
            )
            _validate_wheel_metadata(
                rebuilt_contracts,
                distribution=CONTRACTS_DISTRIBUTION,
                expected_dependencies=CONTRACTS_DEPENDENCIES,
            )

            other_wheels = [
                _find_closure_wheel(dist_dir, distribution)
                for distribution in PUBLIC_WORKSPACE_CLOSURE
                if distribution not in {SERVER_DISTRIBUTION, CONTRACTS_DISTRIBUTION}
            ]
            wheel_python = create_venv(temporary_root / "wheel-venv")
            wheel_probe = _install_probe(
                python=wheel_python,
                local_wheels=[
                    server_wheel.path,
                    contracts_wheel.path,
                    *other_wheels,
                ],
                dist_dir=dist_dir,
                temporary_root=temporary_root,
                label="wheel",
            )
            sdist_python = create_venv(temporary_root / "sdist-venv")
            sdist_probe = _install_probe(
                python=sdist_python,
                local_wheels=[rebuilt_server, rebuilt_contracts, *other_wheels],
                dist_dir=dist_dir,
                temporary_root=temporary_root,
                label="sdist-rebuilt",
            )

            with isolated_router() as router:
                external_wheel = _exercise_external_start(
                    wheel_python,
                    temporary_root=temporary_root / "wheel-external",
                    endpoint=router.endpoint,
                )
                external_sdist = _exercise_external_start(
                    sdist_python,
                    temporary_root=temporary_root / "sdist-external",
                    endpoint=router.endpoint,
                )

            negative = _verify_missing_dependency_negative(
                server_wheel=server_wheel,
                temporary_root=temporary_root,
            )
            report: dict[str, object] = {
                "schema_version": 1,
                "source": source_identity,
                "artifacts": [
                    {
                        "distribution": SERVER_DISTRIBUTION,
                        "kind": server_wheel.kind,
                        "name": server_wheel.name,
                        "sha256": server_wheel.sha256,
                    },
                    {
                        "distribution": SERVER_DISTRIBUTION,
                        "kind": server_sdist.kind,
                        "name": server_sdist.name,
                        "sha256": server_sdist.sha256,
                    },
                    {
                        "distribution": CONTRACTS_DISTRIBUTION,
                        "kind": contracts_wheel.kind,
                        "name": contracts_wheel.name,
                        "sha256": contracts_wheel.sha256,
                    },
                    {
                        "distribution": CONTRACTS_DISTRIBUTION,
                        "kind": contracts_sdist.kind,
                        "name": contracts_sdist.name,
                        "sha256": contracts_sdist.sha256,
                    },
                ],
                "rebuilt_sdist_wheels": [
                    {
                        "name": rebuilt_server.name,
                        "sha256": sha256_file(rebuilt_server),
                    },
                    {
                        "name": rebuilt_contracts.name,
                        "sha256": sha256_file(rebuilt_contracts),
                    },
                ],
                "public_workspace_closure_wheels": [
                    {
                        "name": path.name,
                        "sha256": sha256_file(path),
                    }
                    for path in [*other_wheels, contracts_wheel.path, server_wheel.path]
                ],
                "probes": {
                    "wheel": wheel_probe,
                    "sdist_rebuilt_wheel": sdist_probe,
                },
                "external_start": {
                    "wheel": external_wheel,
                    "sdist_rebuilt_wheel": external_sdist,
                },
                "negative": negative,
                "checks": {
                    "exact_dependency_metadata": True,
                    "packaged_behavior_tree_in_wheel_and_sdist": True,
                    "only_public_workspace_closure": True,
                    "no_business_core_packages": True,
                    "wheel_installed_outside_repository": True,
                    "sdist_rebuilt_and_installed_outside_repository": True,
                    "external_wheel_server_match": True,
                    "external_sdist_server_match": True,
                    "missing_dependency_negative": True,
                },
            }
            if args.report is not None:
                report_path = cast(Path, args.report).expanduser()
                report_path.parent.mkdir(parents=True, exist_ok=True)
                report_path.write_text(
                    json.dumps(report, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
            print(
                "Inspection delivery check passed: contracts and example server wheels "
                "and sdist-rebuilt wheels installed and started outside the repository "
                "with only the public workspace closure."
            )
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
