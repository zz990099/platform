#!/usr/bin/env python3
"""Reject dependency-direction violations using current workspace project metadata."""

from __future__ import annotations

import argparse
import ast
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parents[1]

POLICIES: dict[str, frozenset[str]] = {
    "command-platform-sdk": frozenset(
        {
            "builtin_tasks",
            "command_platform",
            "command_platform_action_utils",
            "command_platform_contracts",
            "command_platform_runtime",
            "command_platform_spatial",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "command-platform-common-contracts": frozenset(
        {
            "builtin_tasks",
            "command_platform_action_utils",
            "command_platform_contracts",
            "command_platform_runtime",
            "command_platform_sdk",
            "command_platform_spatial",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "command-platform-device-contracts": frozenset(
        {
            "builtin_tasks",
            "command_platform_action_utils",
            "command_platform_contracts",
            "command_platform_runtime",
            "command_platform_spatial",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "command-platform-resource-contracts": frozenset(
        {
            "builtin_tasks",
            "command_platform_action_utils",
            "command_platform_contracts",
            "command_platform_runtime",
            "command_platform_spatial",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "command-platform-task-contracts": frozenset(
        {
            "builtin_tasks",
            "command_platform_action_utils",
            "command_platform_contracts",
            "command_platform_runtime",
            "command_platform_spatial",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "command-platform-builtin-task-contracts": frozenset(
        {
            "builtin_tasks",
            "command_platform_action_utils",
            "command_platform_contracts",
            "command_platform_runtime",
            "command_platform_sdk",
            "command_platform_spatial",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "command-platform-example-contracts": frozenset(
        {
            "builtin_tasks",
            "command_platform_action_utils",
            "command_platform_contracts",
            "command_platform_runtime",
            "command_platform_spatial",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "command-platform-inspection-contracts": frozenset(
        {
            "builtin_tasks",
            "command_platform_action_utils",
            "command_platform_runtime",
            "command_platform_spatial",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "command-platform-inspection-server": frozenset(
        {
            "builtin_tasks",
            "command_platform_action_utils",
            "command_platform_runtime",
            "command_platform_spatial",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "command-platform-action-utils": frozenset(
        {
            "builtin_tasks",
            "command_platform",
            "command_platform_contracts",
            "command_platform_runtime",
            "command_platform_spatial",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "command-platform-spatial": frozenset(
        {
            "builtin_tasks",
            "command_platform_action_utils",
            "command_platform_contracts",
            "command_platform_runtime",
            "command_platform_sdk",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "command-platform-device-devkit": frozenset(
        {
            "builtin_tasks",
            "command_platform_action_utils",
            "command_platform_contracts",
            "command_platform_runtime",
            "command_platform_spatial",
            "command_platform_utils",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "command-platform-device-manager": frozenset(
        {
            "builtin_tasks",
            "command_platform_action_utils",
            "command_platform_spatial",
            "command_platform_utils",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "command-platform-device-bt-nodes": frozenset(
        {
            "builtin_tasks",
            "command_platform_action_utils",
            "command_platform_contracts",
            "command_platform_runtime",
            "command_platform_spatial",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "inspection_server",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "command-platform-resource-manager": frozenset(
        {
            "builtin_tasks",
            "command_platform_action_utils",
            "command_platform_spatial",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "command-platform-resource-bt-nodes": frozenset(
        {
            "builtin_tasks",
            "command_platform_action_utils",
            "command_platform_contracts",
            "command_platform_runtime",
            "command_platform_spatial",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "inspection_server",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "command-platform-mock-adapter": frozenset(
        {
            "builtin_tasks",
            "command_platform_action_utils",
            "command_platform_runtime",
            "command_platform_spatial",
            "command_platform_utils",
            "device_manager",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "command-platform-task-devkit": frozenset(
        {
            "builtin_tasks",
            "command_platform",
            "command_platform_action_utils",
            "command_platform_contracts",
            "command_platform_runtime",
            "command_platform_spatial",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "web_gateway",
        }
    ),
    "command-platform-builtin-tasks": frozenset(
        {
            "command_platform_action_utils",
            "command_platform_runtime",
            "command_platform_spatial",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "web_gateway",
        }
    ),
    "command-platform-task-control": frozenset(
        {
            "builtin_tasks",
            "command_platform_action_utils",
            "command_platform_spatial",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "web_gateway",
        }
    ),
    "command-platform-web-gateway": frozenset(
        {
            "builtin_tasks",
            "command_platform_action_utils",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
        }
    ),
    "command-platform-web-gateway-contracts": frozenset(
        {
            "builtin_tasks",
            "command_platform_action_utils",
            "command_platform_contracts",
            "command_platform_runtime",
            "command_platform_sdk",
            "command_platform_spatial",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "command-platform-runtime": frozenset(
        {
            "builtin_tasks",
            "command_platform",
            "command_platform_action_utils",
            "command_platform_contracts",
            "command_platform_sdk",
            "command_platform_spatial",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "command-platform-behavior-tree": frozenset(
        {
            "builtin_tasks",
            "command_platform",
            "command_platform_action_utils",
            "command_platform_contracts",
            "command_platform_runtime",
            "command_platform_spatial",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
}

for _distribution in tuple(POLICIES):
    if _distribution not in {
        "command-platform-behavior-tree",
        "command-platform-device-bt-nodes",
        "command-platform-inspection-server",
        "command-platform-resource-bt-nodes",
    }:
        POLICIES[_distribution] = POLICIES[_distribution] | {"command_platform_behavior_tree"}
    if _distribution != "command-platform-inspection-server":
        POLICIES[_distribution] = POLICIES[_distribution] | {"inspection_server"}

FORBIDDEN_MODULE_PREFIXES: dict[str, frozenset[str]] = {
    "command-platform-common-contracts": frozenset(
        {
            "command_platform.builtin_tasks",
            "command_platform.contracts",
            "command_platform.devices",
            "command_platform.examples",
            "command_platform.resources",
            "command_platform.tasks",
        }
    ),
    "command-platform-device-contracts": frozenset(
        {
            "command_platform.builtin_tasks",
            "command_platform.contracts",
            "command_platform.examples",
            "command_platform.resources",
            "command_platform.tasks",
        }
    ),
    "command-platform-resource-contracts": frozenset(
        {
            "command_platform.builtin_tasks",
            "command_platform.common",
            "command_platform.contracts",
            "command_platform.devices",
            "command_platform.examples",
            "command_platform.tasks",
        }
    ),
    "command-platform-task-contracts": frozenset(
        {
            "command_platform.builtin_tasks",
            "command_platform.common",
            "command_platform.contracts",
            "command_platform.devices",
            "command_platform.examples",
            "command_platform.resources",
        }
    ),
    "command-platform-builtin-task-contracts": frozenset(
        {
            "command_platform.contracts",
            "command_platform.devices",
            "command_platform.examples",
            "command_platform.resources",
            "command_platform.tasks",
        }
    ),
    "command-platform-example-contracts": frozenset(
        {
            "command_platform.builtin_tasks",
            "command_platform.common",
            "command_platform.contracts",
            "command_platform.devices",
            "command_platform.resources",
            "command_platform.tasks",
        }
    ),
    "command-platform-inspection-contracts": frozenset(
        {
            "command_platform.builtin_tasks",
            "command_platform.contracts",
            "command_platform.devices",
            "command_platform.examples",
            "command_platform.resources",
            "command_platform.tasks",
        }
    ),
    "command-platform-inspection-server": frozenset(
        {
            "command_platform.builtin_tasks",
            "command_platform.contracts",
            "command_platform.examples",
            "command_platform.resources",
            "command_platform.tasks",
        }
    ),
    "command-platform-spatial": frozenset(
        {
            "command_platform.builtin_tasks",
            "command_platform.contracts",
            "command_platform.devices",
            "command_platform.examples",
            "command_platform.resources",
            "command_platform.tasks",
        }
    ),
    "command-platform-device-devkit": frozenset(
        {
            "command_platform.builtin_tasks",
            "command_platform.contracts",
            "command_platform.examples",
            "command_platform.resources",
            "command_platform.tasks",
        }
    ),
    "command-platform-device-bt-nodes": frozenset(
        {
            "command_platform.builtin_tasks",
            "command_platform.contracts",
            "command_platform.examples",
            "command_platform.inspection",
            "command_platform.resources",
            "command_platform.tasks",
        }
    ),
    "command-platform-device-manager": frozenset(
        {
            "command_platform.builtin_tasks",
            "command_platform.contracts",
            "command_platform.examples",
            "command_platform.tasks",
        }
    ),
    "command-platform-resource-manager": frozenset(
        {
            "command_platform.builtin_tasks",
            "command_platform.common",
            "command_platform.contracts",
            "command_platform.devices",
            "command_platform.examples",
            "command_platform.tasks",
        }
    ),
    "command-platform-resource-bt-nodes": frozenset(
        {
            "command_platform.builtin_tasks",
            "command_platform.contracts",
            "command_platform.devices",
            "command_platform.examples",
            "command_platform.tasks",
        }
    ),
    "command-platform-mock-adapter": frozenset(
        {
            "command_platform.builtin_tasks",
            "command_platform.contracts",
            "command_platform.examples",
            "command_platform.resources",
            "command_platform.tasks",
        }
    ),
    "command-platform-task-control": frozenset(
        {
            "command_platform.builtin_tasks",
            "command_platform.contracts",
            "command_platform.devices",
            "command_platform.examples",
            "command_platform.resources",
        }
    ),
    "command-platform-builtin-tasks": frozenset(
        {
            "command_platform.contracts",
            "command_platform.examples",
            "command_platform.resources",
            "command_platform.tasks",
        }
    ),
    "command-platform-web-gateway": frozenset(
        {
            "command_platform.contracts",
            "command_platform.examples",
        }
    ),
    "command-platform-web-gateway-contracts": frozenset(
        {
            "command_platform.builtin_tasks",
            "command_platform.contracts",
            "command_platform.examples",
            "command_platform.inspection",
            "command_platform.resources",
            "command_platform.tasks",
        }
    ),
}

for _distribution in tuple(POLICIES):
    if _distribution not in {
        "command-platform-web-gateway",
        "command-platform-web-gateway-contracts",
    }:
        FORBIDDEN_MODULE_PREFIXES[_distribution] = FORBIDDEN_MODULE_PREFIXES.get(
            _distribution,
            frozenset(),
        ) | {"command_platform.web"}

FORBIDDEN_SYMBOLS: dict[str, dict[str, frozenset[str]]] = {
    "command-platform-behavior-tree": {
        "py_trees.trees": frozenset({"BehaviourTree"}),
    },
    "command-platform-web-gateway": {
        "command_platform_sdk": frozenset({"ActionClient"}),
    },
}


class BoundaryConfigurationError(RuntimeError):
    """Raised when current workspace metadata and boundary policies disagree."""


@dataclass(frozen=True)
class ProjectSource:
    """One current workspace project and the package roots checked for it."""

    distribution: str
    package_paths: tuple[Path, ...]
    files: tuple[Path, ...]


def _mapping(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise BoundaryConfigurationError(f"{label} must be a mapping")
    raw = cast(dict[object, object], value)
    result: dict[str, object] = {}
    for key, item in raw.items():
        if not isinstance(key, str):
            raise BoundaryConfigurationError(f"{label} keys must be strings")
        result[key] = item
    return result


def _strings(value: object, *, label: str) -> list[str]:
    if not isinstance(value, list):
        raise BoundaryConfigurationError(f"{label} must be a list")
    raw = cast(list[object], value)
    result: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise BoundaryConfigurationError(f"{label} entries must be non-empty strings")
        result.append(item)
    return result


def _load_toml(path: Path, *, label: str) -> dict[str, object]:
    if path.is_symlink() or not path.is_file():
        raise BoundaryConfigurationError(f"{label} is not a regular file: {path}")
    try:
        return _mapping(tomllib.loads(path.read_text(encoding="utf-8")), label=label)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise BoundaryConfigurationError(f"cannot parse {label}: {exc}") from exc


def discover_project_sources(root: Path) -> list[ProjectSource]:
    """Resolve current workspace members and their Hatch wheel package roots."""
    root_data = _load_toml(root / "pyproject.toml", label="root pyproject.toml")
    tool = _mapping(root_data.get("tool"), label="root [tool]")
    uv = _mapping(tool.get("uv"), label="root [tool.uv]")
    workspace = _mapping(uv.get("workspace"), label="root [tool.uv.workspace]")
    members = _strings(workspace.get("members"), label="workspace members")
    if not members:
        raise BoundaryConfigurationError("workspace members must not be empty")

    projects: list[ProjectSource] = []
    claimed_roots: list[tuple[Path, str]] = []
    for member in members:
        member_root = root / member
        data = _load_toml(
            member_root / "pyproject.toml",
            label=f"{member} pyproject.toml",
        )
        project = _mapping(data.get("project"), label=f"{member} [project]")
        distribution = project.get("name")
        if not isinstance(distribution, str) or not distribution.strip():
            raise BoundaryConfigurationError(f"{member} project name is missing")
        if distribution not in POLICIES:
            raise BoundaryConfigurationError(
                f"workspace project {distribution} has no import-boundary policy"
            )
        if not POLICIES[distribution]:
            raise BoundaryConfigurationError(
                f"workspace project {distribution} has an empty import-boundary policy"
            )

        member_tool = _mapping(data.get("tool"), label=f"{member} [tool]")
        hatch = _mapping(member_tool.get("hatch"), label=f"{member} [tool.hatch]")
        build = _mapping(hatch.get("build"), label=f"{member} [tool.hatch.build]")
        targets = _mapping(build.get("targets"), label=f"{member} hatch targets")
        wheel = _mapping(targets.get("wheel"), label=f"{member} wheel target")
        raw_packages = _strings(wheel.get("packages"), label=f"{member} wheel packages")
        if not raw_packages:
            raise BoundaryConfigurationError(f"{member} has no wheel package paths")

        package_paths: list[Path] = []
        files: list[Path] = []
        for raw_package in raw_packages:
            raw_package_path = member_root / raw_package
            if raw_package_path.is_symlink() or not raw_package_path.is_dir():
                raise BoundaryConfigurationError(
                    f"{distribution} package path is missing or not a directory: "
                    f"{member}/{raw_package}"
                )
            package_path = raw_package_path.resolve()
            try:
                package_path.relative_to(root.resolve())
            except ValueError as exc:
                raise BoundaryConfigurationError(
                    f"{distribution} package path escapes repository: {member}/{raw_package}"
                ) from exc
            for prior_path, prior_project in claimed_roots:
                if (
                    package_path == prior_path
                    or package_path in prior_path.parents
                    or prior_path in package_path.parents
                ):
                    raise BoundaryConfigurationError(
                        f"overlapping package roots for {prior_project} and {distribution}: "
                        f"{prior_path}, {package_path}"
                    )
            claimed_roots.append((package_path, distribution))
            package_files = sorted(
                path for path in package_path.rglob("*.py") if not path.is_symlink()
            )
            if not package_files:
                raise BoundaryConfigurationError(
                    f"{distribution} package path contains no Python sources: "
                    f"{member}/{raw_package}"
                )
            package_paths.append(package_path)
            files.extend(package_files)
        if not files:
            raise BoundaryConfigurationError(f"{distribution} scanned zero Python files")
        projects.append(
            ProjectSource(
                distribution=distribution,
                package_paths=tuple(package_paths),
                files=tuple(sorted(set(files))),
            )
        )

    detected = {project.distribution for project in projects}
    missing_policies = sorted(detected - set(POLICIES))
    if missing_policies:
        raise BoundaryConfigurationError(
            f"workspace projects without boundary policies: {missing_policies!r}"
        )
    return projects


def imported_modules(tree: ast.AST) -> list[tuple[int, str]]:
    """Return imported module names with source line numbers."""
    imports: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imports.append((node.lineno, node.module))
    return imports


def _module_matches_prefix(module: str, prefix: str) -> bool:
    """Return whether one imported module is the prefix or one of its descendants."""
    return module == prefix or module.startswith(f"{prefix}.")


def forbidden_symbol_violations(
    tree: ast.AST,
    *,
    rules: dict[str, frozenset[str]],
) -> list[tuple[int, str]]:
    """Return banned symbols imported from restricted modules."""
    violations: list[tuple[int, str]] = []
    module_aliases: dict[str, str] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in rules:
                    module_aliases[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            forbidden = rules.get(node.module)
            if forbidden is None:
                continue
            for alias in node.names:
                if alias.name in forbidden:
                    violations.append((node.lineno, f"{node.module}.{alias.name}"))

    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in module_aliases
        ):
            module_name = module_aliases[node.value.id]
            forbidden = rules.get(module_name)
            if forbidden is not None and node.attr in forbidden:
                violations.append((node.lineno, f"{module_name}.{node.attr}"))
    return violations


def collect_violations(root: Path) -> tuple[int, list[str]]:
    """Inspect current workspace sources and return file count plus violations."""
    root = root.resolve()
    projects = discover_project_sources(root)
    file_count = 0
    violations: list[str] = []
    for project in projects:
        forbidden_roots = POLICIES[project.distribution]
        forbidden_prefixes = FORBIDDEN_MODULE_PREFIXES.get(project.distribution, frozenset())
        if project.distribution not in {
            "command-platform-inspection-contracts",
            "command-platform-inspection-server",
        }:
            forbidden_prefixes = forbidden_prefixes | {"command_platform.inspection"}
        if not forbidden_roots:
            raise BoundaryConfigurationError(
                f"{project.distribution} has an empty import-boundary policy"
            )
        for path in project.files:
            file_count += 1
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            except (OSError, SyntaxError) as exc:
                raise BoundaryConfigurationError(f"cannot parse {path}: {exc}") from exc
            relative = path.relative_to(root).as_posix()
            for line, imported_module in imported_modules(tree):
                imported_root = imported_module.split(".", 1)[0]
                if imported_root in forbidden_roots:
                    violations.append(
                        f"{relative}:{line}: forbidden import root {imported_root!r} "
                        f"for {project.distribution}"
                    )
                    continue
                for forbidden_prefix in forbidden_prefixes:
                    if _module_matches_prefix(imported_module, forbidden_prefix):
                        violations.append(
                            f"{relative}:{line}: forbidden import module {forbidden_prefix!r} "
                            f"for {project.distribution}"
                        )
                        break
            symbol_rules = FORBIDDEN_SYMBOLS.get(project.distribution)
            if symbol_rules is not None:
                for line, symbol in forbidden_symbol_violations(tree, rules=symbol_rules):
                    violations.append(
                        f"{relative}:{line}: forbidden import symbol {symbol!r} "
                        f"for {project.distribution}"
                    )
    if file_count == 0:
        raise BoundaryConfigurationError("import boundary scan inspected zero Python files")
    return file_count, violations


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=ROOT,
        help="Repository root to inspect (defaults to this repository)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        file_count, violations = collect_violations(cast(Path, args.root))
    except BoundaryConfigurationError as exc:
        print(f"Import boundary checks failed: {exc}", file=sys.stderr)
        return 1
    if violations:
        print("Import boundary checks failed:", file=sys.stderr)
        for violation in violations:
            print(f" - {violation}", file=sys.stderr)
        return 1
    print(f"Import boundary checks passed: {file_count} Python source files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
