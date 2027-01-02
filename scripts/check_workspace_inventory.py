#!/usr/bin/env python3
"""Validate workspace project metadata and all configured quality-check coverage."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import yaml
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]

CURRENT_DISTRIBUTIONS = frozenset(
    {
        "command-platform-builtin-tasks",
        "command-platform-builtin-task-contracts",
        "command-platform-action-utils",
        "command-platform-behavior-tree",
        "command-platform-common-contracts",
        "command-platform-device-bt-nodes",
        "command-platform-device-contracts",
        "command-platform-device-devkit",
        "command-platform-device-manager",
        "command-platform-example-contracts",
        "command-platform-inspection-contracts",
        "command-platform-inspection-server",
        "command-platform-mock-adapter",
        "command-platform-resource-bt-nodes",
        "command-platform-resource-contracts",
        "command-platform-resource-manager",
        "command-platform-runtime",
        "command-platform-sdk",
        "command-platform-spatial",
        "command-platform-task-control",
        "command-platform-task-contracts",
        "command-platform-task-devkit",
        "command-platform-web-gateway-contracts",
        "command-platform-web-gateway",
    }
)
EXTERNAL_TRACKED_PROJECTS = frozenset(
    {
        "examples/task_control/example_plugin/pyproject.toml",
        "tests/fixtures/bt_plugins/example_broken/pyproject.toml",
        "tests/fixtures/bt_plugins/example_duplicate_entry/pyproject.toml",
        "tests/fixtures/bt_plugins/example_good/pyproject.toml",
        "tests/fixtures/bt_plugins/example_node_conflict/pyproject.toml",
        "tests/fixtures/bt_plugins/example_registration_broken/pyproject.toml",
    }
)
REQUIRED_COVERAGE_MINIMUMS: dict[str, tuple[float, float, bool]] = {
    "sdk": (90.0, 85.0, True),
    "action_utils": (90.0, 85.0, True),
    "spatial": (90.0, 85.0, True),
    "runtime_support": (90.0, 85.0, True),
    "behavior_tree": (90.0, 85.0, True),
    "behavior_tree_lifecycle": (95.0, 95.0, True),
    "device_bt_nodes": (90.0, 85.0, True),
    "resource_bt_nodes": (90.0, 85.0, True),
    "with_resource_lifecycle": (95.0, 95.0, True),
    "inspection_server": (90.0, 85.0, True),
    "state_machine": (95.0, 95.0, True),
    "preemption": (95.0, 95.0, True),
    "contract_bindings": (90.0, 85.0, True),
}
REQUIRED_PRECOMMIT_HOOKS = frozenset(
    {
        "ruff-format",
        "ruff-lint",
        "pyright",
        "buf-contracts",
        "contract-types",
        "import-boundaries",
        "workspace-inventory",
    }
)
REQUIRED_WORKFLOW_COMMANDS = (
    "pre-commit run --all-files",
    "scripts/run_coverage_checks.sh",
    "scripts/check_negative_gates.py",
    "scripts/check_contract_install.py",
    "scripts/check_behavior_tree_delivery.py",
    "scripts/check_behavior_tree_plugin_delivery.py",
    "scripts/check_inspection_delivery.py",
    "scripts/check_phase2_delivery.py",
    "scripts/check_site_packages.py",
    "scripts/check_task_plugin_delivery.py",
    "scripts/check_web_protocol_samples.py",
    "docker compose -f infra/router/compose.yaml config --quiet",
    "pnpm run test:coverage",
)


class WorkspaceInventoryError(RuntimeError):
    """Raised when workspace metadata and configured checks disagree."""


def _mapping(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise WorkspaceInventoryError(f"{label} must be a mapping")
    raw = cast(dict[object, object], value)
    result: dict[str, object] = {}
    for key, item in raw.items():
        if not isinstance(key, str):
            raise WorkspaceInventoryError(f"{label} keys must be strings")
        result[key] = item
    return result


def _strings(value: object, *, label: str) -> list[str]:
    if not isinstance(value, list):
        raise WorkspaceInventoryError(f"{label} must be a list")
    raw = cast(list[object], value)
    result: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise WorkspaceInventoryError(f"{label} entries must be non-empty strings")
        result.append(item)
    return result


def _load_toml(path: Path, *, label: str) -> dict[str, object]:
    if path.is_symlink() or not path.is_file():
        raise WorkspaceInventoryError(f"{label} is not a regular file: {path}")
    try:
        return _mapping(tomllib.loads(path.read_text(encoding="utf-8")), label=label)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise WorkspaceInventoryError(f"cannot parse {label}: {exc}") from exc


def _tracked_files(root: Path) -> set[str]:
    result = subprocess.run(
        ["git", "-C", str(root), "ls-files"],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise WorkspaceInventoryError(f"git ls-files failed: {result.stderr.strip()}")
    return {line for line in result.stdout.splitlines() if line}


@dataclass(frozen=True)
class ProjectInventory:
    """One workspace package discovered from its project metadata."""

    member: str
    distribution: str
    version: str
    packages: tuple[str, ...]
    import_roots: tuple[str, ...]
    tests: str
    internal_dependencies: tuple[str, ...]
    external_dependencies: tuple[str, ...]
    entry_points: dict[str, dict[str, str]]
    scripts: dict[str, str]
    module_commands: tuple[str, ...]
    imported_roots: tuple[str, ...]
    package_resources: tuple[str, ...]

    def as_json(self) -> dict[str, object]:
        stdlib = sys.stdlib_module_names | {"__future__"}
        return {
            "member": self.member,
            "distribution": self.distribution,
            "version": self.version,
            "packages": list(self.packages),
            "import_roots": list(self.import_roots),
            "tests": self.tests,
            "internal_dependencies": list(self.internal_dependencies),
            "external_dependencies": list(self.external_dependencies),
            "entry_points": self.entry_points,
            "scripts": self.scripts,
            "module_commands": list(self.module_commands),
            "imported_roots": list(self.imported_roots),
            "non_stdlib_imports": [root for root in self.imported_roots if root not in stdlib],
            "package_resources": list(self.package_resources),
        }


def _entry_points(project: dict[str, object], *, label: str) -> dict[str, dict[str, str]]:
    raw_table = project.get("entry-points", {})
    table = _mapping(raw_table, label=f"{label} entry-points")
    result: dict[str, dict[str, str]] = {}
    for group, raw_entries in sorted(table.items()):
        entries = _mapping(raw_entries, label=f"{label} entry-points.{group}")
        rendered: dict[str, str] = {}
        for name, value in sorted(entries.items()):
            if not isinstance(value, str) or not value.strip():
                raise WorkspaceInventoryError(f"{label} entry point {name} must be a string")
            rendered[name] = value
        result[group] = rendered
    return result


def _string_mapping(value: object, *, label: str) -> dict[str, str]:
    table = _mapping(value, label=label)
    result: dict[str, str] = {}
    for key, raw in sorted(table.items()):
        if not isinstance(raw, str) or not raw.strip():
            raise WorkspaceInventoryError(f"{label}.{key} must be a non-empty string")
        result[key] = raw
    return result


def _imported_roots(paths: list[Path]) -> tuple[str, ...]:
    roots: set[str] = set()
    for path in paths:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError) as exc:
            raise WorkspaceInventoryError(f"cannot parse Python source {path}: {exc}") from exc
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots.update(alias.name.split(".", 1)[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                roots.add(node.module.split(".", 1)[0])
    return tuple(sorted(roots))


def _dependencies(
    raw_dependencies: object,
    *,
    internal_names: frozenset[str],
    label: str,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    dependencies = _strings(raw_dependencies, label=f"{label} dependencies")
    internal: list[str] = []
    external: list[str] = []
    for raw in dependencies:
        try:
            requirement = Requirement(raw)
        except InvalidRequirement as exc:
            raise WorkspaceInventoryError(f"{label} has invalid dependency {raw!r}: {exc}") from exc
        target = internal if canonicalize_name(requirement.name) in internal_names else external
        target.append(raw)
    return tuple(sorted(internal)), tuple(sorted(external))


def collect_inventory(root: Path) -> dict[str, object]:
    """Read workspace metadata and validate that every current project is covered."""
    root = root.resolve()
    root_data = _load_toml(root / "pyproject.toml", label="root pyproject.toml")
    tool = _mapping(root_data.get("tool"), label="root [tool]")
    uv = _mapping(tool.get("uv"), label="root [tool.uv]")
    workspace = _mapping(uv.get("workspace"), label="root [tool.uv.workspace]")
    members = _strings(workspace.get("members"), label="root workspace members")
    if len(members) != len(set(members)):
        raise WorkspaceInventoryError("workspace members must be unique")

    member_pyprojects = {f"{member.rstrip('/')}/pyproject.toml" for member in members}
    tracked_pyprojects = {
        path for path in _tracked_files(root) if Path(path).name == "pyproject.toml"
    }
    expected_pyprojects = {"pyproject.toml", *member_pyprojects, *EXTERNAL_TRACKED_PROJECTS}
    if tracked_pyprojects != expected_pyprojects:
        missing = sorted(expected_pyprojects - tracked_pyprojects)
        extra = sorted(tracked_pyprojects - expected_pyprojects)
        raise WorkspaceInventoryError(
            f"tracked pyproject.toml coverage differs: missing={missing!r}, unexpected={extra!r}"
        )

    project_data: dict[str, dict[str, object]] = {}
    distribution_names: list[str] = []
    for member in members:
        data = _load_toml(root / member / "pyproject.toml", label=f"{member} pyproject.toml")
        project = _mapping(data.get("project"), label=f"{member} [project]")
        name = project.get("name")
        version = project.get("version")
        if not isinstance(name, str) or not name.strip():
            raise WorkspaceInventoryError(f"{member} project.name must be a non-empty string")
        if not isinstance(version, str) or not version.strip():
            raise WorkspaceInventoryError(f"{member} project.version must be a non-empty string")
        distribution_names.append(name)
        project_data[member] = {"project": project, "data": data}

    if len(distribution_names) != len(set(distribution_names)):
        raise WorkspaceInventoryError("workspace distribution names must be unique")
    actual_distributions = frozenset(distribution_names)
    if actual_distributions != CURRENT_DISTRIBUTIONS:
        missing = sorted(CURRENT_DISTRIBUTIONS - actual_distributions)
        extra = sorted(actual_distributions - CURRENT_DISTRIBUTIONS)
        raise WorkspaceInventoryError(
            f"workspace distribution set differs: missing={missing!r}, unexpected={extra!r}"
        )

    internal_names = frozenset(canonicalize_name(name) for name in distribution_names)
    projects: list[ProjectInventory] = []
    for member in members:
        entry = project_data[member]
        project = cast(dict[str, object], entry["project"])
        data = cast(dict[str, object], entry["data"])
        tool_data = _mapping(data.get("tool"), label=f"{member} [tool]")
        hatch = _mapping(tool_data.get("hatch"), label=f"{member} [tool.hatch]")
        build = _mapping(hatch.get("build"), label=f"{member} [tool.hatch.build]")
        targets = _mapping(build.get("targets"), label=f"{member} hatch targets")
        wheel = _mapping(targets.get("wheel"), label=f"{member} hatch wheel target")
        packages = tuple(_strings(wheel.get("packages"), label=f"{member} wheel packages"))
        if not packages:
            raise WorkspaceInventoryError(f"{member} must declare at least one wheel package")

        import_roots: list[str] = []
        module_commands: list[str] = []
        all_python_files: list[Path] = []
        package_resources: list[str] = []
        for package in packages:
            package_path = root / member / package
            if package_path.is_symlink() or not package_path.is_dir():
                raise WorkspaceInventoryError(
                    f"{member} wheel package path is missing or not a directory: {package}"
                )
            source_files = sorted(package_path.rglob("*.py"))
            if not source_files:
                raise WorkspaceInventoryError(
                    f"{member} wheel package contains no Python sources: {package}"
                )
            all_python_files.extend(source_files)
            package_resources.extend(
                path.relative_to(root).as_posix()
                for path in sorted(package_path.rglob("*"))
                if path.is_file()
                and path.suffix != ".py"
                and "__pycache__" not in path.parts
                and not path.is_symlink()
            )
            if not list(package_path.rglob("py.typed")):
                raise WorkspaceInventoryError(f"{member} wheel package lacks py.typed: {package}")
            package_parts = Path(package).parts
            if len(package_parts) < 2 or package_parts[0] != "src":
                raise WorkspaceInventoryError(
                    f"{member} wheel package must be below src/: {package}"
                )
            import_roots.append(package_parts[1])
            if (package_path / "__main__.py").is_file():
                module_commands.append(package_parts[1])

        tests_path = root / member / "tests"
        if tests_path.is_symlink() or not tests_path.is_dir():
            raise WorkspaceInventoryError(f"{member} test directory is missing: {member}/tests")
        if not list(tests_path.rglob("test_*.py")):
            raise WorkspaceInventoryError(f"{member} test directory contains no test_*.py files")

        internal_dependencies, external_dependencies = _dependencies(
            project.get("dependencies", []),
            internal_names=internal_names,
            label=f"{member} project",
        )
        projects.append(
            ProjectInventory(
                member=member,
                distribution=cast(str, project["name"]),
                version=cast(str, project["version"]),
                packages=packages,
                import_roots=tuple(sorted(set(import_roots))),
                tests=f"{member}/tests",
                internal_dependencies=internal_dependencies,
                external_dependencies=external_dependencies,
                entry_points=_entry_points(project, label=f"{member} project"),
                scripts=_string_mapping(project.get("scripts", {}), label=f"{member} scripts"),
                module_commands=tuple(sorted(module_commands)),
                imported_roots=_imported_roots(all_python_files),
                package_resources=tuple(sorted(package_resources)),
            )
        )

    _validate_tool_coverage(root, root_data, projects)
    return {
        "schema_version": 1,
        "uv_lock_sha256": hashlib.sha256((root / "uv.lock").read_bytes()).hexdigest(),
        "project_count": len(projects),
        "projects": [project.as_json() for project in projects],
        "tracked_external_projects": [
            {"path": path, "kind": "external_test_plugin"}
            for path in sorted(EXTERNAL_TRACKED_PROJECTS)
        ],
    }


def _validate_tool_coverage(
    root: Path,
    root_data: dict[str, object],
    projects: list[ProjectInventory],
) -> None:
    tool = _mapping(root_data.get("tool"), label="root [tool]")
    ruff = _mapping(tool.get("ruff"), label="root [tool.ruff]")
    ruff_sources = set(_strings(ruff.get("src"), label="root [tool.ruff].src"))
    pyright = _mapping(tool.get("pyright"), label="root [tool.pyright]")
    pyright_include = set(_strings(pyright.get("include"), label="root [tool.pyright].include"))
    pytest = _mapping(tool.get("pytest"), label="root [tool.pytest]")
    pytest_options = _mapping(pytest.get("ini_options"), label="root pytest.ini_options")
    testpaths = set(_strings(pytest_options.get("testpaths"), label="pytest testpaths"))

    for project in projects:
        source_entry = f"{project.member}/src"
        if source_entry not in ruff_sources:
            raise WorkspaceInventoryError(f"Ruff does not cover {source_entry}")
        if source_entry not in pyright_include:
            raise WorkspaceInventoryError(f"Pyright does not include {source_entry}")
        if project.tests not in pyright_include:
            raise WorkspaceInventoryError(f"Pyright does not include {project.tests}")
        if project.member not in testpaths:
            raise WorkspaceInventoryError(f"pytest testpaths does not cover {project.member}")

    policy_path = root / "coverage-policy.json"
    try:
        policy = _mapping(
            json.loads(policy_path.read_text(encoding="utf-8")),
            label="coverage-policy.json",
        )
    except (OSError, json.JSONDecodeError) as exc:
        raise WorkspaceInventoryError(f"cannot parse coverage-policy.json: {exc}") from exc
    if policy.get("changed_lines_min") != 90.0:
        raise WorkspaceInventoryError("coverage-policy.json changed_lines_min must remain 90.0")
    raw_scopes = policy.get("scopes")
    if not isinstance(raw_scopes, list):
        raise WorkspaceInventoryError("coverage-policy.json scopes must be a list")
    scopes: dict[str, dict[str, object]] = {}
    for index, raw_scope in enumerate(cast(list[object], raw_scopes)):
        scope = _mapping(raw_scope, label=f"coverage scope[{index}]")
        name = scope.get("name")
        if not isinstance(name, str) or not name or name in scopes:
            raise WorkspaceInventoryError(
                f"coverage scope[{index}] has a missing, empty, or duplicate name"
            )
        scopes[name] = scope
        includes = _strings(scope.get("include"), label=f"coverage scope {name} include")
        if not includes:
            raise WorkspaceInventoryError(f"coverage scope {name} has no include patterns")
        matched: set[Path] = set()
        for pattern in includes:
            matched.update(path for path in root.glob(pattern) if path.is_file())
        if not matched:
            raise WorkspaceInventoryError(f"coverage scope {name} matches no files: {includes!r}")

    for name, (line_min, branch_min, required) in REQUIRED_COVERAGE_MINIMUMS.items():
        scope = scopes.get(name)
        if scope is None:
            raise WorkspaceInventoryError(f"coverage scope {name} is missing")
        raw_line = scope.get("line_min")
        raw_branch = scope.get("branch_min")
        if not isinstance(raw_line, (int, float)) or float(raw_line) < line_min:
            raise WorkspaceInventoryError(
                f"coverage scope {name} line_min must be at least {line_min}"
            )
        if not isinstance(raw_branch, (int, float)) or float(raw_branch) < branch_min:
            raise WorkspaceInventoryError(
                f"coverage scope {name} branch_min must be at least {branch_min}"
            )
        if scope.get("required") is not required:
            raise WorkspaceInventoryError(f"coverage scope {name} required must be {required!r}")

    precommit_path = root / ".pre-commit-config.yaml"
    try:
        precommit = _mapping(
            yaml.load(precommit_path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader),
            label=".pre-commit-config.yaml",
        )
    except (OSError, yaml.YAMLError) as exc:
        raise WorkspaceInventoryError(f"cannot parse .pre-commit-config.yaml: {exc}") from exc
    raw_repos = precommit.get("repos")
    if not isinstance(raw_repos, list):
        raise WorkspaceInventoryError("pre-commit repos must be a list")
    hooks: set[str] = set()
    for index, raw_repo in enumerate(cast(list[object], raw_repos)):
        repo = _mapping(raw_repo, label=f"pre-commit repo[{index}]")
        raw_hooks = repo.get("hooks")
        if not isinstance(raw_hooks, list):
            continue
        for hook_index, raw_hook in enumerate(cast(list[object], raw_hooks)):
            hook = _mapping(raw_hook, label=f"pre-commit repo[{index}].hooks[{hook_index}]")
            hook_id = hook.get("id")
            if isinstance(hook_id, str):
                hooks.add(hook_id)
    missing_hooks = sorted(REQUIRED_PRECOMMIT_HOOKS - hooks)
    if missing_hooks:
        raise WorkspaceInventoryError(f"pre-commit hooks are missing: {missing_hooks!r}")

    for workflow_name in ("docs-check.yml", "workspace-check.yml"):
        workflow_path = root / ".github" / "workflows" / workflow_name
        _validate_workflow_triggers(workflow_path)

    workflow_path = root / ".github" / "workflows" / "workspace-check.yml"
    workflow_text = workflow_path.read_text(encoding="utf-8")
    for command in REQUIRED_WORKFLOW_COMMANDS:
        if command not in workflow_text:
            raise WorkspaceInventoryError(f"workspace workflow is missing command: {command}")


def _validate_workflow_triggers(path: Path) -> None:
    try:
        workflow = _mapping(
            yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader),
            label=path.name,
        )
    except (OSError, yaml.YAMLError) as exc:
        raise WorkspaceInventoryError(f"cannot parse {path}: {exc}") from exc
    triggers = _mapping(workflow.get("on"), label=f"{path.name} on")
    for event in ("pull_request", "push"):
        if event not in triggers:
            raise WorkspaceInventoryError(f"{path.name} must run on {event}")
        trigger = _mapping(triggers[event], label=f"{path.name} on.{event}")
        for forbidden in ("paths", "paths-ignore"):
            if forbidden in trigger:
                raise WorkspaceInventoryError(
                    f"{path.name} must not use {forbidden}; required checks cannot be path-skipped"
                )
        branches = trigger.get("branches")
        if branches is not None and (not isinstance(branches, list) or "main" not in branches):
            raise WorkspaceInventoryError(f"{path.name} {event} must target main")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="Repository root")
    parser.add_argument("--output", type=Path, help="Write the complete inventory as JSON")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        inventory = collect_inventory(args.root)
    except WorkspaceInventoryError as exc:
        print(f"Workspace inventory check failed: {exc}", file=sys.stderr)
        return 1
    if args.output is not None:
        output = args.output.expanduser().resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(inventory, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    print(
        f"Workspace inventory check passed: {inventory['project_count']} projects, "
        "Ruff/Pyright/pytest/coverage/pre-commit/CI coverage verified."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
