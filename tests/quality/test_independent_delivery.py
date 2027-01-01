"""Static delivery-boundary checks for the standalone Phase 1 examples."""

from __future__ import annotations

import ast
import io
import tarfile
import zipfile
from pathlib import Path

import pytest
from scripts.check_contract_install import (
    EXPECTED_VERSION,
    REQUIRED_ARCHIVE_MEMBERS,
    REQUIRED_SDIST_PROTO_MEMBERS,
    validate_archive,
    validate_contract_record_ownership,
    validate_standard_result,
    wheel_record_paths,
)

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples" / "phase1"
INSPECTION_SERVER = ROOT / "applications" / "inspection" / "server" / "src"

pytestmark = pytest.mark.unit


def _import_roots(path: Path) -> set[str]:
    """Return top-level imported module roots for one Python source file."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".", 1)[0])
    return roots


def _call_attributes(path: Path) -> set[str]:
    """Return attribute names invoked by one Python source file."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }


def test_standard_example_depends_only_on_sdk_and_contracts() -> None:
    """I01: the standard example imports no optional utility, Core, or test helpers."""
    path = EXAMPLES / "standard_round_trip.py"
    roots = _import_roots(path)
    assert "command_platform_sdk" in roots
    assert "command_platform" in roots
    assert "command_platform_contracts" not in roots
    assert "command_platform_action_utils" not in roots
    assert "command_platform_spatial" not in roots
    assert "command_platform_utils" not in roots
    assert "tests" not in roots
    assert "device_manager" not in roots
    assert "task_control" not in roots
    assert {"send_goal", "result"} <= _call_attributes(path)


def test_preemption_example_adds_action_utils_only_for_server() -> None:
    """I02: the preemption example keeps the ActionClient flow and adds action-utils."""
    standard = EXAMPLES / "standard_round_trip.py"
    preemption = EXAMPLES / "preemptible_round_trip.py"
    roots = _import_roots(preemption)
    assert "command_platform_action_utils" in roots
    assert "command_platform" in roots
    assert "command_platform_contracts" not in roots
    assert "command_platform_spatial" not in roots
    assert "command_platform_utils" not in roots
    assert "tests" not in roots
    assert "device_manager" not in roots
    assert "task_control" not in roots
    assert "ActionClient" in preemption.read_text(encoding="utf-8")
    assert "SimpleActionServer" in preemption.read_text(encoding="utf-8")
    assert {"send_goal", "result"} <= _call_attributes(preemption)
    assert {"send_goal", "result"} <= _call_attributes(standard)


def test_inspection_example_imports_only_public_application_boundaries() -> None:
    """The standalone inspection server uses no Core, tests, Mock, or workspace paths."""
    roots: set[str] = set()
    for path in sorted(INSPECTION_SERVER.rglob("*.py")):
        roots.update(_import_roots(path))
    assert roots <= {
        "__future__",
        "argparse",
        "asyncio",
        "collections",
        "dataclasses",
        "importlib",
        "inspection_server",
        "json",
        "math",
        "os",
        "pathlib",
        "py_trees",
        "signal",
        "types",
        "typing",
        "command_platform",
        "command_platform_behavior_tree",
        "command_platform_sdk",
    }
    assert "device_manager" not in roots
    assert "mock_adapter" not in roots
    assert "resource_manager" not in roots
    assert "tests" not in roots


