#!/usr/bin/env python3
"""Reject dependency-direction violations between public workspace packages."""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

FORBIDDEN: dict[str, frozenset[str]] = {
    "sdk/src": frozenset(
        {
            "builtin_tasks",
            "command_platform_runtime",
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
    "contracts/src": frozenset(
        {
            "builtin_tasks",
            "command_platform_runtime",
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
    "utils/src": frozenset(
        {
            "builtin_tasks",
            "command_platform_runtime",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "device_devkit/src": frozenset(
        {
            "builtin_tasks",
            "command_platform_runtime",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "device_manager/src": frozenset(
        {
            "builtin_tasks",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "resource_manager/src": frozenset(
        {
            "builtin_tasks",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "adapters/mock/src": frozenset(
        {
            "builtin_tasks",
            "command_platform_runtime",
            "command_platform_utils",
            "device_manager",
            "resource_manager",
            "task_control",
            "task_devkit",
            "web_gateway",
        }
    ),
    "task_devkit/src": frozenset(
        {
            "builtin_tasks",
            "command_platform_runtime",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "web_gateway",
        }
    ),
    "tasks/builtin/src": frozenset(
        {
            "command_platform_runtime",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "web_gateway",
        }
    ),
    "task_control/src": frozenset(
        {
            "builtin_tasks",
            "command_platform_utils",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "web_gateway",
        }
    ),
    "web_gateway/src": frozenset(
        {
            "builtin_tasks",
            "device_devkit",
            "device_manager",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "task_devkit",
        }
    ),
    "runtime_support/src": frozenset(
        {
            "builtin_tasks",
            "command_platform_contracts",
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
}

FORBIDDEN_SYMBOLS: dict[str, dict[str, frozenset[str]]] = {
    "web_gateway/src": {
        "command_platform_sdk": frozenset({"ActionClient"}),
    },
}


def imported_roots(tree: ast.AST) -> list[tuple[int, str]]:
    """Return imported top-level module roots with source line numbers."""
    imports: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append((node.lineno, alias.name.split(".", 1)[0]))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imports.append((node.lineno, node.module.split(".", 1)[0]))
    return imports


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
    """Inspect configured source trees and return file count plus violations."""
    file_count = 0
    violations: list[str] = []
    for source_name, forbidden_roots in FORBIDDEN.items():
        source_root = root / source_name
        if not source_root.exists():
            continue
        for path in sorted(source_root.rglob("*.py")):
            file_count += 1
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            relative = path.relative_to(root).as_posix()
            for line, imported_root in imported_roots(tree):
                if imported_root in forbidden_roots:
                    violations.append(f"{relative}:{line}: forbidden import root {imported_root!r}")
            symbol_rules = FORBIDDEN_SYMBOLS.get(source_name)
            if symbol_rules is not None:
                for line, symbol in forbidden_symbol_violations(tree, rules=symbol_rules):
                    violations.append(f"{relative}:{line}: forbidden import symbol {symbol!r}")
    return file_count, violations


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path.cwd(),
        help="Repository root to inspect (defaults to the current directory)",
    )
    return parser.parse_args()


def main() -> int:
    """Run import-boundary checks and return the process exit code."""
    args = parse_args()
    file_count, violations = collect_violations(args.root.resolve())
    if violations:
        print("Import boundary checks failed:", file=sys.stderr)
        for violation in violations:
            print(f" - {violation}", file=sys.stderr)
        return 1
    print(f"Import boundary checks passed: {file_count} Python source files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
