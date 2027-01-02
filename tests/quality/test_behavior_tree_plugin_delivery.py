"""Validator checks for isolated behavior-tree plugin delivery evidence."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from typing import Any

import pytest
from scripts.check_behavior_tree_plugin_delivery import (
    validate_combined_probe_summary,
    validate_device_probe_summary,
    validate_probe_summary,
    validate_resource_probe_summary,
)

pytestmark = pytest.mark.unit


def _good_summary() -> dict[str, Any]:
    return {
        "mode": "good",
        "python_version": "3.12.13",
        "entry_points": [
            {
                "name": "example_nodes",
                "value": "example_bt_plugin:register_nodes",
                "distribution": "command-platform-example-bt-plugin",
            }
        ],
        "module_origins": {
            "command_platform_behavior_tree": (
                "site-packages/command_platform_behavior_tree/__init__.py"
            ),
            "example_bt_plugin": "site-packages/example_bt_plugin/__init__.py",
        },
        "checks": {
            "default_discovery": True,
            "xml_execution": True,
        },
        "servers": {
            "answers": [42, 100],
            "registrations": 6,
            "instantiations": 3,
        },
        "event_publish": {
            "publisher_count": 1,
            "sequence": 7,
            "source_id": "plugin",
            "uid": "test/bt-plugin/mock_event",
            "value": 1.5,
        },
    }


def _expected_entries() -> list[tuple[str, str, str]]:
    return [
        (
            "example_nodes",
            "example_bt_plugin:register_nodes",
            "command-platform-example-bt-plugin",
        )
    ]


def _break_entry_point(summary: dict[str, Any]) -> None:
    summary["entry_points"][0] = {
        "name": "wrong",
        "value": "wrong:register",
        "distribution": "wrong",
    }


def _break_origin(summary: dict[str, Any]) -> None:
    summary["module_origins"]["example_bt_plugin"] = "/workspace/src/example_bt_plugin/__init__.py"


def _fail_check(summary: dict[str, Any]) -> None:
    summary["checks"]["xml_execution"] = False


def _break_answers(summary: dict[str, Any]) -> None:
    summary["servers"]["answers"] = [42, 99]


def _break_instantiations(summary: dict[str, Any]) -> None:
    summary["servers"]["instantiations"] = 2


def _break_event_publish(summary: dict[str, Any]) -> None:
    summary["event_publish"]["uid"] = "devices/state"


def test_plugin_probe_validator_accepts_isolated_evidence() -> None:
    """A complete installed-package probe with site-packages origins is accepted."""
    validate_probe_summary(
        _good_summary(),
        mode="good",
        expected_entries=_expected_entries(),
    )


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (_break_entry_point, "entry points"),
        (_break_origin, "site-packages"),
        (_fail_check, "did not pass"),
        (_break_answers, "answers"),
        (_break_instantiations, "instantiation count"),
        (_break_event_publish, "event publish"),
    ],
)
def test_plugin_probe_validator_rejects_untrusted_or_incomplete_evidence(
    mutate: Callable[[dict[str, Any]], None],
    match: str,
) -> None:
    """Origins, entry points, checks, and lazy factory counts all remain mandatory."""
    summary = deepcopy(_good_summary())
    mutate(summary)
    with pytest.raises(RuntimeError, match=match):
        validate_probe_summary(
            summary,
            mode="good",
            expected_entries=_expected_entries(),
        )


def _resource_summary(mode: str) -> dict[str, Any]:
    return {
        "mode": mode,
        "python_version": "3.12.13",
        "entry_points": (
            [
                {
                    "name": "resource",
                    "value": "command_platform_resource_bt_nodes:register_nodes",
                    "distribution": "command-platform-resource-bt-nodes",
                }
            ]
            if mode == "installed"
            else []
        ),
        "module_origins": {
            "command_platform_behavior_tree": (
                "site-packages/command_platform_behavior_tree/__init__.py"
            ),
            **(
                {
                    "command_platform_resource_bt_nodes": (
                        "site-packages/command_platform_resource_bt_nodes/__init__.py"
                    )
                }
                if mode == "installed"
                else {}
            ),
        },
        "checks": {
            "default_discovery": True,
        }
        if mode == "installed"
        else {"entry_point_removed": True},
    }


@pytest.mark.parametrize("mode", ["installed", "uninstalled"])
def test_resource_plugin_probe_validator_accepts_isolation_evidence(mode: str) -> None:
    """Official resource-plugin evidence requires exact entry points and origins."""
    validate_resource_probe_summary(_resource_summary(mode), mode=mode)


def _break_resource_mode(summary: dict[str, Any]) -> None:
    summary["mode"] = "other"


def _break_resource_entries(summary: dict[str, Any]) -> None:
    summary["entry_points"] = []


def _break_resource_origin(summary: dict[str, Any]) -> None:
    summary["module_origins"]["command_platform_resource_bt_nodes"] = (
        "/workspace/src/command_platform_resource_bt_nodes/__init__.py"
    )


def _fail_resource_check(summary: dict[str, Any]) -> None:
    summary["checks"]["default_discovery"] = False


def _leave_resource_origin_after_uninstall(summary: dict[str, Any]) -> None:
    summary["module_origins"]["command_platform_resource_bt_nodes"] = (
        "site-packages/command_platform_resource_bt_nodes/__init__.py"
    )


@pytest.mark.parametrize(
    ("mode", "mutate", "match"),
    [
        (
            "installed",
            _break_resource_mode,
            "mode",
        ),
        (
            "installed",
            _break_resource_entries,
            "entries",
        ),
        (
            "installed",
            _break_resource_origin,
            "site-packages",
        ),
        (
            "installed",
            _fail_resource_check,
            "checks",
        ),
        (
            "uninstalled",
            _leave_resource_origin_after_uninstall,
            "uninstalled",
        ),
    ],
)
def test_resource_plugin_probe_validator_rejects_incomplete_evidence(
    mode: str,
    mutate: Callable[[dict[str, Any]], None],
    match: str,
) -> None:
    """Missing discovery, unsafe origins, or failed checks cannot count as delivery."""
    summary = _resource_summary(mode)
    mutate(summary)
    with pytest.raises(RuntimeError, match=match):
        validate_resource_probe_summary(summary, mode=mode)


def _matrix_summary(mode: str, *, combined: bool) -> dict[str, Any]:
    entries = [
        {
            "name": "device",
            "value": "command_platform_device_bt_nodes:register_nodes",
            "distribution": "command-platform-device-bt-nodes",
        }
    ]
    origins: dict[str, str] = {
        "command_platform_behavior_tree": (
            "site-packages/command_platform_behavior_tree/__init__.py"
        ),
    }
    if combined or mode == "installed":
        origins["command_platform_device_bt_nodes"] = (
            "site-packages/command_platform_device_bt_nodes/__init__.py"
        )
    if combined:
        entries.append(
            {
                "name": "resource",
                "value": "command_platform_resource_bt_nodes:register_nodes",
                "distribution": "command-platform-resource-bt-nodes",
            }
        )
        origins["command_platform_resource_bt_nodes"] = (
            "site-packages/command_platform_resource_bt_nodes/__init__.py"
        )
        if mode == "installed":
            entries.append(
                {
                    "name": "example_nodes",
                    "value": "example_bt_plugin:register_nodes",
                    "distribution": "command-platform-example-bt-plugin",
                }
            )
            origins["example_bt_plugin"] = "site-packages/example_bt_plugin/__init__.py"
    elif mode == "uninstalled":
        entries = []
    return {
        "mode": mode,
        "python_version": "3.12.13",
        "entry_points": entries,
        "module_origins": origins,
        "checks": {"verified": True},
    }


@pytest.mark.parametrize("mode", ["installed", "uninstalled"])
def test_device_plugin_probe_validator_accepts_isolated_evidence(mode: str) -> None:
    """Device-only delivery evidence requires exact entries and origins."""
    validate_device_probe_summary(_matrix_summary(mode, combined=False), mode=mode)


@pytest.mark.parametrize("mode", ["installed", "uninstalled"])
def test_combined_plugin_probe_validator_accepts_isolated_evidence(mode: str) -> None:
    """Combined official and external evidence keeps exact installed entries."""
    validate_combined_probe_summary(_matrix_summary(mode, combined=True), mode=mode)


@pytest.mark.parametrize("mode", ["installed", "uninstalled"])
def test_matrix_probe_validators_reject_missing_or_failed_evidence(mode: str) -> None:
    """Entry mismatch, unsafe origins, or failed checks cannot count as delivery."""
    device = _matrix_summary(mode, combined=False)
    device["checks"]["verified"] = False
    with pytest.raises(RuntimeError, match="checks"):
        validate_device_probe_summary(device, mode=mode)

    combined = _matrix_summary(mode, combined=True)
    combined["entry_points"] = []
    with pytest.raises(RuntimeError, match="entries"):
        validate_combined_probe_summary(combined, mode=mode)

    unsafe = _matrix_summary(mode, combined=True)
    unsafe["module_origins"]["command_platform_device_bt_nodes"] = (
        "/workspace/command_platform_device_bt_nodes/__init__.py"
    )
    with pytest.raises(RuntimeError, match="site-packages"):
        validate_combined_probe_summary(unsafe, mode=mode)
