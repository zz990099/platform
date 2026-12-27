#!/usr/bin/env python3
"""Validate the public documentation tree and its relative links."""

from __future__ import annotations

import re
import sys
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import unquote, urlsplit

REQUIRED = (
    "AGENTS.md",
    "README.md",
    "docs/README.md",
    "docs/design/1.command-platform.md",
    "docs/design/1.1.phase1-design.md",
    "docs/design/1.2.deferred.md",
    "docs/design/1.3.device-manager.md",
    "docs/design/1.4.resource-manager.md",
    "docs/design/1.5.task-control.md",
    "docs/design/1.6.spatial-model.md",
    "docs/design/1.7.web-platform.md",
    "docs/design/1.8.runtime-reliability.md",
    "docs/design/1.9.mock-delivery.md",
    "docs/development/1.0.repository-setup.md",
    "docs/development/1.phase1-implementation.md",
    "docs/development/2.phase2-implementation.md",
    "docs/development/3.phase3-implementation.md",
    "docs/development/4.phase4-implementation.md",
    "docs/development/5.phase5-implementation.md",
    "docs/development/6.phase6-implementation.md",
    "docs/development/7.phase7-implementation.md",
    "docs/development/8.phase8-implementation.md",
    "docs/records/phase0/0.phase0-validation.md",
    "docs/records/stage1/1.10.stage1-joint-review.md",
)

LINK_PATTERN = re.compile(r"!?\[[^\]\n]*\]\(([^)\n]+)\)")
IGNORED_PARTS = frozenset(
    {
        ".artifacts",
        ".git",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
        "node_modules",
    }
)


def markdown_links(markdown_path: Path) -> Iterator[str]:
    """Yield raw link destinations from one Markdown file."""
    text = markdown_path.read_text(encoding="utf-8")
    for match in LINK_PATTERN.finditer(text):
        raw = match.group(1).strip()
        if raw.startswith("<"):
            closing = raw.find(">")
            target = raw[1:closing] if closing > 0 else raw[1:]
        else:
            target = raw.split()[0] if raw else ""
        if target:
            yield target


def main() -> int:
    """Run documentation checks and return the process exit code."""
    root = Path.cwd().resolve()
    errors: list[str] = []

    for relative in REQUIRED:
        if not (root / relative).is_file():
            errors.append(f"missing required file: {relative}")

    if (root / "docs" / "docs").exists():
        errors.append("invalid nested archive directory: docs/docs")

    markdown_files = sorted(
        path
        for path in root.rglob("*.md")
        if not IGNORED_PARTS.intersection(path.relative_to(root).parts) and path.is_file()
    )
    if not markdown_files:
        errors.append("no Markdown files found")

    relative_link_count = 0
    index_targets: set[Path] = set()

    for markdown_path in markdown_files:
        relative_markdown = markdown_path.relative_to(root).as_posix()
        if markdown_path.is_symlink():
            errors.append(f"symlink is not allowed for Markdown: {relative_markdown}")

        for raw_target in markdown_links(markdown_path):
            parsed = urlsplit(raw_target)
            if parsed.scheme or raw_target.startswith("//") or raw_target.startswith("#"):
                continue

            relative_link_count += 1
            path_part = unquote(parsed.path)
            if not path_part:
                continue
            if raw_target.startswith("/"):
                errors.append(
                    f"{relative_markdown}: absolute filesystem link is not allowed: {raw_target}"
                )
                continue
            if "\\" in path_part:
                errors.append(f"{relative_markdown}: backslash path is not portable: {raw_target}")
                continue
            if parsed.path.startswith("docs/docs/") or parsed.path == "docs/docs":
                errors.append(f"{relative_markdown}: invalid nested archive path: {raw_target}")
                continue

            resolved = (markdown_path.parent / path_part).resolve(strict=False)
            try:
                resolved.relative_to(root)
            except ValueError:
                errors.append(f"{relative_markdown}: link escapes repository: {raw_target}")
                continue
            if not resolved.exists():
                errors.append(f"{relative_markdown}: broken relative link: {raw_target}")
                continue

            if relative_markdown == "docs/README.md":
                index_targets.add(resolved)

    for markdown_path in sorted((root / "docs").rglob("*.md")):
        if markdown_path == root / "docs" / "README.md":
            continue
        if markdown_path.resolve() not in index_targets:
            errors.append(
                "docs/README.md is missing an entry for "
                f"{markdown_path.relative_to(root).as_posix()}"
            )

    if errors:
        print("Documentation checks failed:", file=sys.stderr)
        for error in errors:
            print(f" - {error}", file=sys.stderr)
        return 1

    print(
        "Documentation checks passed: "
        f"{len(markdown_files)} Markdown files, "
        f"{relative_link_count} relative links, "
        f"{len(index_targets)} indexed targets."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
