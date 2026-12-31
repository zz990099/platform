#!/usr/bin/env python3
"""Run Buf lint, generated consistency, logical-path breaking, and option checks."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import yaml
from google.protobuf import descriptor_pb2

ROOT = Path(__file__).resolve().parents[1]
FIXED_BASELINE = ROOT / "tests" / "fixtures" / "proto" / "phase1-initial"
ACTION_OPTION_CHECK = ROOT / "scripts" / "check_action_options.py"
DESCRIPTOR_IMPORT_PREFIXES = ("google/protobuf/",)
LEGACY_PROTO_MODULES = (
    "middleware/sdk/proto",
    "contracts/proto",
    "modules/device_manager/adapters/mock/proto",
)
TARGET_PROTO_MODULES = (
    "middleware/sdk/proto",
    "modules/common/contracts/proto",
    "modules/device_manager/contracts/proto",
    "modules/resource_manager/contracts/proto",
    "modules/task_control/contracts/proto",
    "modules/task_control/tasks/builtin/contracts/proto",
    "examples/phase1/contracts/proto",
    "modules/device_manager/adapters/mock/proto",
)
LEGACY_CONTRACT_MOVES: dict[str, tuple[str, str]] = {
    "command_platform/common/v1/geometry.proto": (
        "modules/common/contracts/proto",
        "command_platform/common/v1/geometry.proto",
    ),
    "command_platform/common/v1/task.proto": (
        "modules/common/contracts/proto",
        "command_platform/common/v1/task.proto",
    ),
    "command_platform/devices/v1/device.proto": (
        "modules/device_manager/contracts/proto",
        "command_platform/devices/v1/device.proto",
    ),
    "command_platform/devices/v1/navigation.proto": (
        "modules/device_manager/contracts/proto",
        "command_platform/devices/v1/navigation.proto",
    ),
    "command_platform/resources/v1/resource.proto": (
        "modules/resource_manager/contracts/proto",
        "command_platform/resources/v1/resource.proto",
    ),
    "command_platform/tasks/v1/task.proto": (
        "modules/task_control/contracts/proto",
        "command_platform/tasks/v1/task.proto",
    ),
    "command_platform/tasks/v1/task_control.proto": (
        "modules/task_control/contracts/proto",
        "command_platform/tasks/v1/task_control.proto",
    ),
    "command_platform/tasks/v1/move_to.proto": (
        "modules/task_control/tasks/builtin/contracts/proto",
        "command_platform/builtin_tasks/v1/move_to.proto",
    ),
    "command_platform/contracts/v1/compute.proto": (
        "examples/phase1/contracts/proto",
        "command_platform/examples/v1/compute.proto",
    ),
    "command_platform/contracts/v1/ping.proto": (
        "examples/phase1/contracts/proto",
        "command_platform/examples/v1/ping.proto",
    ),
    "command_platform/contracts/v1/telemetry.proto": (
        "examples/phase1/contracts/proto",
        "command_platform/examples/v1/telemetry.proto",
    ),
}
LEGACY_CONTRACT_REWRITES: dict[str, tuple[tuple[str, str], ...]] = {
    "command_platform/tasks/v1/move_to.proto": (
        (
            "package command_platform.tasks.v1;",
            "package command_platform.builtin_tasks.v1;",
        ),
    ),
    "command_platform/contracts/v1/compute.proto": (
        (
            "package command_platform.contracts.v1;",
            "package command_platform.examples.v1;",
        ),
        (
            'import "command_platform/contracts/v1/ping.proto";',
            'import "command_platform/examples/v1/ping.proto";',
        ),
        (
            'feedback_type: ".command_platform.contracts.v1.ComputeFeedback"',
            'feedback_type: ".command_platform.examples.v1.ComputeFeedback"',
        ),
    ),
    "command_platform/contracts/v1/ping.proto": (
        (
            "package command_platform.contracts.v1;",
            "package command_platform.examples.v1;",
        ),
    ),
    "command_platform/contracts/v1/telemetry.proto": (
        (
            "package command_platform.contracts.v1;",
            "package command_platform.examples.v1;",
        ),
    ),
}


class ProtoCheckError(RuntimeError):
    """Raised when Proto ownership or compatibility checks fail."""


@dataclass(frozen=True)
class ModuleInventory:
    """All Proto files in one Buf module keyed by logical path."""

    module: str
    files: dict[str, Path]


@dataclass(frozen=True)
class DescriptorInventory:
    """Descriptor files and declared full names keyed by logical path."""

    files: dict[str, tuple[str, ...]]


def run(
    command: list[str],
    *,
    cwd: Path,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run one command and return captured text."""
    return subprocess.run(
        command,
        cwd=cwd,
        check=check,
        capture_output=True,
        text=True,
    )


