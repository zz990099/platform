"""Real and negative coverage for logical-path Proto migration checks."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from scripts import check_action_options, check_protos

ROOT = Path(__file__).resolve().parents[2]
EXPECTED_PROTO_MODULES = (
    "middleware/sdk/proto",
    "modules/common/contracts/proto",
    "modules/device_manager/contracts/proto",
    "modules/resource_manager/contracts/proto",
    "modules/task_control/contracts/proto",
    "modules/task_control/tasks/builtin/contracts/proto",
    "modules/web_gateway/contracts/proto",
    "applications/inspection/contracts/proto",
    "examples/phase1/contracts/proto",
    "modules/device_manager/adapters/mock/proto",
)

pytestmark = pytest.mark.unit


def _git(repo: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", *arguments],
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _descriptor_set(repo: Path, output: Path) -> Path:
    result = subprocess.run(
        ["buf", "build", str(repo), "--as-file-descriptor-set", "-o", str(output)],
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return output


def test_real_proto_inventory_and_descriptors_cover_every_logical_file(tmp_path: Path) -> None:
    """Current modules and descriptors map every source file by logical path."""
    inventories = check_protos.inventory_proto_modules(ROOT)
    assert [inventory.module for inventory in inventories] == list(EXPECTED_PROTO_MODULES)
    logical = {name for inventory in inventories for name in inventory.files}
    assert len(logical) == 17
    descriptors = check_protos.descriptor_inventory(
        ROOT,
        logical,
        temporary_root=tmp_path,
    )
    assert logical <= set(descriptors.files)
    assert (
        "command_platform.devices.v1.Navigation"
        in descriptors.files["command_platform/devices/v1/navigation.proto"]
    )
    assert (
        "command_platform.web.v1.GatewayEvent"
        in descriptors.files["command_platform/web/v1/gateway.proto"]
    )


def test_proto_module_move_is_compared_and_field_deletion_fails(tmp_path: Path) -> None:
    """Changing module roots cannot skip FILE comparison of the moved logical file."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Fixture")
    _git(repo, "config", "user.email", "fixture@example.test")
    (repo / "buf.yaml").write_text(
        "version: v2\nmodules:\n  - path: proto-a\n",
        encoding="utf-8",
    )
    baseline_proto = repo / "proto-a" / "example" / "v1" / "thing.proto"
    baseline_proto.parent.mkdir(parents=True)
    baseline_proto.write_text(
        'syntax = "proto3";\npackage example.v1;\nmessage Thing {\n  string value = 1;\n}\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "baseline")
    baseline_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "buf.yaml").write_text(
        "version: v2\nmodules:\n  - path: proto-b\n",
        encoding="utf-8",
    )
    current_proto = repo / "proto-b" / "example" / "v1" / "thing.proto"
    current_proto.parent.mkdir(parents=True)
    baseline_proto.rename(current_proto)
    baseline_proto.parent.rmdir()
    baseline_proto.parent.parent.rmdir()
    (repo / "proto-a").rmdir()

    baseline = check_protos.resolve_baseline(repo, baseline_sha, tmp_path / "baseline-export")

    comparison, counts = check_protos.prepare_comparison_workspace(
        repo,
        baseline,
        temporary_root=tmp_path / "positive",
    )
    assert counts == {"proto-b": 1}
    compared, new_modules = check_protos.run_buf_breaking(
        repo,
        comparison,
        counts,
    )
    assert compared == ["proto-b"]
    assert new_modules == []

    current_proto.write_text(
        'syntax = "proto3";\npackage example.v1;\nmessage Thing {\n}\n',
        encoding="utf-8",
    )
    broken_comparison, broken_counts = check_protos.prepare_comparison_workspace(
        repo,
        baseline,
        temporary_root=tmp_path / "negative",
    )
    with pytest.raises(check_protos.ProtoCheckError, match="buf breaking for proto-b failed"):
        check_protos.run_buf_breaking(repo, broken_comparison, broken_counts)