def test_sdist_archive_must_include_contract_proto_sources(tmp_path: Path) -> None:
    """Each contract sdist retains the complete Proto source for its domain."""
    distribution = "command_platform_common_contracts"
    archive_root = f"{distribution}-{EXPECTED_VERSION}"
    members = {
        f"{archive_root}/src/{member}" for member in REQUIRED_ARCHIVE_MEMBERS[distribution]
    } | {f"{archive_root}/proto/{member}" for member in REQUIRED_SDIST_PROTO_MEMBERS[distribution]}

    def write_archive(path: Path, names: set[str]) -> None:
        with tarfile.open(path, "w:gz") as archive:
            for name in sorted(names):
                info = tarfile.TarInfo(name)
                archive.addfile(info, io.BytesIO())

    valid = tmp_path / "valid.tar.gz"
    write_archive(valid, members)
    validate_archive(valid, kind="sdist", distribution=distribution)

    missing = tmp_path / "missing-proto.tar.gz"
    write_archive(
        missing,
        {name for name in members if not name.endswith("/task.proto")},
    )
    with pytest.raises(RuntimeError, match=r"missing required Proto source .*task\.proto"):
        validate_archive(missing, kind="sdist", distribution=distribution)

    foreign = tmp_path / "foreign-domain.tar.gz"
    write_archive(
        foreign,
        members | {f"{archive_root}/src/command_platform/devices/v1/device_pb2.py"},
    )
    with pytest.raises(RuntimeError, match="foreign contract namespace member"):
        validate_archive(foreign, kind="sdist", distribution=distribution)


def _write_record_wheel(path: Path, distribution: str, members: set[str]) -> None:
    dist_info = f"{distribution}-0.1.0.dist-info"
    all_members = {*members, f"{dist_info}/METADATA"}
    record_name = f"{dist_info}/RECORD"
    records = [*sorted(all_members), record_name]
    with zipfile.ZipFile(path, "w") as archive:
        for member in sorted(all_members):
            archive.writestr(member, b"")
        archive.writestr(
            record_name,
            "".join(f"{member},,\n" for member in records),
        )


def test_contract_wheel_records_have_disjoint_domain_ownership(tmp_path: Path) -> None:
    """Contract RECORD files own only their domain and cannot overwrite each other."""
    common = tmp_path / "common.whl"
    device = tmp_path / "device.whl"
    _write_record_wheel(
        common,
        "command_platform_common_contracts",
        {"command_platform/common/v1/geometry_pb2.py"},
    )
    _write_record_wheel(
        device,
        "command_platform_device_contracts",
        {"command_platform/devices/v1/device_pb2.py"},
    )
    assert wheel_record_paths(common) == frozenset({"command_platform/common/v1/geometry_pb2.py"})
    counts = validate_contract_record_ownership(
        {
            "command_platform_common_contracts": common,
            "command_platform_device_contracts": device,
        }
    )
    assert counts == {
        "command_platform_common_contracts": 1,
        "command_platform_device_contracts": 1,
    }

    foreign = tmp_path / "foreign.whl"
    _write_record_wheel(
        foreign,
        "command_platform_device_contracts",
        {"command_platform/common/v1/geometry_pb2.py"},
    )
    with pytest.raises(RuntimeError, match="outside 'command_platform/devices/'"):
        validate_contract_record_ownership({"command_platform_device_contracts": foreign})


def _standard_summary(feedback: list[int]) -> dict[str, object]:
    """Build one successful standard-example summary for validator tests."""
    return {
        "action_done": 3,
        "action_feedback": feedback,
        "action_status": "SUCCEEDED",
        "live_sequence": 2,
        "service_reply": "pong:delivery",
    }


@pytest.mark.parametrize("feedback", [[], [3], [2, 3], [1, 2, 3]])
def test_standard_delivery_accepts_lossy_action_feedback(feedback: list[int]) -> None:
    """LIVE Action feedback may be absent or arrive as any ordered subset."""
    validate_standard_result(_standard_summary(feedback))


@pytest.mark.parametrize("feedback", [[0], [4], [1, 1], [3, 2], [1, 4]])
def test_standard_delivery_rejects_invalid_action_feedback(feedback: list[int]) -> None:
    """Observed feedback must remain in range without duplicates or reordering."""
    with pytest.raises(RuntimeError, match="ordered subset"):
        validate_standard_result(_standard_summary(feedback))
