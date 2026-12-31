"""Validated Resource Service bindings and pure request/response checks."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from google.protobuf import message

from command_platform.resources.v1 import resource_pb2
from command_platform_sdk import ContractValidationError, ServiceSpec, validate_uid

RESOURCE_ACQUIRE_UID = "resources/acquire"
RESOURCE_RELEASE_UID = "resources/release"
RESOURCE_WITHDRAW_UID = "resources/withdraw"
RESOURCE_GET_UID = "resources/get"
RESOURCE_GET_CLAIM_UID = "resources/get_claim"

_RESOURCE_SERVICE = resource_pb2.DESCRIPTOR.services_by_name["ResourceService"]
ACQUIRE_SPEC: ServiceSpec[
    resource_pb2.AcquireRequest,
    resource_pb2.AcquireResponse,
] = ServiceSpec(
    _RESOURCE_SERVICE.methods_by_name["Acquire"],
    resource_pb2.AcquireRequest,
    resource_pb2.AcquireResponse,
)
RELEASE_SPEC: ServiceSpec[
    resource_pb2.ReleaseRequest,
    resource_pb2.ReleaseResponse,
] = ServiceSpec(
    _RESOURCE_SERVICE.methods_by_name["Release"],
    resource_pb2.ReleaseRequest,
    resource_pb2.ReleaseResponse,
)
WITHDRAW_SPEC: ServiceSpec[
    resource_pb2.WithdrawRequest,
    resource_pb2.WithdrawResponse,
] = ServiceSpec(
    _RESOURCE_SERVICE.methods_by_name["Withdraw"],
    resource_pb2.WithdrawRequest,
    resource_pb2.WithdrawResponse,
)
GET_SPEC: ServiceSpec[
    resource_pb2.GetRequest,
    resource_pb2.GetResponse,
] = ServiceSpec(
    _RESOURCE_SERVICE.methods_by_name["Get"],
    resource_pb2.GetRequest,
    resource_pb2.GetResponse,
)
GET_CLAIM_SPEC: ServiceSpec[
    resource_pb2.GetRequest,
    resource_pb2.GetResponse,
] = ServiceSpec(
    _RESOURCE_SERVICE.methods_by_name["GetClaim"],
    resource_pb2.GetRequest,
    resource_pb2.GetResponse,
)

_ACQUIRE_STATUSES = frozenset[int](
    {
        resource_pb2.AcquireResponse.STATUS_GRANTED,
        resource_pb2.AcquireResponse.STATUS_BUSY,
        resource_pb2.AcquireResponse.STATUS_CLOSED,
    }
)
_RELEASE_STATUSES = frozenset[int](
    {
        resource_pb2.ReleaseResponse.STATUS_RELEASED,
        resource_pb2.ReleaseResponse.STATUS_MISMATCH,
    }
)
_WITHDRAW_STATUSES = frozenset[int]({resource_pb2.WithdrawResponse.STATUS_CLOSED})
_GET_RESOURCE_STATUSES = frozenset[int](
    {
        resource_pb2.GetResponse.STATUS_FREE,
        resource_pb2.GetResponse.STATUS_OCCUPIED,
    }
)
_GET_CLAIM_STATUSES = frozenset[int](
    {
        resource_pb2.GetResponse.STATUS_GRANTED,
        resource_pb2.GetResponse.STATUS_BUSY,
        resource_pb2.GetResponse.STATUS_CLOSED,
        resource_pb2.GetResponse.STATUS_NOT_FOUND,
    }
)


class ResourceValidationReason(StrEnum):
    """Stable reasons returned by pure resource contract validation."""

    INVALID_CLAIM_ID = "INVALID_CLAIM_ID"
    INVALID_RESOURCE_ID = "INVALID_RESOURCE_ID"
    INVALID_SITE_ID = "INVALID_SITE_ID"
    INVALID_STATUS = "INVALID_STATUS"
    INVALID_SUMMARY_FIELDS = "INVALID_SUMMARY_FIELDS"
    MISSING_CLAIM = "MISSING_CLAIM"
    MISSING_CLAIM_ID = "MISSING_CLAIM_ID"
    MISSING_RESOURCE = "MISSING_RESOURCE"
    MISSING_TARGET = "MISSING_TARGET"
    MISSING_TASK_ID = "MISSING_TASK_ID"
    SITE_MISMATCH = "SITE_MISMATCH"
    WRONG_TARGET_BRANCH = "WRONG_TARGET_BRANCH"


class ResourceValidationError(ValueError):
    """Raised when a resource request or response violates its public contract."""

    def __init__(self, reason: ResourceValidationReason, message_text: str) -> None:
        super().__init__(message_text)
        self.reason = reason


def _require_message[MessageT: message.Message](
    value: object,
    expected: type[MessageT],
    *,
    label: str,
) -> MessageT:
    if not isinstance(value, expected):
        raise TypeError(f"{label} must be {expected.__name__}")
    return value


def _require_expected_site(expected_site_id: str) -> str:
    if not expected_site_id.strip():
        raise ResourceValidationError(
            ResourceValidationReason.INVALID_SITE_ID,
            "expected site_id must be a non-empty string",
        )
    return expected_site_id


def validate_resource_key(
    resource: object,
    *,
    expected_site_id: str,
) -> resource_pb2.ResourceKey:
    """Require a non-empty resource key bound to the configured site."""
    expected_site = _require_expected_site(expected_site_id)
    validated = _require_message(resource, resource_pb2.ResourceKey, label="resource")
    if not validated.site_id.strip():
        raise ResourceValidationError(
            ResourceValidationReason.INVALID_SITE_ID,
            "resource.site_id must be a non-empty string",
        )
    if validated.site_id != expected_site:
        raise ResourceValidationError(
            ResourceValidationReason.SITE_MISMATCH,
            f"resource.site_id {validated.site_id!r} does not match site {expected_site!r}",
        )
    if not validated.resource_id.strip():
        raise ResourceValidationError(
            ResourceValidationReason.INVALID_RESOURCE_ID,
            "resource.resource_id must be a non-empty string",
        )
    return validated


def validate_claim(
    claim: object,
    *,
    expected_site_id: str,
) -> resource_pb2.Claim:
    """Require one complete claim with non-empty IDs and a canonical UUID."""
    validated = _require_message(claim, resource_pb2.Claim, label="claim")
    if not validated.HasField("resource"):
        raise ResourceValidationError(
            ResourceValidationReason.MISSING_RESOURCE,
            "claim.resource is required",
        )
    validate_resource_key(validated.resource, expected_site_id=expected_site_id)
    if not validated.task_id.strip():
        raise ResourceValidationError(
            ResourceValidationReason.MISSING_TASK_ID,
            "claim.task_id must be a non-empty string",
        )
    if not validated.claim_id.strip():
        raise ResourceValidationError(
            ResourceValidationReason.MISSING_CLAIM_ID,
            "claim.claim_id must be a non-empty string",
        )
    try:
        parsed = UUID(validated.claim_id)
    except ValueError:
        raise ResourceValidationError(
            ResourceValidationReason.INVALID_CLAIM_ID,
            "claim.claim_id must be a canonical UUID string",
        ) from None
    if str(parsed) != validated.claim_id:
        raise ResourceValidationError(
            ResourceValidationReason.INVALID_CLAIM_ID,
            "claim.claim_id must be a canonical UUID string",
        )
    return validated


def validate_acquire_request(
    request: object,
    *,
    expected_site_id: str,
) -> resource_pb2.Claim:
    """Validate an Acquire request and return its claim."""
    validated = _require_message(request, resource_pb2.AcquireRequest, label="request")
    if not validated.HasField("claim"):
        raise ResourceValidationError(
            ResourceValidationReason.MISSING_CLAIM,
            "AcquireRequest.claim is required",
        )
    return validate_claim(validated.claim, expected_site_id=expected_site_id)


def validate_release_request(
    request: object,
    *,
    expected_site_id: str,
) -> resource_pb2.Claim:
    """Validate a Release request and return its claim."""
    validated = _require_message(request, resource_pb2.ReleaseRequest, label="request")
    if not validated.HasField("claim"):
        raise ResourceValidationError(
            ResourceValidationReason.MISSING_CLAIM,
            "ReleaseRequest.claim is required",
        )
    return validate_claim(validated.claim, expected_site_id=expected_site_id)


def validate_withdraw_request(
    request: object,
    *,
    expected_site_id: str,
) -> resource_pb2.Claim:
    """Validate a Withdraw request and return its claim."""
    validated = _require_message(request, resource_pb2.WithdrawRequest, label="request")
    if not validated.HasField("claim"):
        raise ResourceValidationError(
            ResourceValidationReason.MISSING_CLAIM,
            "WithdrawRequest.claim is required",
        )
    return validate_claim(validated.claim, expected_site_id=expected_site_id)


def validate_get_resource_request(
    request: object,
    *,
    expected_site_id: str,
) -> resource_pb2.ResourceKey:
    """Validate the resource-only branch of resources/get."""
    validated = _require_message(request, resource_pb2.GetRequest, label="request")
    target = validated.WhichOneof("target")
    if target is None:
        raise ResourceValidationError(
            ResourceValidationReason.MISSING_TARGET,
            "GetRequest target is required",
        )
    if target != "resource":
        raise ResourceValidationError(
            ResourceValidationReason.WRONG_TARGET_BRANCH,
            "resources/get requires GetRequest.resource",
        )
    return validate_resource_key(validated.resource, expected_site_id=expected_site_id)


def validate_get_claim_request(
    request: object,
    *,
    expected_site_id: str,
) -> resource_pb2.Claim:
    """Validate the claim-only branch of resources/get_claim."""
    validated = _require_message(request, resource_pb2.GetRequest, label="request")
    target = validated.WhichOneof("target")
    if target is None:
        raise ResourceValidationError(
            ResourceValidationReason.MISSING_TARGET,
            "GetRequest target is required",
        )
    if target != "claim":
        raise ResourceValidationError(
            ResourceValidationReason.WRONG_TARGET_BRANCH,
            "resources/get_claim requires GetRequest.claim",
        )
    return validate_claim(validated.claim, expected_site_id=expected_site_id)


def validate_acquire_response(response: object) -> resource_pb2.AcquireResponse:
    """Require an Acquire response to carry only one of its three defined statuses."""
    validated = _require_message(
        response,
        resource_pb2.AcquireResponse,
        label="response",
    )
    if validated.status not in _ACQUIRE_STATUSES:
        raise ResourceValidationError(
            ResourceValidationReason.INVALID_STATUS,
            f"AcquireResponse.status has invalid value {validated.status}",
        )
    return validated


def validate_release_response(response: object) -> resource_pb2.ReleaseResponse:
    """Require a Release response to carry RELEASED or MISMATCH."""
    validated = _require_message(
        response,
        resource_pb2.ReleaseResponse,
        label="response",
    )
    if validated.status not in _RELEASE_STATUSES:
        raise ResourceValidationError(
            ResourceValidationReason.INVALID_STATUS,
            f"ReleaseResponse.status has invalid value {validated.status}",
        )
    return validated


def validate_withdraw_response(response: object) -> resource_pb2.WithdrawResponse:
    """Require a Withdraw response to carry CLOSED."""
    validated = _require_message(
        response,
        resource_pb2.WithdrawResponse,
        label="response",
    )
    if validated.status not in _WITHDRAW_STATUSES:
        raise ResourceValidationError(
            ResourceValidationReason.INVALID_STATUS,
            f"WithdrawResponse.status has invalid value {validated.status}",
        )
    return validated


def validate_get_resource_response(response: object) -> resource_pb2.GetResponse:
    """Require the resources/get summary branch, statuses, and optional detail pairing."""
    validated = _require_message(response, resource_pb2.GetResponse, label="response")
    if validated.status not in _GET_RESOURCE_STATUSES:
        raise ResourceValidationError(
            ResourceValidationReason.INVALID_STATUS,
            f"resources/get returned invalid status {validated.status}",
        )
    has_owner = validated.HasField("owner_task_id")
    has_ref_count = validated.HasField("ref_count")
    if validated.status == resource_pb2.GetResponse.STATUS_FREE and (has_owner or has_ref_count):
        raise ResourceValidationError(
            ResourceValidationReason.INVALID_SUMMARY_FIELDS,
            "FREE summary must not include owner_task_id or ref_count",
        )
    if validated.status == resource_pb2.GetResponse.STATUS_OCCUPIED:
        if has_owner != has_ref_count:
            raise ResourceValidationError(
                ResourceValidationReason.INVALID_SUMMARY_FIELDS,
                "OCCUPIED summary owner_task_id and ref_count must be present together",
            )
        if has_owner and (not validated.owner_task_id.strip() or validated.ref_count == 0):
            raise ResourceValidationError(
                ResourceValidationReason.INVALID_SUMMARY_FIELDS,
                "OCCUPIED summary requires a non-empty owner and positive ref_count",
            )
    return validated


def validate_get_claim_response(response: object) -> resource_pb2.GetResponse:
    """Require the resources/get_claim detail branch without summary fields."""
    validated = _require_message(response, resource_pb2.GetResponse, label="response")
    if validated.status not in _GET_CLAIM_STATUSES:
        raise ResourceValidationError(
            ResourceValidationReason.INVALID_STATUS,
            f"resources/get_claim returned invalid status {validated.status}",
        )
    if validated.HasField("owner_task_id") or validated.HasField("ref_count"):
        raise ResourceValidationError(
            ResourceValidationReason.INVALID_SUMMARY_FIELDS,
            "resources/get_claim must not include owner_task_id or ref_count",
        )
    return validated


def is_acquire_granted(response: object) -> bool:
    """Return whether a validated Acquire response is an effective grant."""
    return validate_acquire_response(response).status == resource_pb2.AcquireResponse.STATUS_GRANTED


def is_claim_granted(response: object) -> bool:
    """Return whether a validated GetClaim response confirms an active claim."""
    return validate_get_claim_response(response).status == resource_pb2.GetResponse.STATUS_GRANTED


@dataclass(frozen=True, slots=True)
class ResourceServiceBinding[
    RequestT: message.Message,
    ResponseT: message.Message,
]:
    """One resource business UID paired with its validated SDK ServiceSpec."""

    uid: str
    spec: ServiceSpec[RequestT, ResponseT]

    def __post_init__(self) -> None:
        validate_uid(self.uid)


@dataclass(frozen=True, slots=True)
class ResourceServiceBindings:
    """The five unique resource service bindings shared by clients and servers."""

    acquire: ResourceServiceBinding[
        resource_pb2.AcquireRequest,
        resource_pb2.AcquireResponse,
    ]
    release: ResourceServiceBinding[
        resource_pb2.ReleaseRequest,
        resource_pb2.ReleaseResponse,
    ]
    withdraw: ResourceServiceBinding[
        resource_pb2.WithdrawRequest,
        resource_pb2.WithdrawResponse,
    ]
    get: ResourceServiceBinding[
        resource_pb2.GetRequest,
        resource_pb2.GetResponse,
    ]
    get_claim: ResourceServiceBinding[
        resource_pb2.GetRequest,
        resource_pb2.GetResponse,
    ]

    def __post_init__(self) -> None:
        bindings = (
            ("Acquire", self.acquire),
            ("Release", self.release),
            ("Withdraw", self.withdraw),
            ("Get", self.get),
            ("GetClaim", self.get_claim),
        )
        if len({binding.uid for _, binding in bindings}) != len(bindings):
            raise ContractValidationError("resource Service UIDs must be distinct")
        expected_service = "command_platform.resources.v1.ResourceService"
        for method_name, binding in bindings:
            method = binding.spec.method
            if (
                method.name != method_name
                or method.containing_service.full_name != expected_service
            ):
                raise ContractValidationError(
                    f"resource binding {binding.uid!r} must bind {expected_service}.{method_name}"
                )


RESOURCE_SERVICE_BINDINGS = ResourceServiceBindings(
    acquire=ResourceServiceBinding(RESOURCE_ACQUIRE_UID, ACQUIRE_SPEC),
    release=ResourceServiceBinding(RESOURCE_RELEASE_UID, RELEASE_SPEC),
    withdraw=ResourceServiceBinding(RESOURCE_WITHDRAW_UID, WITHDRAW_SPEC),
    get=ResourceServiceBinding(RESOURCE_GET_UID, GET_SPEC),
    get_claim=ResourceServiceBinding(RESOURCE_GET_CLAIM_UID, GET_CLAIM_SPEC),
)

__all__ = [
    "ACQUIRE_SPEC",
    "GET_CLAIM_SPEC",
    "GET_SPEC",
    "RELEASE_SPEC",
    "RESOURCE_ACQUIRE_UID",
    "RESOURCE_GET_CLAIM_UID",
    "RESOURCE_GET_UID",
    "RESOURCE_RELEASE_UID",
    "RESOURCE_SERVICE_BINDINGS",
    "RESOURCE_WITHDRAW_UID",
    "WITHDRAW_SPEC",
    "ResourceServiceBinding",
    "ResourceServiceBindings",
    "ResourceValidationError",
    "ResourceValidationReason",
    "is_acquire_granted",
    "is_claim_granted",
    "validate_acquire_request",
    "validate_acquire_response",
    "validate_claim",
    "validate_get_claim_request",
    "validate_get_claim_response",
    "validate_get_resource_request",
    "validate_get_resource_response",
    "validate_release_request",
    "validate_release_response",
    "validate_resource_key",
    "validate_withdraw_request",
    "validate_withdraw_response",
]
