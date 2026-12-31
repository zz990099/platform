"""Real and negative coverage for logical-path Proto migration checks."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from scripts import check_action_options, check_protos

ROOT = Path(__file__).resolve().parents[2]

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
    assert [inventory.module for inventory in inventories] == list(
        check_protos.TARGET_PROTO_MODULES
    )
    logical = {name for inventory in inventories for name in inventory.files}
    assert len(logical) == 15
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
        for module in check_protos.TARGET_PROTO_MODULES:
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


def _write_legacy_baseline(destination: Path) -> None:
    """Build a legacy three-module tree by reversing the fixed migration mapping."""
    destination.mkdir()
    (destination / "buf.yaml").write_text(
        "version: v2\nmodules:\n"
        "  - path: middleware/sdk/proto\n"
        "  - path: contracts/proto\n"
        "  - path: modules/device_manager/adapters/mock/proto\n",
        encoding="utf-8",
    )
    for module in (
        "middleware/sdk/proto",
        "modules/device_manager/adapters/mock/proto",
    ):
        shutil.copytree(ROOT / module, destination / module)
    for old_logical, (module, new_logical) in check_protos.LEGACY_CONTRACT_MOVES.items():
        text = (ROOT / module / new_logical).read_text(encoding="utf-8")
        for old, new in check_protos.LEGACY_CONTRACT_REWRITES.get(old_logical, ()):
            assert text.count(new) == 1
            text = text.replace(new, old)
        target = destination / "contracts" / "proto" / old_logical
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def test_legacy_contract_migration_matches_only_the_reviewed_tree(tmp_path: Path) -> None:
    """The one-time migration derives the exact current source tree from the old base."""
    legacy = tmp_path / "legacy"
    _write_legacy_baseline(legacy)
    expected, migration = check_protos.prepare_expected_legacy_baseline(
        legacy,
        temporary_root=tmp_path / "expected",
    )
    assert migration == {
        "baseline_files": 15,
        "moved_contract_files": 11,
        "rewritten_contract_files": 4,
    }
    check_protos.ensure_sources_match_expected(ROOT, expected)

    changed = tmp_path / "changed"
    shutil.copytree(expected, changed)
    navigation = (
        changed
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
    navigation.write_text(text.replace("  string device_id = 2;\n", ""), encoding="utf-8")
    with pytest.raises(check_protos.ProtoCheckError, match="outside the approved migration"):
        check_protos.ensure_sources_match_expected(changed, expected)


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
