"""Site root declaration and wheel METADATA closure checks."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
from scripts import check_site_packages

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy" / "mock"

pytestmark = pytest.mark.unit


def _write_workspace(root: Path) -> None:
    (root / "pyproject.toml").write_text(
        '[project]\nname = "fixture"\nversion = "0.0.0"\n\n'
        '[tool.uv.workspace]\nmembers = ["root-app", "dependency"]\n',
        encoding="utf-8",
    )
    for member, distribution, version, package in (
        ("root-app", "command-platform-root-app", "1.0.0", "root_app"),
        ("dependency", "command-platform-dependency", "1.0.0", "dependency"),
    ):
        project = root / member
        project.mkdir()
        (project / "pyproject.toml").write_text(
            f'[project]\nname = "{distribution}"\nversion = "{version}"\n\n'
            "[tool.hatch.build.targets.wheel]\n"
            f'packages = ["src/{package}"]\n',
            encoding="utf-8",
        )
        package_dir = project / "src" / package
        package_dir.mkdir(parents=True)
        (package_dir / "__init__.py").write_text("", encoding="utf-8")


def _write_wheel(
    directory: Path,
    *,
    name: str,
    version: str,
    requires: tuple[str, ...] = (),
) -> Path:
    normalized = name.replace("-", "_")
    path = directory / f"{normalized}-{version}-py3-none-any.whl"
    metadata = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n" + "".join(
        f"Requires-Dist: {requirement}\n" for requirement in requires
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(f"{normalized}-{version}.dist-info/METADATA", metadata)
    return path


def _write_roots(path: Path, roots: tuple[str, ...]) -> None:
    rendered = ",\n".join(f'  "{root}"' for root in roots)
    path.write_text(
        f"schema_version = 1\nroots = [\n{rendered}\n]\n",
        encoding="utf-8",
    )


def test_site_selection_uses_wheel_metadata_and_stages_only_closure(tmp_path: Path) -> None:
    """Roots resolve workspace dependencies while input-only development wheels are ignored."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _write_workspace(workspace)
    dist = tmp_path / "dist"
    dist.mkdir()
    _write_wheel(
        dist,
        name="command-platform-root-app",
        version="1.0.0",
        requires=("command-platform-dependency==1.0.0", "PyYAML==6.0.3 ; python_version >= '3.12'"),
    )
    _write_wheel(dist, name="command-platform-dependency", version="1.0.0")
    _write_wheel(dist, name="command-platform-external-dev", version="9.0.0")
    roots = tmp_path / "roots.toml"
    _write_roots(roots, ("command-platform-root-app",))

    selected, ignored = check_site_packages.select_wheel_closure(
        check_site_packages.load_roots(roots),
        dist_dir=dist,
        workspace_root=workspace,
    )
    assert sorted(selected) == ["command-platform-dependency", "command-platform-root-app"]
    assert sorted(ignored) == ["command-platform-external-dev"]

    staged = tmp_path / "staged"
    check_site_packages.stage_wheels(selected, output_dir=staged)
    assert sorted(path.name for path in staged.iterdir()) == [
        "command_platform_dependency-1.0.0-py3-none-any.whl",
        "command_platform_root_app-1.0.0-py3-none-any.whl",
    ]


def test_site_selection_rejects_missing_dependency_duplicate_and_version_drift(
    tmp_path: Path,
) -> None:
    """Missing, duplicated, or wrong-version workspace wheels cannot be selected."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _write_workspace(workspace)
    roots = tmp_path / "roots.toml"
    _write_roots(roots, ("command-platform-root-app",))

    missing = tmp_path / "missing"
    missing.mkdir()
    _write_wheel(
        missing,
        name="command-platform-root-app",
        version="1.0.0",
        requires=("command-platform-dependency==1.0.0",),
    )
    with pytest.raises(check_site_packages.SiteSelectionError, match="missing workspace wheel"):
        check_site_packages.select_wheel_closure(
            check_site_packages.load_roots(roots),
            dist_dir=missing,
            workspace_root=workspace,
        )

    duplicate = tmp_path / "duplicate"
    duplicate.mkdir()
    _write_wheel(duplicate, name="command-platform-root-app", version="1.0.0")
    _write_wheel(duplicate, name="command-platform-root-app", version="2.0.0")
    with pytest.raises(check_site_packages.SiteSelectionError, match="duplicate wheels"):
        check_site_packages.collect_wheels(duplicate)

    wrong_version = tmp_path / "wrong-version"
    wrong_version.mkdir()
    _write_wheel(wrong_version, name="command-platform-root-app", version="1.0.0")
    _write_wheel(wrong_version, name="command-platform-dependency", version="1.1.0")
    with pytest.raises(check_site_packages.SiteSelectionError, match="wheel version"):
        check_site_packages.select_wheel_closure(
            check_site_packages.load_roots(roots),
            dist_dir=wrong_version,
            workspace_root=workspace,
        )

    selected = {
        "command-platform-root-app": check_site_packages.read_wheel_metadata(
            wrong_version / "command_platform_root_app-1.0.0-py3-none-any.whl"
        )
    }
    nonempty = tmp_path / "nonempty"
    nonempty.mkdir()
    (nonempty / "extra.whl").write_bytes(b"extra")
    with pytest.raises(check_site_packages.SiteSelectionError, match="must be empty"):
        check_site_packages.stage_wheels(selected, output_dir=nonempty)


def test_real_site_roots_match_services_plugins_and_configuration(tmp_path: Path) -> None:
    """Omitting the Mock plug-in from roots.toml fails deployment cross-checking."""
    roots = check_site_packages.load_roots(DEPLOY / "roots.toml")
    check_site_packages.validate_roots(roots, workspace_root=ROOT, deploy_dir=DEPLOY)
    assert roots == [
        "command-platform-builtin-tasks",
        "command-platform-device-manager",
        "command-platform-mock-adapter",
        "command-platform-resource-manager",
        "command-platform-task-control",
        "command-platform-web-gateway",
    ]
    projects = check_site_packages.load_workspace_projects(ROOT)
    assert not projects["command-platform-device-bt-nodes"].has_plugins
    assert not projects["command-platform-resource-bt-nodes"].has_plugins
    assert not projects["command-platform-web-gateway-contracts"].has_plugins

    invalid = tmp_path / "invalid-roots.toml"
    _write_roots(
        invalid,
        (
            "command-platform-builtin-tasks",
            "command-platform-device-manager",
            "command-platform-resource-manager",
            "command-platform-task-control",
            "command-platform-web-gateway",
        ),
    )
    with pytest.raises(check_site_packages.SiteSelectionError, match="missing="):
        check_site_packages.validate_roots(
            check_site_packages.load_roots(invalid),
            workspace_root=ROOT,
            deploy_dir=DEPLOY,
        )

    build_script = (ROOT / "scripts" / "build_mock_image.sh").read_text(encoding="utf-8")
    assert "deploy/mock/roots.toml" in build_script
    assert "scripts/check_site_packages.py" in build_script
    assert '--output-dir "${context}/wheels"' in build_script
    assert '"${repo_root}/.artifacts/stage2/"*' in build_script