def require_success(result: subprocess.CompletedProcess[str], label: str) -> None:
    """Raise a concise error when a command failed."""
    if result.returncode != 0:
        output = (result.stdout or "") + (result.stderr or "")
        raise ProtoCheckError(f"{label} failed:\n{output.strip()}")


def _mapping(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ProtoCheckError(f"{label} must be a mapping")
    raw = cast(dict[object, object], value)
    result: dict[str, object] = {}
    for key, item in raw.items():
        if not isinstance(key, str):
            raise ProtoCheckError(f"{label} keys must be strings")
        result[key] = item
    return result


def parse_buf_modules(buf_yaml_text: str, *, label: str) -> tuple[str, ...]:
    """Return unique configured module paths from one buf.yaml document."""
    try:
        raw = yaml.safe_load(buf_yaml_text)
    except yaml.YAMLError as exc:
        raise ProtoCheckError(f"cannot parse {label}: {exc}") from exc
    data = _mapping(raw, label=label)
    if data.get("version") != "v2":
        raise ProtoCheckError(f"{label} version must be v2")
    raw_modules = data.get("modules")
    if not isinstance(raw_modules, list) or not raw_modules:
        raise ProtoCheckError(f"{label} modules must be a non-empty list")
    modules: list[str] = []
    for index, raw_module in enumerate(cast(list[object], raw_modules)):
        module = _mapping(raw_module, label=f"{label} modules[{index}]")
        raw_path = module.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ProtoCheckError(f"{label} modules[{index}].path must be a string")
        normalized = Path(raw_path).as_posix().rstrip("/")
        if (
            normalized in {"", "."}
            or Path(normalized).is_absolute()
            or ".." in Path(normalized).parts
        ):
            raise ProtoCheckError(f"{label} module path is unsafe: {raw_path!r}")
        if normalized in modules:
            raise ProtoCheckError(f"{label} contains duplicate module path {normalized!r}")
        modules.append(normalized)
    return tuple(modules)


def parse_buf_modules_from_file(path: Path) -> tuple[str, ...]:
    """Read module paths from one local buf.yaml."""
    if path.is_symlink() or not path.is_file():
        raise ProtoCheckError(f"buf.yaml is missing or not a regular file: {path}")
    try:
        parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ProtoCheckError(f"cannot parse {path}: {exc}") from exc
    data = _mapping(parsed, label=str(path))
    return _module_paths_from_mapping(data, label=str(path))


def _module_paths_from_mapping(data: dict[str, object], *, label: str) -> tuple[str, ...]:
    if data.get("version") != "v2":
        raise ProtoCheckError(f"{label} version must be v2")
    raw_modules = data.get("modules")
    if not isinstance(raw_modules, list) or not raw_modules:
        raise ProtoCheckError(f"{label} modules must be a non-empty list")
    modules: list[str] = []
    for index, raw_module in enumerate(cast(list[object], raw_modules)):
        module = _mapping(raw_module, label=f"{label} modules[{index}]")
        raw_path = module.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ProtoCheckError(f"{label} modules[{index}].path must be a string")
        normalized = Path(raw_path).as_posix().rstrip("/")
        if (
            normalized in {"", "."}
            or Path(normalized).is_absolute()
            or ".." in Path(normalized).parts
        ):
            raise ProtoCheckError(f"{label} module path is unsafe: {raw_path!r}")
        if normalized in modules:
            raise ProtoCheckError(f"{label} contains duplicate module path {normalized!r}")
        modules.append(normalized)
    return tuple(modules)


def git_ref_buf_yaml(repo_root: Path, ref: str) -> str:
    """Read buf.yaml from one Git revision without using the working tree."""
    result = run(
        ["git", "show", f"{ref}:buf.yaml"],
        cwd=repo_root,
        check=False,
    )
    require_success(result, f"git show {ref}:buf.yaml")
    return result.stdout


def is_proto_workspace(path: Path) -> bool:
    """Return whether a directory contains a valid configured Proto workspace."""
    if path.is_symlink() or not path.is_dir():
        return False
    try:
        modules = parse_buf_modules_from_file(path / "buf.yaml")
    except ProtoCheckError:
        return False
    return all((path / module).is_dir() for module in modules)


def git_ref_has_proto_workspace(repo_root: Path, ref: str) -> bool:
    """Return whether a Git revision contains buf.yaml and all module trees."""
    try:
        parsed = yaml.safe_load(git_ref_buf_yaml(repo_root, ref))
        data = _mapping(parsed, label=f"{ref}:buf.yaml")
        modules = _module_paths_from_mapping(data, label=f"{ref}:buf.yaml")
    except (ProtoCheckError, yaml.YAMLError):
        return False
    for module in modules:
        result = run(
            ["git", "cat-file", "-e", f"{ref}:{module}"],
            cwd=repo_root,
            check=False,
        )
        if result.returncode != 0:
            return False
    return True


def export_git_baseline(repo_root: Path, ref: str, destination: Path) -> Path:
    """Export buf.yaml and every configured module tree from one Git revision."""
    raw = git_ref_buf_yaml(repo_root, ref)
    try:
        parsed = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ProtoCheckError(f"cannot parse {ref}:buf.yaml: {exc}") from exc
    modules = _module_paths_from_mapping(
        _mapping(parsed, label=f"{ref}:buf.yaml"),
        label=f"{ref}:buf.yaml",
    )
    destination.mkdir(parents=True, exist_ok=True)
    archive = destination / "baseline.tar"
    result = subprocess.run(
        ["git", "archive", "--format=tar", ref, "--", "buf.yaml", *modules],
        cwd=repo_root,
        check=False,
        capture_output=True,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ProtoCheckError(f"git archive {ref} failed:\n{detail}")
    archive.write_bytes(result.stdout)
    try:
        with tarfile.open(archive, mode="r") as tar:
            tar.extractall(destination, filter="data")
    finally:
        archive.unlink(missing_ok=True)
    if not is_proto_workspace(destination):
        raise ProtoCheckError(f"exported baseline is not a valid Proto workspace: {destination}")
    return destination


def resolve_baseline(
    repo_root: Path,
    base_argument: str | None,
    temporary_root: Path,
) -> Path:
    """Resolve a prepared directory or export an immutable Git baseline."""
    configured_dir = os.environ.get("BASE_PROTO_DIR")
    if configured_dir:
        directory = Path(configured_dir).expanduser().resolve()
        if not is_proto_workspace(directory):
            raise ProtoCheckError(
                "BASE_PROTO_DIR must contain buf.yaml and every configured Proto module"
            )
        return directory

    requested = base_argument or os.environ.get("BASE_REF") or None
    if requested is not None:
        path = Path(requested).expanduser()
        if path.is_dir():
            resolved = path.resolve()
            if not is_proto_workspace(resolved):
                raise ProtoCheckError(f"baseline directory is not a Proto workspace: {resolved}")
            return resolved

    git_ref = requested or "origin/main"
    existence = run(["git", "rev-parse", "--verify", git_ref], cwd=repo_root, check=False)
    if existence.returncode != 0:
        if requested is not None:
            raise ProtoCheckError(f"base ref or baseline directory does not exist: {requested}")
    elif git_ref_has_proto_workspace(repo_root, git_ref):
        return export_git_baseline(repo_root, git_ref, temporary_root / "baseline")

    if is_proto_workspace(FIXED_BASELINE):
        print(f"Base contains no proto workspace; using fixed baseline {FIXED_BASELINE}")
        return FIXED_BASELINE
    raise ProtoCheckError(
        "no proto workspace in the base revision and no fixed baseline fixture is available"
    )


def _generated_output_roots(repo_root: Path) -> tuple[Path, ...]:
    config_path = repo_root / "buf.gen.yaml"
    if config_path.is_symlink() or not config_path.is_file():
        raise ProtoCheckError(f"buf.gen.yaml is missing: {config_path}")
    try:
        parsed = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ProtoCheckError(f"cannot parse {config_path}: {exc}") from exc
    data = _mapping(parsed, label="buf.gen.yaml")
    raw_plugins = data.get("plugins")
    if not isinstance(raw_plugins, list) or not raw_plugins:
        raise ProtoCheckError("buf.gen.yaml plugins must be a non-empty list")
    roots: set[Path] = set()
    for index, raw_plugin in enumerate(cast(list[object], raw_plugins)):
        plugin = _mapping(raw_plugin, label=f"buf.gen.yaml plugins[{index}]")
        raw_out = plugin.get("out")
        if not isinstance(raw_out, str) or not raw_out.strip():
            raise ProtoCheckError(f"buf.gen.yaml plugins[{index}] has no out path")
        output = Path(raw_out)
        if output.is_absolute() or ".." in output.parts:
            raise ProtoCheckError(f"buf.gen.yaml out path is unsafe: {raw_out!r}")
        roots.add(output)
    if not roots:
        raise ProtoCheckError("buf.gen.yaml has no generated output roots")
    return tuple(sorted(roots))


def generated_snapshot(repo_root: Path, *, source_root: Path | None = None) -> dict[str, str]:
    """Hash Python and pyi generated files below configured buf.gen outputs."""
    base = repo_root if source_root is None else source_root
    snapshot: dict[str, str] = {}
    for generated_root in _generated_output_roots(repo_root):
        absolute = base / generated_root
        if not absolute.exists():
            continue
        for pattern in ("**/*_pb2.py", "**/*_pb2.pyi"):
            for path in sorted(absolute.glob(pattern)):
                if not path.is_file():
                    continue
                relative = path.relative_to(base).as_posix()
                snapshot[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return snapshot


def check_generated_consistency(repo_root: Path, temporary_root: Path) -> None:
    """Generate into a temporary tree and compare exact file contents."""
    workspace_snapshot = generated_snapshot(repo_root)
    if not workspace_snapshot:
        raise ProtoCheckError("workspace contains zero generated Protobuf files")
    generated_root = temporary_root / "generated"
    generated_root.mkdir()
    result = run(
        ["buf", "generate", "-o", str(generated_root)],
        cwd=repo_root,
        check=False,
    )
    require_success(result, "buf generate")
    temporary_snapshot = generated_snapshot(repo_root, source_root=generated_root)
    if workspace_snapshot != temporary_snapshot:
        changed = sorted(
            {
                path
                for path in workspace_snapshot.keys() | temporary_snapshot.keys()
                if workspace_snapshot.get(path) != temporary_snapshot.get(path)
            }
        )
        raise ProtoCheckError(
            "generated Protobuf files are stale; run `buf generate` and commit the result:\n"
            + "\n".join(f" - {path}" for path in changed)
        )


def inventory_proto_modules(workspace_root: Path) -> tuple[ModuleInventory, ...]:
    """Map every configured module's Proto files by logical path."""
    modules = parse_buf_modules_from_file(workspace_root / "buf.yaml")
    inventories: list[ModuleInventory] = []
    logical_owners: dict[str, str] = {}
    for module in modules:
        module_dir = workspace_root / module
        if module_dir.is_symlink() or not module_dir.is_dir():
            raise ProtoCheckError(f"configured Proto module directory is missing: {module}")
        files: dict[str, Path] = {}
        for proto in sorted(module_dir.rglob("*.proto")):
            if proto.is_symlink() or not proto.is_file():
                raise ProtoCheckError(f"Proto source must be a regular file: {proto}")
            logical = proto.relative_to(module_dir).as_posix()
            prior = logical_owners.get(logical)
            if prior is not None:
                raise ProtoCheckError(
                    f"duplicate logical Proto path {logical!r} in {prior} and {module}"
                )
            logical_owners[logical] = module
            files[logical] = proto
        if not files:
            raise ProtoCheckError(f"configured Proto module contains no .proto files: {module}")
        inventories.append(ModuleInventory(module=module, files=files))
    return tuple(inventories)


def is_legacy_contract_baseline(inventories: tuple[ModuleInventory, ...]) -> bool:
    """Return whether inventories describe the pre-P2-0-04 three-module workspace."""
    return {inventory.module for inventory in inventories} == set(LEGACY_PROTO_MODULES)


def _rewrite_legacy_proto(logical: str, text: str) -> str:
    """Apply only the reviewed package/reference rewrites for migrated contracts."""
    updated = text
    for old, new in LEGACY_CONTRACT_REWRITES.get(logical, ()):
        count = updated.count(old)
        if count != 1:
            raise ProtoCheckError(
                f"expected exactly one {old!r} in legacy {logical}, found {count}"
            )
        updated = updated.replace(old, new)
    return updated


def prepare_expected_legacy_baseline(
    baseline_root: Path,
    *,
    temporary_root: Path,
) -> tuple[Path, dict[str, int]]:
    """Derive the reviewed eight-module tree solely from the legacy baseline."""
    inventories = inventory_proto_modules(baseline_root)
    if not is_legacy_contract_baseline(inventories):
        raise ProtoCheckError("baseline is not the expected legacy three-module workspace")

    expected_root = temporary_root / "expected-stage2-baseline"
    expected_root.mkdir(parents=True)
    (expected_root / "buf.yaml").write_text(
        json.dumps(
            {
                "version": "v2",
                "modules": [
                    {"path": module, "breaking": {"use": ["FILE"]}}
                    for module in TARGET_PROTO_MODULES
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    moved: set[str] = set()
    rewritten: set[str] = set()
    for inventory in inventories:
        for logical, source in sorted(inventory.files.items()):
            source_text = source.read_text(encoding="utf-8")
            if inventory.module == "contracts/proto":
                target = LEGACY_CONTRACT_MOVES.get(logical)
                if target is None:
                    raise ProtoCheckError(f"unexpected legacy contract file: {logical}")
                target_module, target_logical = target
                text = _rewrite_legacy_proto(logical, source_text)
                if text != source_text:
                    rewritten.add(logical)
                moved.add(logical)
            else:
                target_module = inventory.module
                target_logical = logical
                text = source_text
            if target_module not in TARGET_PROTO_MODULES:
                raise ProtoCheckError(f"target module is not approved: {target_module}")
            destination = expected_root / target_module / target_logical
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(text, encoding="utf-8")

    missing = sorted(set(LEGACY_CONTRACT_MOVES) - moved)
    if missing:
        raise ProtoCheckError(f"legacy baseline is missing required contract files: {missing!r}")
    return expected_root, {
        "baseline_files": sum(len(inventory.files) for inventory in inventories),
        "moved_contract_files": len(moved),
        "rewritten_contract_files": len(rewritten),
    }


def ensure_sources_match_expected(
    current_root: Path,
    expected_root: Path,
) -> None:
    """Require the candidate Proto sources to equal the reviewed expected tree."""
    current = {
        (inventory.module, logical): path
        for inventory in inventory_proto_modules(current_root)
        for logical, path in inventory.files.items()
    }
    expected = {
        (inventory.module, logical): path
        for inventory in inventory_proto_modules(expected_root)
        for logical, path in inventory.files.items()
    }
    missing = sorted(set(expected) - set(current))
    extra = sorted(set(current) - set(expected))
    if missing or extra:
        raise ProtoCheckError(
            f"candidate Proto inventory differs from expected migration tree: "
            f"missing={missing!r}, unexpected={extra!r}"
        )
    changed = sorted(
        f"{module}:{logical}"
        for module, logical in expected
        if current[module, logical].read_bytes() != expected[module, logical].read_bytes()
    )
    if changed:
        raise ProtoCheckError(
            "candidate Proto sources contain changes outside the approved migration: "
            + ", ".join(changed)
        )


def _collect_message_symbols(
    descriptor: descriptor_pb2.DescriptorProto,
    *,
    prefix: str,
    output: set[str],
) -> None:
    full_name = f"{prefix}.{descriptor.name}" if prefix else descriptor.name
    output.add(full_name)
    for nested in descriptor.nested_type:
        _collect_message_symbols(nested, prefix=full_name, output=output)
    for enum in descriptor.enum_type:
        output.add(f"{full_name}.{enum.name}")
    for extension in descriptor.extension:
        output.add(f"{full_name}.{extension.name}")


def _descriptor_symbols(file_descriptor: descriptor_pb2.FileDescriptorProto) -> set[str]:
    prefix = file_descriptor.package
    symbols: set[str] = set()
    for message in file_descriptor.message_type:
        _collect_message_symbols(message, prefix=prefix, output=symbols)
    for enum in file_descriptor.enum_type:
        symbols.add(f"{prefix}.{enum.name}" if prefix else enum.name)
    for service in file_descriptor.service:
        full_service = f"{prefix}.{service.name}" if prefix else service.name
        symbols.add(full_service)
        for method in service.method:
            symbols.add(f"{full_service}.{method.name}")
    for extension in file_descriptor.extension:
        symbols.add(f"{prefix}.{extension.name}" if prefix else extension.name)
    return symbols


def descriptor_inventory(
    workspace_root: Path,
    expected_logical_files: set[str],
    *,
    temporary_root: Path,
) -> DescriptorInventory:
    """Build one workspace descriptor set and verify logical/full-name ownership."""
    output = (
        temporary_root
        / f"descriptor-{hashlib.sha256(str(workspace_root).encode()).hexdigest()[:12]}.binpb"
    )
    result = run(
        [
            "buf",
            "build",
            str(workspace_root),
            "--as-file-descriptor-set",
            "-o",
            str(output),
        ],
        cwd=workspace_root,
        check=False,
    )
    require_success(result, f"buf build {workspace_root}")
    descriptor_set = descriptor_pb2.FileDescriptorSet.FromString(output.read_bytes())
    names = [file.name for file in descriptor_set.file]
    if len(names) != len(set(names)):
        duplicates = sorted({name for name in names if names.count(name) > 1})
        raise ProtoCheckError(f"descriptor set contains duplicate file names: {duplicates!r}")
    missing = sorted(expected_logical_files - set(names))
    unexpected = sorted(
        set(names)
        - expected_logical_files
        - {name for name in names if name.startswith(DESCRIPTOR_IMPORT_PREFIXES)}
    )
    if missing or unexpected:
        raise ProtoCheckError(
            f"descriptor logical paths differ from source inventory: "
            f"missing={missing!r}, unexpected={unexpected!r}"
        )
    symbol_owners: dict[str, str] = {}
    indexed: dict[str, tuple[str, ...]] = {}
    for file_descriptor in descriptor_set.file:
        if file_descriptor.name not in expected_logical_files:
            continue
        symbols = _descriptor_symbols(file_descriptor)
        for symbol in symbols:
            prior = symbol_owners.get(symbol)
            if prior is not None and prior != file_descriptor.name:
                raise ProtoCheckError(
                    f"descriptor full name {symbol!r} is owned by both "
                    f"{prior} and {file_descriptor.name}"
                )
            symbol_owners[symbol] = file_descriptor.name
        indexed[file_descriptor.name] = tuple(sorted(symbols))
    return DescriptorInventory(files=indexed)


def prepare_comparison_workspace(
    current_root: Path,
    baseline_root: Path,
    *,
    temporary_root: Path,
) -> tuple[Path, dict[str, int]]:
    """Build a baseline mirror by allocating every original logical file to one current module."""
    current_inventories = inventory_proto_modules(current_root)
    baseline_inventories = inventory_proto_modules(baseline_root)
    current_by_logical = {
        logical: module_inventory.module
        for module_inventory in current_inventories
        for logical in module_inventory.files
    }
    baseline_files = {
        logical: path
        for module_inventory in baseline_inventories
        for logical, path in module_inventory.files.items()
    }
    unallocated = sorted(set(baseline_files) - set(current_by_logical))
    if unallocated:
        raise ProtoCheckError(
            "baseline logical Proto files were not allocated to any current module: "
            + ", ".join(unallocated)
        )

    comparison_root = temporary_root / "comparison-baseline"
    comparison_root.mkdir(parents=True)
    modules = [module_inventory.module for module_inventory in current_inventories]
    (comparison_root / "buf.yaml").write_text(
        json.dumps(
            {
                "version": "v2",
                "modules": [{"path": module, "breaking": {"use": ["FILE"]}} for module in modules],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    counts = {module: 0 for module in modules}
    for logical, source in sorted(baseline_files.items()):
        module = current_by_logical[logical]
        destination = comparison_root / module / logical
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        counts[module] += 1

    baseline_allocated = sum(counts.values())
    if baseline_allocated != len(baseline_files):
        raise ProtoCheckError(
            f"allocated {baseline_allocated} baseline files, expected {len(baseline_files)}"
        )
    for module in modules:
        (comparison_root / module).mkdir(parents=True, exist_ok=True)
    return comparison_root, counts


def check_descriptor_name_continuity(
    baseline: DescriptorInventory,
    current: DescriptorInventory,
) -> None:
    """Ensure allocated baseline descriptor full names remain present in current files."""
    for logical, baseline_symbols in baseline.files.items():
        current_symbols = set(current.files.get(logical, ()))
        missing = sorted(set(baseline_symbols) - current_symbols)
        if missing:
            raise ProtoCheckError(f"descriptor full names disappeared from {logical}: {missing!r}")


def run_buf_breaking(
    current_root: Path,
    comparison_root: Path,
    module_counts: dict[str, int],
) -> tuple[list[str], list[str]]:
    """Compare every populated current module against the allocated baseline mirror."""
    compared: list[str] = []
    new_modules: list[str] = []
    for module, baseline_count in module_counts.items():
        if baseline_count == 0:
            new_modules.append(module)
            continue
        result = run(
            [
                "buf",
                "breaking",
                module,
                "--against",
                str(comparison_root / module),
            ],
            cwd=current_root,
            check=False,
        )
        require_success(result, f"buf breaking for {module}")
        compared.append(module)
    expected = {module for module, count in module_counts.items() if count > 0}
    if set(compared) != expected:
        missing = sorted(expected - set(compared))
        raise ProtoCheckError(f"buf breaking skipped populated modules: {missing!r}")
    return compared, new_modules


def run_checks(repo_root: Path, base_argument: str | None = None) -> None:
    """Run all contract checks for one repository root."""
    lint = run(["buf", "lint"], cwd=repo_root, check=False)
    require_success(lint, "buf lint")
    print("Buf lint passed.")

    with tempfile.TemporaryDirectory(prefix="cp-proto-check-") as temp_dir:
        temporary_root = Path(temp_dir)
        check_generated_consistency(repo_root, temporary_root)
        print("Generated Python and pyi files match Buf output.")

        current_inventories = inventory_proto_modules(repo_root)
        baseline_dir = resolve_baseline(repo_root, base_argument, temporary_root)
        baseline_inventories = inventory_proto_modules(baseline_dir)
        current_logical = {
            logical
            for module_inventory in current_inventories
            for logical in module_inventory.files
        }
        baseline_logical = {
            logical
            for module_inventory in baseline_inventories
            for logical in module_inventory.files
        }
        if is_legacy_contract_baseline(baseline_inventories):
            descriptor_inventory(
                baseline_dir,
                baseline_logical,
                temporary_root=temporary_root,
            )
            baseline_dir, migration = prepare_expected_legacy_baseline(
                baseline_dir,
                temporary_root=temporary_root,
            )
            ensure_sources_match_expected(repo_root, baseline_dir)
            baseline_inventories = inventory_proto_modules(baseline_dir)
            baseline_logical = {
                logical
                for module_inventory in baseline_inventories
                for logical in module_inventory.files
            }
            print(
                "Prepared reviewed P2-0-04 expected baseline: "
                f"{migration['moved_contract_files']} moved files, "
                f"{migration['rewritten_contract_files']} namespace rewrites."
            )
        baseline_descriptors = descriptor_inventory(
            baseline_dir,
            baseline_logical,
            temporary_root=temporary_root,
        )
        current_descriptors = descriptor_inventory(
            repo_root,
            current_logical,
            temporary_root=temporary_root,
        )
        check_descriptor_name_continuity(baseline_descriptors, current_descriptors)

        comparison_root, module_counts = prepare_comparison_workspace(
            repo_root,
            baseline_dir,
            temporary_root=temporary_root,
        )
        compared, new_modules = run_buf_breaking(
            repo_root,
            comparison_root,
            module_counts,
        )
        print("Buf breaking passed for " + ", ".join(compared) + f" against {baseline_dir}.")
        if new_modules:
            print("New modules with no baseline logical files: " + ", ".join(new_modules) + ".")

        baseline_image = temporary_root / "baseline.binpb"
        current_image = temporary_root / "current.binpb"
        for workspace, output, label in (
            (baseline_dir, baseline_image, "baseline descriptor"),
            (repo_root, current_image, "current descriptor"),
        ):
            result = run(
                [
                    "buf",
                    "build",
                    str(workspace),
                    "--as-file-descriptor-set",
                    "-o",
                    str(output),
                ],
                cwd=repo_root,
                check=False,
            )
            require_success(result, label)

        option_check = run(
            [
                sys.executable,
                str(ACTION_OPTION_CHECK),
                "--baseline",
                str(baseline_image),
                "--current",
                str(current_image),
            ],
            cwd=repo_root,
            check=False,
        )
        require_success(option_check, "Action option compatibility check")
        print((option_check.stdout or "").strip())


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "base",
        nargs="?",
        default=None,
        help="Base Git commit/tag or prepared proto workspace directory",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        run_checks(ROOT, cast(str | None, args.base))
    except (OSError, ProtoCheckError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
