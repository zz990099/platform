"""UID validation and fixed Action endpoint derivation tests."""

from __future__ import annotations

from typing import cast

import pytest

from command_platform_sdk import (
    ActionEndpoints,
    InvalidUidError,
    action_endpoints,
    validate_uid,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "uid",
    ["compute_xxx", "custom/compute/v2"],
)
def test_action_endpoints_append_only_five_fixed_suffixes(uid: str) -> None:
    """N01: every Action UID derives exactly the five documented endpoints."""
    endpoints = action_endpoints(uid)
    assert endpoints == ActionEndpoints(
        uid=uid,
        submit=f"{uid}/submit",
        cancel=f"{uid}/cancel",
        get_result=f"{uid}/get_result",
        feedback=f"{uid}/feedback",
        status=f"{uid}/status",
    )
    assert endpoints.endpoints == (
        f"{uid}/submit",
        f"{uid}/cancel",
        f"{uid}/get_result",
        f"{uid}/feedback",
        f"{uid}/status",
    )
    assert endpoints.endpoints[2] == f"{uid}/get_result"
    assert not any(
        site in endpoint
        for endpoint in endpoints.endpoints
        for site in ("site/", "instance/", "goal/")
    )


@pytest.mark.parametrize(
    ("uid", "message"),
    [
        ("", "empty"),
        ("   ", "empty"),
        ("*", "wildcard"),
        ("compute/*", "wildcard"),
        ("compute/**", "wildcard"),
        ("compute/", "end with '/'"),
        ("/compute", "valid Zenoh key"),
        ("compute//v1", "valid Zenoh key"),
        ("compute?x", "valid Zenoh key"),
    ],
)
def test_invalid_uids_are_rejected_without_rewriting(uid: str, message: str) -> None:
    """N02: invalid concrete UIDs fail explicitly and are never normalized."""
    with pytest.raises(InvalidUidError, match=message):
        validate_uid(uid)


def test_validate_uid_returns_the_original_spelling() -> None:
    """Valid UIDs are returned exactly as supplied."""
    assert validate_uid("Custom/Multi/Segment_UID-1") == "Custom/Multi/Segment_UID-1"


def test_validate_uid_rejects_non_string_runtime_value() -> None:
    """Runtime callers cannot bypass UID validation with a non-string value."""
    invalid = cast(str, 42)
    with pytest.raises(InvalidUidError, match="string"):
        validate_uid(invalid)