def test_action_feedback_option_change_is_rejected(tmp_path: Path) -> None:
    """Changing only MethodOptions.feedback_type fails the custom descriptor check."""
    baseline = tmp_path / "baseline"
    current = tmp_path / "current"
    for destination in (baseline, current):
        destination.mkdir()
        shutil.copy2(ROOT / "buf.yaml", destination / "buf.yaml")
        for module in EXPECTED_PROTO_MODULES:
            shutil.copytree(ROOT / module, destination / module)
    navigation = (
        current
        / "modules"
        / "device_manager"
        / "contracts"
        / "proto"
        / "command_platform"
        / "devices"
        / "v1"
        / "navigation.proto"
    )
    text = navigation.read_text(encoding="utf-8")
    original = 'feedback_type: ".command_platform.devices.v1.NavigateFeedback"'
    changed = 'feedback_type: ".command_platform.common.v1.TaskHeader"'
    assert original in text
    navigation.write_text(text.replace(original, changed), encoding="utf-8")

    baseline_descriptors = check_action_options.load_descriptor_contents(
        _descriptor_set(baseline, tmp_path / "baseline.binpb")
    )
    current_descriptors = check_action_options.load_descriptor_contents(
        _descriptor_set(current, tmp_path / "current.binpb")
    )
    errors = check_action_options.compare_contents(baseline_descriptors, current_descriptors)
    assert any("feedback_type changed" in error for error in errors)


@pytest.mark.parametrize(
    ("original", "replacement", "expected"),
    [
        (
            "  string scenario_id = 1;\n",
            "",
            'Previously present field "1" with name "scenario_id"',
        ),
        (
            "  optional string field = 3;\n",
            "  string field = 3;\n",
            'changed cardinality from "optional with explicit presence"',
        ),
    ],
)
def test_web_gateway_contract_field_and_presence_breaks_are_rejected(
    tmp_path: Path,
    original: str,
    replacement: str,
    expected: str,
) -> None:
    """Removing a Web field or explicit presence option is rejected by FILE breaking."""
    baseline = tmp_path / "web-baseline"
    current = tmp_path / "web-current"
    for destination in (baseline, current):
        destination.mkdir()
        shutil.copy2(ROOT / "buf.yaml", destination / "buf.yaml")
        for module in EXPECTED_PROTO_MODULES:
            shutil.copytree(ROOT / module, destination / module)

    gateway = (
        current
        / "modules"
        / "web_gateway"
        / "contracts"
        / "proto"
        / "command_platform"
        / "web"
        / "v1"
        / "gateway.proto"
    )
    text = gateway.read_text(encoding="utf-8")
    assert original in text
    gateway.write_text(text.replace(original, replacement, 1), encoding="utf-8")

    comparison, counts = check_protos.prepare_comparison_workspace(
        current,
        baseline,
        temporary_root=tmp_path / "comparison",
    )
    with pytest.raises(
        check_protos.ProtoCheckError,
        match="buf breaking for modules/web_gateway/contracts/proto failed",
    ) as exc_info:
        check_protos.run_buf_breaking(current, comparison, counts)
    assert expected in str(exc_info.value)


def test_normal_baseline_still_rejects_field_deletion(tmp_path: Path) -> None:
    """The normal legacy-free file comparison rejects a removed field at the same path."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Fixture")
    _git(repo, "config", "user.email", "fixture@example.test")
    (repo / "buf.yaml").write_text(
        "version: v2\nmodules:\n  - path: proto\n",
        encoding="utf-8",
    )
    proto = repo / "proto" / "example" / "v1" / "thing.proto"
    proto.parent.mkdir(parents=True)
    proto.write_text(
        'syntax = "proto3";\n'
        "package example.v1;\n"
        "message Thing {\n"
        "  string value = 1;\n"
        "  int32 count = 2;\n"
        "}\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "baseline")
    baseline_sha = _git(repo, "rev-parse", "HEAD")

    proto.write_text(
        'syntax = "proto3";\npackage example.v1;\nmessage Thing {\n  string value = 1;\n}\n',
        encoding="utf-8",
    )
    baseline = check_protos.resolve_baseline(repo, baseline_sha, tmp_path / "baseline-export")
    comparison, counts = check_protos.prepare_comparison_workspace(
        repo,
        baseline,
        temporary_root=tmp_path / "comparison",
    )
    with pytest.raises(check_protos.ProtoCheckError, match="buf breaking for proto failed"):
        check_protos.run_buf_breaking(repo, comparison, counts)


def test_proto_check_help_uses_current_validator() -> None:
    """The CLI remains runnable from the locked workspace interpreter."""
    result = subprocess.run(
        [sys.executable, str(check_protos.__file__), "--help"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert "Base Git commit/tag or prepared proto workspace directory" in result.stdout
