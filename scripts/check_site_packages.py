#!/usr/bin/env python3
"""Validate Mock site roots and select workspace wheels from actual METADATA."""

from __future__ import annotations

import argparse
import configparser
import hashlib
import json
import re
import shutil
import sys
import tomllib
import zipfile
from collections import deque
from dataclasses import dataclass
from email.parser import Parser
from email.policy import compat32
from pathlib import Path
from typing import cast

import yaml
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_VERSION = 1
PYTHON_MODULE_PATTERN = re.compile(r"(?:^|\s)-m\s+([A-Za-z_][A-Za-z0-9_]*)")
PLUGIN_GROUP_TYPES = {
    "command_platform.adapters": "adapters",
    "command_platform.resources": "resources",
    "command_platform.tasks": "tasks",
}


class SiteSelectionError(RuntimeError):
    """Raised when roots, wheel metadata, or staging violate site selection."""


@dataclass(frozen=True)
class WorkspaceProject:
    """One workspace distribution and its importable top-level roots."""

    distribution: str
    canonical_name: str
    version: str
    import_roots: tuple[str, ...]
    plugins: dict[str, dict[str, str]]

    @property
    def has_plugins(self) -> bool:
        return any(
            group in PLUGIN_GROUP_TYPES and entries for group, entries in self.plugins.items()
        )


@dataclass(frozen=True)
class WheelPackage:
    """Metadata read from one built wheel."""

    distribution: str
    canonical_name: str
    version: str
    path: Path
    requires_dist: tuple[str, ...]


