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
    "docs/stage1/design/00.overview.md",
    "docs/stage1/design/01.phase1-communication-sdk.md",
    "docs/stage1/design/02.deferred.md",
    "docs/stage1/design/03.device-manager.md",
    "docs/stage1/design/04.resource-manager.md",
    "docs/stage1/design/05.task-control.md",
    "docs/stage1/design/06.spatial-model.md",
    "docs/stage1/design/07.web-platform.md",
    "docs/stage1/design/08.runtime-reliability.md",
    "docs/stage1/design/09.mock-delivery.md",
    "docs/development/00.repository-setup.md",
    "docs/stage1/implementation/01.phase1-engineering-and-communication-sdk.md",
    "docs/stage1/implementation/02.phase2-device-management.md",
    "docs/stage1/implementation/03.phase3-resource-management.md",
    "docs/stage1/implementation/04.phase4-device-action-execution.md",
    "docs/stage1/implementation/05.phase5-task-control.md",
    "docs/stage1/implementation/06.phase6-spatial-and-web-platform.md",
    "docs/stage1/implementation/07.phase7-runtime-reliability.md",
    "docs/stage1/implementation/08.phase8-mock-delivery.md",
    "docs/stage1/records/phase0/00.phase0-validation.md",
    "docs/stage1/records/reviews/01.joint-review.md",
    "docs/development/01.engineering-reference.md",
    "docs/stage1/README.md",
    "docs/stage2/00.roadmap.md",
    "docs/stage2/README.md",
    "docs/stage2/design/00.overview.md",
    "docs/stage2/design/01.phase0-repository-structure.md",
    "docs/stage2/design/02.deferred.md",
    "docs/stage2/design/03.bt-action-server.md",
    "docs/stage2/design/04.behavior-tree.md",
    "docs/stage2/design/05.contract-binding-and-nodes.md",
    "docs/stage2/design/06.web-gateway-and-interaction.md",
    "docs/stage2/design/07.web-protobuf.md",
    "docs/stage2/design/08.web-runtime-and-devkit.md",
    "docs/stage2/design/09.geospatial-and-height-reference.md",
    "docs/stage2/design/10.aircraft-and-area-allocation.md",
    "docs/stage2/design/11.aerial-patrol-orchestration.md",
    "docs/stage2/design/12.phase7-aerial-workbench.md",
    "docs/stage2/design/13.phase8-reliability-and-delivery.md",
    "docs/stage2/implementation/00.phase0-repository-restructure.md",
    "docs/stage2/implementation/01.phase1-bt-action-server.md",
    "docs/stage2/implementation/02.phase2-behavior-tree.md",
    "docs/stage2/implementation/03.phase3-contract-binding-and-nodes.md",
    "docs/stage2/implementation/04.phase4-web-gateway-and-interaction.md",
    "docs/stage2/implementation/05.phase5-web-runtime-and-devkit.md",
    "docs/stage2/implementation/06.phase6-geospatial-and-aerial-patrol.md",
    "docs/stage2/implementation/07.phase7-offline-map-and-workbench.md",
    "docs/stage2/implementation/08.phase8-reliability-and-delivery.md",
    "docs/stage2/records/reviews/01.phase1-2-joint-design-review.md",
    "docs/stage2/records/reviews/02.phase1-2-joint-implementation-review.md",
    "docs/stage2/records/reviews/03.phase3-design-review.md",
    "docs/stage2/records/reviews/04.phase0-3-joint-implementation-review.md",
    "docs/stage2/records/reviews/05.phase0-3-corrective-plan.md",
    "docs/stage2/records/reviews/06.phase4-design-review.md",
    "docs/stage2/records/reviews/07.phase4-5-joint-design-review.md",
    "docs/stage2/records/reviews/08.phase4-5-joint-design-freeze.md",
    "docs/stage2/records/reviews/09.phase4-5-joint-implementation-review.md",
    "docs/stage2/records/reviews/10.phase6-joint-design-review.md",
    "docs/stage2/records/reviews/11.phase6-implementation-review.md",
    "docs/stage2/records/reviews/12.phase7-joint-design-review.md",
    "docs/stage2/records/reviews/13.phase7-design-freeze.md",
    "docs/stage2/records/reviews/14.phase7-implementation-review.md",
    "docs/stage2/records/reviews/15.phase8-joint-design-review-v0.1.md",
    "docs/stage2/records/reviews/16.phase8-detailed-design-review-v0.1.md",
    "docs/stage2/records/reviews/17.stage2-document-import-review.md",
    "docs/stage2/records/reviews/18.documentation-layout-review.md",
    "docs/stage2/records/reviews/19.stage2-phase0-8-joint-review.md",
    "docs/stage2/records/reviews/20.stage2-design-freeze.md",
    "docs/stage2/records/reviews/21.phase8-implementation-joint-review.md",
    "docs/stage3/00.enhancements.md",
)

ROOT_INDEX = "docs/README.md"
STAGE_INDEXES = ("docs/stage1/README.md", "docs/stage2/README.md")
INDEX_FILES = (ROOT_INDEX, *STAGE_INDEXES)
LEGACY_DIRS = ("docs/design", "docs/records")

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


def owner_index(relative: str) -> str:
    """Return the index responsible for a document, excluding index self-links."""
    for index in STAGE_INDEXES:
        prefix = index.removesuffix("README.md")
        if relative.startswith(prefix) and relative != index:
            return index
    return ROOT_INDEX


def main() -> int:
    """Run documentation checks and return the process exit code."""
    root = Path.cwd().resolve()
    errors: list[str] = []

    for relative in REQUIRED:
        if not (root / relative).is_file():
            errors.append(f"missing required file: {relative}")

    if (root / "docs" / "docs").exists():
        errors.append("invalid nested archive directory: docs/docs")

    for legacy in LEGACY_DIRS:
        if (root / legacy).exists():
            errors.append(f"legacy documentation directory is not allowed: {legacy}")

    markdown_files = sorted(
        path
        for path in root.rglob("*.md")
        if not IGNORED_PARTS.intersection(path.relative_to(root).parts) and path.is_file()
    )
    if not markdown_files:
        errors.append("no Markdown files found")

    relative_link_count = 0
    index_targets: dict[str, set[Path]] = {index: set() for index in INDEX_FILES}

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

            if relative_markdown in index_targets:
                index_targets[relative_markdown].add(resolved)

    for markdown_path in sorted((root / "docs").rglob("*.md")):
        relative = markdown_path.relative_to(root).as_posix()
        if relative == ROOT_INDEX:
            continue
        index = owner_index(relative)
        if markdown_path.resolve() not in index_targets[index]:
            errors.append(f"{index} is missing an entry for {relative}")

    if errors:
        print("Documentation checks failed:", file=sys.stderr)
        for error in errors:
            print(f" - {error}", file=sys.stderr)
        return 1

    all_index_targets = {target for targets in index_targets.values() for target in targets}
    print(
        "Documentation checks passed: "
        f"{len(markdown_files)} Markdown files, "
        f"{relative_link_count} relative links, "
        f"{len(all_index_targets)} indexed targets."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
