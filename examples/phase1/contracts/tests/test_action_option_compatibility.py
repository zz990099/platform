"""K03 compatibility checks for the custom Action MethodOptions extension."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from google.protobuf import descriptor_pb2

from command_platform_sdk.platform.contract.v1 import options_pb2

ROOT = Path(__file__).resolve().parents[4]
BASELINE_DIR = ROOT / "tests" / "fixtures" / "proto" / "phase1-initial"
CHECK_ACTION_OPTIONS = ROOT / "scripts" / "check_action_options.py"

pytestmark = pytest.mark.contract


def _build_descriptor_set(source: Path, output: Path) -> None:
    """Build one standard FileDescriptorSet through Buf."""
    result = subprocess.run(
        [
            "buf",
            "build",
            str(source),
            "--as-file-descriptor-set",
            "-o",
            str(output),
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr + result.stdout


def _expected_baseline(payload: descriptor_pb2.FileDescriptorSet) -> None:
    """Apply only the frozen contracts-to-examples namespace migration to a baseline."""
    old_file_prefix = "command_platform/contracts/v1/"
    new_file_prefix = "command_platform/examples/v1/"
    old_package = "command_platform.contracts.v1"
    new_package = "command_platform.examples.v1"

    def rewrite(value: str) -> str:
        if value.startswith(old_file_prefix):
            return new_file_prefix + value.removeprefix(old_file_prefix)
        if value.startswith("." + old_package):
            return "." + new_package + value.removeprefix("." + old_package)
        if value.startswith(old_package):
            return new_package + value.removeprefix(old_package)
        return value

    for file_proto in payload.file:
        file_proto.name = rewrite(file_proto.name)
        file_proto.package = rewrite(file_proto.package)
        for index, dependency in enumerate(file_proto.dependency):
            file_proto.dependency[index] = rewrite(dependency)
        for message in file_proto.message_type:
            for field in message.field:
                field.type_name = rewrite(field.type_name)
        for service in file_proto.service:
            for method in service.method:
                method.input_type = rewrite(method.input_type)
                method.output_type = rewrite(method.output_type)
                if method.options.HasExtension(
                    options_pb2.action  # pyright: ignore[reportArgumentType]
                ):
                    action: object = method.options.Extensions[  # pyright: ignore[reportArgumentType, reportUnknownVariableType]
                        options_pb2.action  # pyright: ignore[reportArgumentType]
                    ]
                    assert isinstance(action, options_pb2.ActionMethodOptions)
                    action.feedback_type = rewrite(action.feedback_type)


def _build_expected_baseline(output: Path) -> None:
    """Build the fixed pre-migration baseline and apply the approved package rename."""
    _build_descriptor_set(BASELINE_DIR, output)
    payload = descriptor_pb2.FileDescriptorSet.FromString(output.read_bytes())
    _expected_baseline(payload)
    output.write_bytes(payload.SerializeToString())


def _compute_method(
    descriptor_set: descriptor_pb2.FileDescriptorSet,
) -> descriptor_pb2.MethodDescriptorProto:
    """Return the generated Compute method descriptor from the sample contract."""
    for file_proto in descriptor_set.file:
        if file_proto.package != "command_platform.examples.v1":
            continue
        for service in file_proto.service:
            if service.name == "Calculator":
                for method in service.method:
                    if method.name == "Compute":
                        return method
    raise AssertionError("Compute method descriptor not found")


def _run_compatibility_check(
    baseline: Path,
    current: Path,
) -> subprocess.CompletedProcess[str]:
    """Invoke the real custom-option compatibility checker."""
    return subprocess.run(
        [
            sys.executable,
            str(CHECK_ACTION_OPTIONS),
            "--baseline",
            str(baseline),
            "--current",
            str(current),
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )


def test_action_option_compatibility_accepts_unchanged_contracts(tmp_path: Path) -> None:
    """The current contract matches the fixed first baseline."""
    baseline = tmp_path / "baseline.binpb"
    current = tmp_path / "current.binpb"
    _build_expected_baseline(baseline)
    _build_descriptor_set(ROOT, current)

    result = _run_compatibility_check(baseline, current)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "1 existing Action methods unchanged" in result.stdout


def test_removed_action_option_is_rejected(tmp_path: Path) -> None:
    """Deleting the Action method option is rejected as incompatible."""
    baseline = tmp_path / "baseline.binpb"
    _build_expected_baseline(baseline)
    payload = descriptor_pb2.FileDescriptorSet.FromString(baseline.read_bytes())
    _compute_method(payload).options.ClearExtension(
        options_pb2.action  # pyright: ignore[reportArgumentType]
    )
    removed = tmp_path / "removed.binpb"
    removed.write_bytes(payload.SerializeToString())

    result = _run_compatibility_check(baseline, removed)
    assert result.returncode == 1
    assert "Action option was removed" in result.stderr


def test_changed_feedback_full_name_is_rejected(tmp_path: Path) -> None:
    """Changing the declared Feedback full name is rejected as incompatible."""
    baseline = tmp_path / "baseline.binpb"
    _build_expected_baseline(baseline)
    payload = descriptor_pb2.FileDescriptorSet.FromString(baseline.read_bytes())
    method = _compute_method(payload)
    method.options.Extensions[
        options_pb2.action  # pyright: ignore[reportArgumentType]
    ].feedback_type = ".command_platform.examples.v1.PingReply"
    changed = tmp_path / "changed.binpb"
    changed.write_bytes(payload.SerializeToString())

    result = _run_compatibility_check(baseline, changed)
    assert result.returncode == 1
    assert "feedback_type changed" in result.stderr