def _mapping(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise SiteSelectionError(f"{label} must be a mapping")
    raw = cast(dict[object, object], value)
    result: dict[str, object] = {}
    for key, item in raw.items():
        if not isinstance(key, str):
            raise SiteSelectionError(f"{label} keys must be strings")
        result[key] = item
    return result


def _strings(value: object, *, label: str) -> list[str]:
    if not isinstance(value, list):
        raise SiteSelectionError(f"{label} must be a list")
    raw = cast(list[object], value)
    result: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise SiteSelectionError(f"{label} entries must be non-empty strings")
        result.append(item)
    return result


def _load_toml(path: Path, *, label: str) -> dict[str, object]:
    if path.is_symlink() or not path.is_file():
        raise SiteSelectionError(f"{label} is not a regular file: {path}")
    try:
        return _mapping(tomllib.loads(path.read_text(encoding="utf-8")), label=label)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise SiteSelectionError(f"cannot parse {label}: {exc}") from exc


def _entry_points(project: dict[str, object], *, label: str) -> dict[str, dict[str, str]]:
    table = _mapping(project.get("entry-points", {}), label=f"{label} entry-points")
    result: dict[str, dict[str, str]] = {}
    for group, raw_entries in sorted(table.items()):
        entries = _mapping(raw_entries, label=f"{label} entry-points.{group}")
        rendered: dict[str, str] = {}
        for name, raw_target in sorted(entries.items()):
            if not isinstance(raw_target, str) or not raw_target.strip():
                raise SiteSelectionError(f"{label} entry point {name} must be a string")
            rendered[name] = raw_target
        result[group] = rendered
    return result


def load_workspace_projects(workspace_root: Path) -> dict[str, WorkspaceProject]:
    """Read workspace distributions, import roots, and plugin declarations."""
    data = _load_toml(workspace_root / "pyproject.toml", label="workspace pyproject.toml")
    tool = _mapping(data.get("tool"), label="workspace [tool]")
    uv = _mapping(tool.get("uv"), label="workspace [tool.uv]")
    workspace = _mapping(uv.get("workspace"), label="workspace [tool.uv.workspace]")
    members = _strings(workspace.get("members"), label="workspace members")
    projects: dict[str, WorkspaceProject] = {}
    for member in members:
        member_data = _load_toml(
            workspace_root / member / "pyproject.toml",
            label=f"{member} pyproject.toml",
        )
        project = _mapping(member_data.get("project"), label=f"{member} [project]")
        name = project.get("name")
        version = project.get("version")
        if not isinstance(name, str) or not name.strip():
            raise SiteSelectionError(f"{member} project name is missing")
        if not isinstance(version, str) or not version.strip():
            raise SiteSelectionError(f"{member} project version is missing")
        canonical = str(canonicalize_name(name))
        if canonical in projects:
            raise SiteSelectionError(f"duplicate workspace distribution: {name}")

        member_tool = _mapping(member_data.get("tool"), label=f"{member} [tool]")
        hatch = _mapping(member_tool.get("hatch"), label=f"{member} [tool.hatch]")
        build = _mapping(hatch.get("build"), label=f"{member} [tool.hatch.build]")
        targets = _mapping(build.get("targets"), label=f"{member} hatch targets")
        wheel = _mapping(targets.get("wheel"), label=f"{member} wheel target")
        packages = _strings(wheel.get("packages"), label=f"{member} wheel packages")
        import_roots = sorted(
            {
                Path(package).parts[1]
                for package in packages
                if len(Path(package).parts) >= 2 and Path(package).parts[0] == "src"
            }
        )
        if not import_roots:
            raise SiteSelectionError(f"{member} has no src/ wheel packages")
        plugins = _entry_points(project, label=f"{member} project")
        projects[canonical] = WorkspaceProject(
            distribution=name,
            canonical_name=canonical,
            version=version,
            import_roots=tuple(import_roots),
            plugins=plugins,
        )
    return projects


def load_roots(path: Path) -> list[str]:
    """Load the explicit direct roots declared for the site."""
    data = _load_toml(path, label="site roots TOML")
    if data.get("schema_version") != SCHEMA_VERSION:
        raise SiteSelectionError(f"roots file schema_version must be {SCHEMA_VERSION}")
    raw_roots = _strings(data.get("roots"), label="roots")
    if not raw_roots:
        raise SiteSelectionError("roots must not be empty")
    roots = [str(canonicalize_name(root)) for root in raw_roots]
    if len(roots) != len(set(roots)):
        raise SiteSelectionError("roots must not contain duplicate distributions")
    return roots


def _workspace_plugin_index(
    projects: dict[str, WorkspaceProject],
) -> dict[str, dict[str, set[str]]]:
    index: dict[str, dict[str, set[str]]] = {"adapters": {}, "resources": {}, "tasks": {}}
    for project in projects.values():
        for group, plugin_type in PLUGIN_GROUP_TYPES.items():
            for plugin_name in project.plugins.get(group, {}):
                index[plugin_type].setdefault(plugin_name, set()).add(project.canonical_name)
    return index


def expected_site_roots(workspace_root: Path, deploy_dir: Path) -> set[str]:
    """Derive required roots from supervisor commands and configured plugins."""
    projects = load_workspace_projects(workspace_root)
    root_owners: dict[str, set[str]] = {}
    for project in projects.values():
        for import_root in project.import_roots:
            root_owners.setdefault(import_root, set()).add(project.canonical_name)

    supervisor = configparser.ConfigParser(interpolation=None)
    supervisor_path = deploy_dir / "supervisord.conf"
    try:
        supervisor.read(supervisor_path, encoding="utf-8")
    except OSError as exc:
        raise SiteSelectionError(f"cannot read {supervisor_path}: {exc}") from exc
    if not supervisor.sections():
        raise SiteSelectionError(f"supervisord.conf contains no sections: {supervisor_path}")

    required: set[str] = set()
    for section in supervisor.sections():
        if not section.startswith("program:") or section == "program:zenoh-router":
            continue
        command = supervisor[section].get("command", "")
        match = PYTHON_MODULE_PATTERN.search(command)
        if match is None:
            raise SiteSelectionError(f"{section} does not declare a Python -m service module")
        module = match.group(1)
        owners = root_owners.get(module, set())
        if len(owners) != 1:
            raise SiteSelectionError(
                f"{section} module {module!r} maps to {sorted(owners)!r}, expected one owner"
            )
        required.update(owners)

    installed_plugins = {
        project.canonical_name for project in projects.values() if project.has_plugins
    }
    required.update(installed_plugins)

    config_path = deploy_dir / "config" / "device-manager.yaml"
    try:
        raw_config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise SiteSelectionError(f"cannot parse {config_path}: {exc}") from exc
    config = _mapping(raw_config, label="device-manager.yaml")

    resources = _mapping(config.get("resources"), label="device-manager.yaml resources")
    required_resource_types: set[str] = set()
    for name, raw_resource in resources.items():
        resource = _mapping(raw_resource, label=f"resource {name}")
        plugin_type = resource.get("type")
        if not isinstance(plugin_type, str) or not plugin_type:
            raise SiteSelectionError(f"resource {name} has no plugin type")
        required_resource_types.add(plugin_type)

    raw_adapters = config.get("adapters")
    if not isinstance(raw_adapters, list) or not raw_adapters:
        raise SiteSelectionError("device-manager.yaml adapters must be a non-empty list")
    required_adapter_types: set[str] = set()
    for index, raw_adapter in enumerate(cast(list[object], raw_adapters)):
        adapter = _mapping(raw_adapter, label=f"device-manager.yaml adapters[{index}]")
        plugin_type = adapter.get("type")
        if not isinstance(plugin_type, str) or not plugin_type:
            raise SiteSelectionError(f"adapter[{index}] has no plugin type")
        required_adapter_types.add(plugin_type)

    plugin_index = _workspace_plugin_index(projects)
    missing_resources = sorted(required_resource_types - set(plugin_index["resources"]))
    missing_adapters = sorted(required_adapter_types - set(plugin_index["adapters"]))
    if missing_resources or missing_adapters:
        raise SiteSelectionError(
            "site configuration references unavailable plugins: "
            f"resources={missing_resources!r}, adapters={missing_adapters!r}"
        )
    return required


def validate_roots(root_names: list[str], *, workspace_root: Path, deploy_dir: Path) -> None:
    """Require roots.toml to agree with services, plugins, and site configuration."""
    expected = expected_site_roots(workspace_root, deploy_dir)
    actual = set(root_names)
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        raise SiteSelectionError(
            f"site roots differ from deployment requirements: missing={missing!r}, extra={extra!r}"
        )


def read_wheel_metadata(path: Path) -> WheelPackage:
    """Read distribution identity and Requires-Dist from one wheel."""
    if path.is_symlink() or not path.is_file():
        raise SiteSelectionError(f"wheel is not a regular file: {path}")
    try:
        with zipfile.ZipFile(path) as archive:
            metadata_members = sorted(
                name
                for name in archive.namelist()
                if name.count("/") == 1 and name.endswith(".dist-info/METADATA")
            )
            if len(metadata_members) != 1:
                raise SiteSelectionError(
                    f"wheel {path.name} must contain exactly one dist-info METADATA"
                )
            raw_metadata = archive.read(metadata_members[0])
    except (OSError, zipfile.BadZipFile) as exc:
        raise SiteSelectionError(f"cannot read wheel {path}: {exc}") from exc

    try:
        message = Parser(policy=compat32).parsestr(raw_metadata.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SiteSelectionError(f"wheel METADATA is invalid in {path.name}: {exc}") from exc
    name = message.get("Name")
    version = message.get("Version")
    if not isinstance(name, str) or not name.strip():
        raise SiteSelectionError(f"wheel {path.name} METADATA has no Name")
    if not isinstance(version, str) or not version.strip():
        raise SiteSelectionError(f"wheel {path.name} METADATA has no Version")
    try:
        Version(version)
    except InvalidVersion as exc:
        raise SiteSelectionError(f"wheel {path.name} has invalid Version {version!r}") from exc
    requires_dist = tuple(message.get_all("Requires-Dist", []))
    return WheelPackage(
        distribution=name,
        canonical_name=str(canonicalize_name(name)),
        version=version,
        path=path,
        requires_dist=requires_dist,
    )


def collect_wheels(dist_dir: Path) -> dict[str, WheelPackage]:
    """Index wheels by canonical distribution and reject duplicates."""
    if dist_dir.is_symlink() or not dist_dir.is_dir():
        raise SiteSelectionError(f"wheel directory does not exist: {dist_dir}")
    wheels: dict[str, WheelPackage] = {}
    for path in sorted(dist_dir.iterdir()):
        if path.suffix != ".whl":
            continue
        wheel = read_wheel_metadata(path)
        if wheel.canonical_name in wheels:
            first = wheels[wheel.canonical_name]
            raise SiteSelectionError(
                f"duplicate wheels for {wheel.distribution}: {first.path.name}, {path.name}"
            )
        wheels[wheel.canonical_name] = wheel
    if not wheels:
        raise SiteSelectionError(f"no wheels found in {dist_dir}")
    return wheels


def select_wheel_closure(
    roots: list[str],
    *,
    dist_dir: Path,
    workspace_root: Path,
) -> tuple[dict[str, WheelPackage], dict[str, WheelPackage]]:
    """Resolve direct roots and transitive workspace dependencies from METADATA."""
    workspace = load_workspace_projects(workspace_root)
    wheels = collect_wheels(dist_dir)
    for canonical, project in workspace.items():
        wheel = wheels.get(canonical)
        if wheel is not None and wheel.version != project.version:
            raise SiteSelectionError(
                f"wheel version for {project.distribution} is {wheel.version}, "
                f"workspace declares {project.version}"
            )

    selected: dict[str, WheelPackage] = {}
    queue = deque(roots)
    while queue:
        canonical = queue.popleft()
        if canonical in selected:
            continue
        wheel = wheels.get(canonical)
        if wheel is None:
            raise SiteSelectionError(f"required site distribution wheel is missing: {canonical}")
        selected[canonical] = wheel
        for raw_requirement in wheel.requires_dist:
            try:
                requirement = Requirement(raw_requirement)
            except InvalidRequirement as exc:
                raise SiteSelectionError(
                    f"{wheel.path.name} has invalid Requires-Dist {raw_requirement!r}: {exc}"
                ) from exc
            if requirement.marker is not None and not requirement.marker.evaluate({"extra": ""}):
                continue
            dependency = str(canonicalize_name(requirement.name))
            if dependency not in workspace:
                continue
            dependency_wheel = wheels.get(dependency)
            if dependency_wheel is None:
                raise SiteSelectionError(
                    f"{wheel.distribution} requires missing workspace wheel {dependency}"
                )
            if not requirement.specifier.contains(
                Version(dependency_wheel.version),
                prereleases=True,
            ):
                raise SiteSelectionError(
                    f"{wheel.distribution} requires {raw_requirement}, "
                    f"found version {dependency_wheel.version}"
                )
            queue.append(dependency)

    extras = {canonical: wheel for canonical, wheel in wheels.items() if canonical not in selected}
    return selected, extras


def stage_wheels(selected: dict[str, WheelPackage], *, output_dir: Path) -> None:
    """Copy exactly the selected closure into a previously empty staging directory."""
    if output_dir.exists():
        if output_dir.is_symlink() or not output_dir.is_dir():
            raise SiteSelectionError(f"staging output is not a directory: {output_dir}")
        if any(output_dir.iterdir()):
            raise SiteSelectionError(f"staging output must be empty: {output_dir}")
    else:
        output_dir.mkdir(parents=True)
    for wheel in selected.values():
        shutil.copy2(wheel.path, output_dir / wheel.path.name)
    staged = {path.name for path in output_dir.iterdir()}
    expected = {wheel.path.name for wheel in selected.values()}
    if staged != expected:
        raise SiteSelectionError(
            f"staged wheel set differs from selected closure: {sorted(staged)!r}"
        )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def selection_report(
    roots: list[str],
    selected: dict[str, WheelPackage],
    extras: dict[str, WheelPackage],
) -> dict[str, object]:
    """Build a deterministic, sanitized selection report."""
    return {
        "schema_version": SCHEMA_VERSION,
        "roots": sorted(roots),
        "closure": [
            {
                "name": wheel.distribution,
                "version": wheel.version,
                "wheel": wheel.path.name,
                "sha256": _sha256(wheel.path),
            }
            for wheel in sorted(selected.values(), key=lambda item: item.canonical_name)
        ],
        "ignored_input_wheels": [
            {"name": wheel.distribution, "version": wheel.version, "wheel": wheel.path.name}
            for wheel in sorted(extras.values(), key=lambda item: item.canonical_name)
        ],
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roots-file", type=Path, required=True)
    parser.add_argument("--dist-dir", type=Path, required=True)
    parser.add_argument("--workspace-root", type=Path, default=ROOT)
    parser.add_argument(
        "--deploy-dir",
        type=Path,
        help="Validate roots against supervisord.conf and configured site plugins",
    )
    parser.add_argument(
        "--output-dir", type=Path, help="Empty staging directory for selected wheels"
    )
    parser.add_argument("--report", type=Path, help="Write the selection report as JSON")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        workspace_root = cast(Path, args.workspace_root).expanduser().resolve()
        roots = load_roots(cast(Path, args.roots_file).expanduser().resolve())
        if args.deploy_dir is not None:
            validate_roots(
                roots,
                workspace_root=workspace_root,
                deploy_dir=cast(Path, args.deploy_dir).expanduser().resolve(),
            )
        selected, extras = select_wheel_closure(
            roots,
            dist_dir=cast(Path, args.dist_dir).expanduser().resolve(),
            workspace_root=workspace_root,
        )
        if args.output_dir is not None:
            stage_wheels(selected, output_dir=cast(Path, args.output_dir).expanduser().resolve())
        report = selection_report(roots, selected, extras)
        if args.report is not None:
            report_path = cast(Path, args.report).expanduser().resolve()
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(
                json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
    except SiteSelectionError as exc:
        print(f"Site wheel selection failed: {exc}", file=sys.stderr)
        return 1
    print(
        f"Site wheel selection passed: {len(roots)} roots, "
        f"{len(selected)} workspace wheels, {len(extras)} ignored input wheels."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
