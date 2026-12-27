"""Package-local unit tests for the public SDK skeleton."""

from __future__ import annotations

import pytest

import command_platform_sdk

pytestmark = pytest.mark.unit


def test_sdk_package_exports_its_version() -> None:
    """The package exposes the locked public version through its exported name."""
    assert set(command_platform_sdk.__all__) == {
        "AcceptedGoal",
        "ActionSpec",
        "ActionEndpoints",
        "ActionServer",
        "ActiveGoalsError",
        "ContractValidationError",
        "GoalContext",
        "GoalScheduler",
        "GoalTerminalError",
        "InvalidGoalTransition",
        "InvalidUidError",
        "LiveRouter",
        "Node",
        "NodeClosedError",
        "Outcome",
        "Publisher",
        "Service",
        "ServiceCallError",
        "ServiceClient",
        "ServiceHandler",
        "ServiceMultipleRepliesError",
        "ServiceProtocolError",
        "ServiceRejectedError",
        "ServiceSpec",
        "ServiceTimeoutError",
        "ServiceUnavailableError",
        "SessionClosedError",
        "Subscription",
        "SubscriptionCallback",
        "UidConflictError",
        "__version__",
        "action_endpoints",
        "open_session",
        "validate_uid",
    }
    assert command_platform_sdk.__version__ == "0.1.0"
