"""Validator checks for isolated behavior-tree plugin delivery evidence."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from typing import Any

import pytest
from scripts.check_behavior_tree_plugin_delivery import validate_probe_summary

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
            "registrations": 5,
            "instantiations": 2,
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
    summary["servers"]["instantiations"] = 3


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
