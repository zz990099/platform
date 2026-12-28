"""Configuration parsing and CLI validation tests for Resource Manager."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

import resource_manager.__main__ as main_module
from resource_manager import (
    ResourceManagerConfig,
    ResourceManagerConfigError,
    load_resource_manager_config,
    parse_resource_manager_config,
)
from resource_manager.__main__ import main

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE_CONFIG = ROOT / "examples" / "resource_manager" / "mock.yaml"


def _valid_mapping() -> dict[str, object]:
    return {
        "site_id": "site-a",
        "retention_s": 30,
        "router": {"endpoint": "tcp/127.0.0.1:7447"},
    }


def test_parse_config_accepts_valid_mapping() -> None:
    """Valid fields normalize retention to a float and preserve endpoint."""
    config = parse_resource_manager_config(_valid_mapping())
    assert config == ResourceManagerConfig(
        site_id="site-a",
        retention_s=30.0,
        router_endpoint="tcp/127.0.0.1:7447",
    )


def test_load_config_reads_example_yaml(tmp_path: Path) -> None:
    """The checked-in example loads with the expected site, retention, and endpoint."""
    example = load_resource_manager_config(EXAMPLE_CONFIG)
    assert example.site_id == "site-a"
    assert example.retention_s == 60.0
    assert example.router_endpoint == "tcp/127.0.0.1:17447"

    config_path = tmp_path / "resource.yaml"
    config_path.write_text(
        "site_id: site-b\nretention_s: 12.5\nrouter:\n  endpoint: tcp/127.0.0.1:7448\n",
        encoding="utf-8",
    )
    loaded = load_resource_manager_config(config_path)
    assert loaded == ResourceManagerConfig(
        site_id="site-b",
        retention_s=12.5,
        router_endpoint="tcp/127.0.0.1:7448",
    )


def _assert_invalid_config(raw: dict[str, object], message: str) -> None:
    with pytest.raises(ResourceManagerConfigError, match=message):
        parse_resource_manager_config(raw)


def test_parse_config_rejects_invalid_values() -> None:
    """Unknown, missing, wrong-typed, and non-finite fields are rejected."""
    invalid_cases: tuple[tuple[str, object, str], ...] = (
        ("extra", True, "unknown fields"),
        ("site_id", "", "site_id"),
        ("site_id", 1, "site_id"),
        ("retention_s", True, "retention_s"),
        ("retention_s", "30", "retention_s"),
        ("retention_s", 0, "retention_s"),
        ("retention_s", -1.0, "retention_s"),
        ("retention_s", float("nan"), "retention_s"),
        ("retention_s", float("inf"), "retention_s"),
        ("router", [], "router must be a mapping"),
        ("router", {}, "router.endpoint"),
        ("router", {"endpoint": " ", "extra": 1}, "unknown fields"),
    )
    for key, value, message in invalid_cases:
        raw = _valid_mapping()
        raw[key] = value
        _assert_invalid_config(raw, message)


def test_parse_config_rejects_non_mapping_and_non_string_keys() -> None:
    """Top-level configuration must be a string-keyed mapping."""
    with pytest.raises(ResourceManagerConfigError, match="must be a mapping"):
        parse_resource_manager_config(cast(Any, []))
    with pytest.raises(ResourceManagerConfigError, match="keys must be strings"):
        parse_resource_manager_config(cast(Any, {1: "site-a"}))


def test_load_config_rejects_missing_file_invalid_yaml_and_duplicate_keys(
    tmp_path: Path,
) -> None:
    """Unreadable files, malformed YAML, duplicate keys, and non-mappings fail."""
    with pytest.raises(ResourceManagerConfigError, match="cannot read config file"):
        load_resource_manager_config(tmp_path / "missing.yaml")

    invalid_yaml = tmp_path / "invalid.yaml"
    invalid_yaml.write_text("site_id: [unterminated\n", encoding="utf-8")
    with pytest.raises(ResourceManagerConfigError, match="invalid YAML"):
        load_resource_manager_config(invalid_yaml)

    duplicate = tmp_path / "duplicate.yaml"
    duplicate.write_text(
        "site_id: site-a\n"
        "site_id: site-b\n"
        "retention_s: 30\n"
        "router: {endpoint: tcp/127.0.0.1:7447}\n",
        encoding="utf-8",
    )
    with pytest.raises(ResourceManagerConfigError, match="duplicate key"):
        load_resource_manager_config(duplicate)

    list_root = tmp_path / "list.yaml"
    list_root.write_text("- site-a\n", encoding="utf-8")
    with pytest.raises(ResourceManagerConfigError, match="must be a mapping"):
        load_resource_manager_config(list_root)


def test_main_returns_configuration_error_for_invalid_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The process entrypoint reports configuration errors without opening a Session."""
    missing = tmp_path / "missing.yaml"
    assert main(["--config", str(missing)]) == 2
    captured = capsys.readouterr()
    assert "resource manager configuration error" in captured.err


def test_main_handles_keyboard_interrupt_and_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Unexpected serve interruptions return controlled process exit codes."""
    config_path = tmp_path / "valid.yaml"
    config_path.write_text(
        "site_id: site-a\nretention_s: 10\nrouter: {endpoint: tcp/127.0.0.1:7447}\n",
        encoding="utf-8",
    )

    async def interrupted(config: ResourceManagerConfig, ready_file: Path | None) -> None:
        del config, ready_file
        raise KeyboardInterrupt

    monkeypatch.setattr(main_module, "_serve", interrupted)
    assert main_module.main(["--config", str(config_path)]) == 0

    async def failed(config: ResourceManagerConfig, ready_file: Path | None) -> None:
        del config, ready_file
        raise RuntimeError("boom")

    monkeypatch.setattr(main_module, "_serve", failed)
    assert main_module.main(["--config", str(config_path)]) == 1
    captured = capsys.readouterr()
    assert "resource manager failed: RuntimeError: boom" in captured.err
