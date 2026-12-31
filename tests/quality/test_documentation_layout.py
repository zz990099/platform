"""Check stage-owned documentation indexes and migration guards."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from scripts.check_docs import INDEX_FILES, REQUIRED, ROOT_INDEX, main, owner_index

pytestmark = pytest.mark.unit


def _fixture(tmp_path: Path) -> Path:
    """Create a small valid hierarchy with required documents and owner indexes."""
    links: dict[str, list[str]] = {index: [] for index in INDEX_FILES}
    for name in REQUIRED:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Document\n", encoding="utf-8")
        if name.startswith("docs/") and name != ROOT_INDEX:
            index = owner_index(name)
            target = os.path.relpath(name, Path(index).parent)
            links[index].append(f"[Document]({target})\n")
    for index, values in links.items():
        (tmp_path / index).write_text("".join(values), encoding="utf-8")
    return tmp_path


def _check(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[int, str]:
    monkeypatch.chdir(root)
    code = main()
    return code, capsys.readouterr().err


def test_stage_owned_index_accepts_complete_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _fixture(tmp_path)
    code, _ = _check(root, monkeypatch, capsys)
    assert code == 0


def test_stage_document_requires_its_own_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _fixture(tmp_path)
    orphan = root / "docs/stage2/design/99.extra.md"
    orphan.write_text("# Orphan\n", encoding="utf-8")
    index = root / ROOT_INDEX
    index.write_text(
        index.read_text(encoding="utf-8") + "[Wrong index](stage2/design/99.extra.md)\n",
        encoding="utf-8",
    )
    code, error = _check(root, monkeypatch, capsys)
    assert code != 0
    assert "docs/stage2/README.md is missing an entry for docs/stage2/design/99.extra.md" in error


def test_stage_index_must_be_reachable_from_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _fixture(tmp_path)
    index = root / ROOT_INDEX
    index.write_text(
        index.read_text(encoding="utf-8").replace("[Document](stage1/README.md)\n", ""),
        encoding="utf-8",
    )
    code, error = _check(root, monkeypatch, capsys)
    assert code != 0
    assert "docs/README.md is missing an entry for docs/stage1/README.md" in error


def test_legacy_directory_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _fixture(tmp_path)
    (root / "docs/design").mkdir()
    code, error = _check(root, monkeypatch, capsys)
    assert code != 0
    assert "legacy documentation directory is not allowed: docs/design" in error


def test_missing_required_file_and_broken_link_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _fixture(tmp_path)
    (root / "docs/stage2/design/00.overview.md").unlink()
    code, error = _check(root, monkeypatch, capsys)
    assert code != 0
    assert "missing required file: docs/stage2/design/00.overview.md" in error
    assert "broken relative link: design/00.overview.md" in error


@pytest.mark.parametrize(
    "document",
    [
        "docs/stage2/records/reviews/08.phase4-5-joint-design-freeze.md",
        "docs/stage2/records/reviews/20.stage2-design-freeze.md",
        "docs/stage2/implementation/08.phase8-reliability-and-delivery.md",
    ],
)
def test_frozen_document_cannot_disappear_with_its_index_link(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    document: str,
) -> None:
    root = _fixture(tmp_path)
    (root / document).unlink()
    index = root / "docs/stage2/README.md"
    target = document.removeprefix("docs/stage2/")
    index.write_text(
        index.read_text(encoding="utf-8").replace(f"[Document]({target})\n", ""),
        encoding="utf-8",
    )
    code, error = _check(root, monkeypatch, capsys)
    assert code != 0
    assert f"missing required file: {document}" in error
