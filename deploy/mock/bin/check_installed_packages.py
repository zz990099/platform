#!/usr/bin/env python3
"""Verify installed workspace distributions exactly match selected Mock wheels."""

from __future__ import annotations

import configparser
import re
import sys
import zipfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from email.parser import Parser
from email.policy import compat32
from importlib import metadata
from pathlib import Path

PLUGIN_GROUPS = (
    "command_platform.adapters",
    "command_platform.resources",
    "command_platform.tasks",
)
FORBIDDEN_WORKSPACE_DISTRIBUTIONS = frozenset(
    {
        "command-platform-action-utils",
        "command-platform-example-contracts",
        "command-platform-example-task-plugin",
    }
)


class InstalledPackageError(RuntimeError):
    """Raised when image contents differ from the selected wheel closure."""


@dataclass(frozen=True, slots=True)
class InstalledDistribution:
    """Identity and plugin entry points reported by one installed distribution."""

    name: str
    version: str
    plugin_entry_points: tuple[tuple[str, str, str], ...]


def canonical_name(value: str) -> str:
    """Return the normalized PEP 503 distribution name."""
    return re.sub(r"[-_.]+", "-", value).lower()


def _entry_points(contents: bytes | None) -> dict[str, dict[str, str]]:
    if contents is None:
        return {}
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(contents.decode("utf-8"))
    return {
        group: {name: value for name, value in parser.items(group)}
        for group in PLUGIN_GROUPS
        if parser.has_section(group)
    }


def read_wheel_package(path: Path) -> InstalledDistribution:
    """Read identity and plugin entry points from one selected wheel."""
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            metadata_names = sorted(name for name in names if name.endswith(".dist-info/METADATA"))
            if len(metadata_names) != 1:
                raise InstalledPackageError(f"{path.name} must contain exactly one METADATA file")
            parsed = Parser(policy=compat32).parsestr(
                archive.read(metadata_names[0]).decode("utf-8")
            )
            raw_name = parsed.get("Name")
            raw_version = parsed.get("Version")
            if not raw_name or not raw_version:
                raise InstalledPackageError(f"{path.name} METADATA lacks Name or Version")
            entry_files = [name for name in names if name.endswith(".dist-info/entry_points.txt")]
            if len(entry_files) > 1:
                raise InstalledPackageError(f"{path.name} contains multiple entry_points.txt files")
            entry_contents = archive.read(entry_files[0]) if entry_files else None
    except (OSError, UnicodeDecodeError, zipfile.BadZipFile) as exc:
        raise InstalledPackageError(f"cannot read wheel {path}: {exc}") from exc
    entries = tuple(
        (group, name, value)
        for group, group_entries in sorted(_entry_points(entry_contents).items())
        for name, value in sorted(group_entries.items())
    )
    return InstalledDistribution(
        name=canonical_name(str(raw_name)),
        version=str(raw_version),
        plugin_entry_points=entries,
    )


def validate_installed_packages(
    wheels: Sequence[Path],
    installed: Iterable[InstalledDistribution],
) -> int:
    """Require exact installed workspace closure and plugin entry points."""
    expected: dict[str, InstalledDistribution] = {}
    for wheel in wheels:
        package = read_wheel_package(wheel)
        if package.name in expected:
            raise InstalledPackageError(f"duplicate selected wheel for {package.name}")
        if package.name in FORBIDDEN_WORKSPACE_DISTRIBUTIONS:
            raise InstalledPackageError(f"forbidden development wheel in image: {package.name}")
        expected[package.name] = package
    if not expected:
        raise InstalledPackageError("selected wheel list must not be empty")

    actual = {
        package.name: package
        for package in installed
        if package.name.startswith("command-platform-")
    }
    if set(actual) != set(expected):
        missing = sorted(set(expected) - set(actual))
        extra = sorted(set(actual) - set(expected))
        raise InstalledPackageError(
            f"installed workspace distributions differ: missing={missing!r}, extra={extra!r}"
        )
    for name, wanted in sorted(expected.items()):
        found = actual[name]
        if found.version != wanted.version:
            raise InstalledPackageError(
                f"installed version for {name} is {found.version}, expected {wanted.version}"
            )
        if found.plugin_entry_points != wanted.plugin_entry_points:
            raise InstalledPackageError(
                f"installed entry points for {name} are {found.plugin_entry_points!r}, "
                f"expected {wanted.plugin_entry_points!r}"
            )
    return len(expected)


def current_distributions() -> tuple[InstalledDistribution, ...]:
    """Read installed distribution metadata and plugin entry points."""
    result: list[InstalledDistribution] = []
    for distribution in metadata.distributions():
        raw_name = distribution.metadata.get("Name")
        if not raw_name:
            continue
        entries = tuple(
            (entry.group, entry.name, entry.value)
            for entry in distribution.entry_points
            if entry.group in PLUGIN_GROUPS
        )
        result.append(
            InstalledDistribution(
                name=canonical_name(raw_name),
                version=distribution.version,
                plugin_entry_points=tuple(sorted(entries)),
            )
        )
    return tuple(result)


def main(argv: Sequence[str] | None = None) -> int:
    """Validate the image venv against every selected wheel in the build context."""
    raw_paths = list(sys.argv[1:] if argv is None else argv)
    if not raw_paths:
        print("usage: check_installed_packages.py WHEEL [WHEEL ...]", file=sys.stderr)
        return 2
    try:
        count = validate_installed_packages(
            [Path(value) for value in raw_paths],
            current_distributions(),
        )
    except InstalledPackageError as exc:
        print(f"installed package check failed: {exc}", file=sys.stderr)
        return 1
    print(f"Installed workspace closure verified: {count} distributions.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
