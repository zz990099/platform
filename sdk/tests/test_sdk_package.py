"""Package-local unit tests for the public SDK skeleton."""

from __future__ import annotations

import pytest

import command_platform_sdk

pytestmark = pytest.mark.unit


def test_sdk_package_exports_its_version() -> None:
    """The package exposes the locked public version through its exported name."""
    assert set(command_platform_sdk.__all__) == {
        "AcceptedGoal",
        "ActionCallError",
        "ActionCancelTimeoutError",
        "ActionClient",
        "ActionSpec",
        "ActionEndpoints",
        "ActionMultipleRepliesError",
        "ActionNotAcceptedError",
        "ActionProtocolError",
        "ActionServer",
        "ActionServerError",
        "ActionUnavailableError",
        "ActionUnknownGoalError",
        "ActionResultTimeoutError",
        "ActiveGoalsError",
        "ContractValidationError",
        "GoalContext",
        "GoalHandle",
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
        "ServiceHandlerError",
        "ServiceMultipleRepliesError",
        "ServiceProtocolError",
        "ServiceRejectedError",
        "ServiceSpec",
        "ServiceTimeoutError",
        "ServiceUnavailableError",
        "SessionClosedError",
        "SubmissionUnknown",
        "Subscription",
        "SubscriptionCallback",
        "UidConflictError",
        "__version__",
        "action_endpoints",
        "client_session_config",
        "open_session",
        "validate_uid",
    }
    assert command_platform_sdk.__version__ == "0.1.0"
