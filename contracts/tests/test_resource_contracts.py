"""Resource service contract, binding, round-trip, and validation tests."""

from __future__ import annotations

from typing import Any, cast

import pytest

from command_platform.resources.v1 import resource_pb2
from command_platform_contracts.resources.v1.bindings import (
    ACQUIRE_SPEC,
    GET_CLAIM_SPEC,
    GET_SPEC,
    RELEASE_SPEC,
    RESOURCE_ACQUIRE_UID,
    RESOURCE_GET_CLAIM_UID,
    RESOURCE_GET_UID,
    RESOURCE_RELEASE_UID,
    RESOURCE_SERVICE_BINDINGS,
    RESOURCE_WITHDRAW_UID,
    WITHDRAW_SPEC,
    ResourceServiceBinding,
    ResourceServiceBindings,
    ResourceValidationError,
    ResourceValidationReason,
    is_acquire_granted,
    is_claim_granted,
    validate_acquire_request,
    validate_acquire_response,
    validate_claim,
    validate_get_claim_request,
    validate_get_claim_response,
    validate_get_resource_request,
    validate_get_resource_response,
    validate_release_request,
    validate_release_response,
    validate_resource_key,
    validate_withdraw_request,
    validate_withdraw_response,
)
from command_platform_sdk import ContractValidationError, InvalidUidError

pytestmark = pytest.mark.contract

SITE_ID = "site-a"
RESOURCE_ID = "UAV-001"
TASK_ID = "task-a"
CLAIM_ID = "123e4567-e89b-12d3-a456-426614174000"


def _resource(
    *,
    site_id: str = SITE_ID,
    resource_id: str = RESOURCE_ID,
) -> resource_pb2.ResourceKey:
    return resource_pb2.ResourceKey(
        site_id=site_id,
        resource_id=resource_id,
    )


def _claim(
    *,
    site_id: str = SITE_ID,
    resource_id: str = RESOURCE_ID,
    task_id: str = TASK_ID,
    claim_id: str = CLAIM_ID,
) -> resource_pb2.Claim:
    return resource_pb2.Claim(
        resource=_resource(site_id=site_id, resource_id=resource_id),
        task_id=task_id,
        claim_id=claim_id,
    )


def test_a301_resource_fields_enums_and_bindings_are_frozen() -> None:
    """A3-01: field numbers, statuses, method contracts, and UIDs stay stable."""
    assert resource_pb2.ResourceKey.SITE_ID_FIELD_NUMBER == 1
    assert resource_pb2.ResourceKey.RESOURCE_ID_FIELD_NUMBER == 2
    assert resource_pb2.Claim.RESOURCE_FIELD_NUMBER == 1
    assert resource_pb2.Claim.TASK_ID_FIELD_NUMBER == 2
    assert resource_pb2.Claim.CLAIM_ID_FIELD_NUMBER == 3
    assert resource_pb2.AcquireRequest.CLAIM_FIELD_NUMBER == 1
    assert resource_pb2.ReleaseRequest.CLAIM_FIELD_NUMBER == 1
    assert resource_pb2.WithdrawRequest.CLAIM_FIELD_NUMBER == 1
    assert resource_pb2.GetRequest.RESOURCE_FIELD_NUMBER == 1
    assert resource_pb2.GetRequest.CLAIM_FIELD_NUMBER == 2
    assert resource_pb2.GetResponse.STATUS_FIELD_NUMBER == 1
    assert resource_pb2.GetResponse.OWNER_TASK_ID_FIELD_NUMBER == 2
    assert resource_pb2.GetResponse.REF_COUNT_FIELD_NUMBER == 3

    assert resource_pb2.AcquireResponse.STATUS_UNSPECIFIED == 0
    assert resource_pb2.AcquireResponse.STATUS_GRANTED == 1
    assert resource_pb2.AcquireResponse.STATUS_BUSY == 2
    assert resource_pb2.AcquireResponse.STATUS_CLOSED == 3
    assert resource_pb2.ReleaseResponse.STATUS_RELEASED == 1
    assert resource_pb2.ReleaseResponse.STATUS_MISMATCH == 2
    assert resource_pb2.WithdrawResponse.STATUS_CLOSED == 1
    assert resource_pb2.GetResponse.STATUS_FREE == 1
    assert resource_pb2.GetResponse.STATUS_OCCUPIED == 2
    assert resource_pb2.GetResponse.STATUS_GRANTED == 3
    assert resource_pb2.GetResponse.STATUS_BUSY == 4
    assert resource_pb2.GetResponse.STATUS_CLOSED == 5
    assert resource_pb2.GetResponse.STATUS_NOT_FOUND == 6

    assert RESOURCE_ACQUIRE_UID == "resources/acquire"
    assert RESOURCE_RELEASE_UID == "resources/release"
    assert RESOURCE_WITHDRAW_UID == "resources/withdraw"
    assert RESOURCE_GET_UID == "resources/get"
    assert RESOURCE_GET_CLAIM_UID == "resources/get_claim"
    assert (
        len(
            {
                RESOURCE_ACQUIRE_UID,
                RESOURCE_RELEASE_UID,
                RESOURCE_WITHDRAW_UID,
                RESOURCE_GET_UID,
                RESOURCE_GET_CLAIM_UID,
            }
        )
        == 5
    )

    assert ACQUIRE_SPEC.contract == ("command_platform.resources.v1.ResourceService.Acquire")
    assert RELEASE_SPEC.contract == ("command_platform.resources.v1.ResourceService.Release")
    assert WITHDRAW_SPEC.contract == ("command_platform.resources.v1.ResourceService.Withdraw")
    assert GET_SPEC.contract == "command_platform.resources.v1.ResourceService.Get"
    assert GET_CLAIM_SPEC.contract == ("command_platform.resources.v1.ResourceService.GetClaim")
    assert RESOURCE_SERVICE_BINDINGS.acquire.spec is ACQUIRE_SPEC
    assert RESOURCE_SERVICE_BINDINGS.release.spec is RELEASE_SPEC
    assert RESOURCE_SERVICE_BINDINGS.withdraw.spec is WITHDRAW_SPEC
    assert RESOURCE_SERVICE_BINDINGS.get.spec is GET_SPEC
    assert RESOURCE_SERVICE_BINDINGS.get_claim.spec is GET_CLAIM_SPEC
    assert RESOURCE_SERVICE_BINDINGS.get.spec.request_type is resource_pb2.GetRequest
    assert RESOURCE_SERVICE_BINDINGS.get.spec.response_type is resource_pb2.GetResponse
    assert RESOURCE_SERVICE_BINDINGS.get_claim.spec.request_type is resource_pb2.GetRequest
    assert RESOURCE_SERVICE_BINDINGS.get_claim.spec.response_type is resource_pb2.GetResponse


def test_a301_resource_messages_round_trip_with_branch_and_field_presence() -> None:
    """A3-01: requests, responses, oneofs, and summary field presence round trip."""
    resource = _resource()
    assert resource_pb2.ResourceKey.FromString(resource.SerializeToString()) == resource

    claim = _claim()
    assert claim.HasField("resource")
    assert resource_pb2.Claim.FromString(claim.SerializeToString()) == claim

    acquire = resource_pb2.AcquireRequest(claim=claim)
    assert acquire.HasField("claim")
    assert resource_pb2.AcquireRequest.FromString(acquire.SerializeToString()) == acquire
    assert (
        resource_pb2.ReleaseRequest.FromString(
            resource_pb2.ReleaseRequest(claim=claim).SerializeToString()
        ).claim
        == claim
    )
    assert (
        resource_pb2.WithdrawRequest.FromString(
            resource_pb2.WithdrawRequest(claim=claim).SerializeToString()
        ).claim
        == claim
    )

    get_resource = resource_pb2.GetRequest(resource=resource)
    assert get_resource.WhichOneof("target") == "resource"
    assert resource_pb2.GetRequest.FromString(get_resource.SerializeToString()) == get_resource
    get_claim = resource_pb2.GetRequest(claim=claim)
    assert get_claim.WhichOneof("target") == "claim"
    assert resource_pb2.GetRequest.FromString(get_claim.SerializeToString()) == get_claim

    occupied = resource_pb2.GetResponse(
        status=resource_pb2.GetResponse.STATUS_OCCUPIED,
        owner_task_id=TASK_ID,
        ref_count=2,
    )
    assert occupied.HasField("owner_task_id")
    assert occupied.HasField("ref_count")
    assert resource_pb2.GetResponse.FromString(occupied.SerializeToString()) == occupied
    free = resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_FREE)
    assert not free.HasField("owner_task_id")
    assert not free.HasField("ref_count")

    for response in (
        resource_pb2.AcquireResponse(status=resource_pb2.AcquireResponse.STATUS_GRANTED),
        resource_pb2.ReleaseResponse(status=resource_pb2.ReleaseResponse.STATUS_RELEASED),
        resource_pb2.WithdrawResponse(status=resource_pb2.WithdrawResponse.STATUS_CLOSED),
    ):
        assert type(response).FromString(response.SerializeToString()) == response


def test_a301_resource_bindings_require_five_distinct_valid_methods() -> None:
    """A3-01: bindings reject duplicate UIDs, invalid UIDs, and mismatched methods."""
    with pytest.raises(InvalidUidError):
        ResourceServiceBinding(" ", ACQUIRE_SPEC)

    with pytest.raises(ContractValidationError, match="must be distinct"):
        ResourceServiceBindings(
            acquire=RESOURCE_SERVICE_BINDINGS.acquire,
            release=cast(
                Any,
                ResourceServiceBinding(RESOURCE_ACQUIRE_UID, RELEASE_SPEC),
            ),
            withdraw=RESOURCE_SERVICE_BINDINGS.withdraw,
            get=RESOURCE_SERVICE_BINDINGS.get,
            get_claim=RESOURCE_SERVICE_BINDINGS.get_claim,
        )

    with pytest.raises(ContractValidationError, match="must bind"):
        ResourceServiceBindings(
            acquire=cast(
                Any,
                ResourceServiceBinding(RESOURCE_ACQUIRE_UID, RELEASE_SPEC),
            ),
            release=RESOURCE_SERVICE_BINDINGS.release,
            withdraw=RESOURCE_SERVICE_BINDINGS.withdraw,
            get=RESOURCE_SERVICE_BINDINGS.get,
            get_claim=RESOURCE_SERVICE_BINDINGS.get_claim,
        )


def test_a301_response_status_sets_separate_summary_and_claim_details() -> None:
    """A3-01: invalid statuses and cross-method response payloads are never grants."""
    assert is_acquire_granted(
        resource_pb2.AcquireResponse(status=resource_pb2.AcquireResponse.STATUS_GRANTED)
    )
    assert not is_acquire_granted(
        resource_pb2.AcquireResponse(status=resource_pb2.AcquireResponse.STATUS_BUSY)
    )
    assert not is_acquire_granted(
        resource_pb2.AcquireResponse(status=resource_pb2.AcquireResponse.STATUS_CLOSED)
    )
    assert is_claim_granted(
        resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_GRANTED)
    )
    assert not is_claim_granted(
        resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_NOT_FOUND)
    )

    with pytest.raises(TypeError, match="AcquireResponse"):
        is_acquire_granted(
            resource_pb2.ReleaseResponse(status=resource_pb2.ReleaseResponse.STATUS_RELEASED)
        )
    with pytest.raises(TypeError, match="GetResponse"):
        is_claim_granted(
            resource_pb2.AcquireResponse(status=resource_pb2.AcquireResponse.STATUS_GRANTED)
        )
    with pytest.raises(ResourceValidationError) as invalid_acquire:
        validate_acquire_response(resource_pb2.AcquireResponse(status=cast(Any, 99)))
    assert invalid_acquire.value.reason is ResourceValidationReason.INVALID_STATUS

    validate_release_response(
        resource_pb2.ReleaseResponse(status=resource_pb2.ReleaseResponse.STATUS_RELEASED)
    )
    validate_release_response(
        resource_pb2.ReleaseResponse(status=resource_pb2.ReleaseResponse.STATUS_MISMATCH)
    )
    with pytest.raises(ResourceValidationError):
        validate_release_response(resource_pb2.ReleaseResponse(status=cast(Any, 3)))

    validate_withdraw_response(
        resource_pb2.WithdrawResponse(status=resource_pb2.WithdrawResponse.STATUS_CLOSED)
    )
    with pytest.raises(ResourceValidationError):
        validate_withdraw_response(
            resource_pb2.WithdrawResponse(status=resource_pb2.WithdrawResponse.STATUS_UNSPECIFIED)
        )

    validate_get_resource_response(
        resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_FREE)
    )
    validate_get_resource_response(
        resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_OCCUPIED)
    )
    validate_get_resource_response(
        resource_pb2.GetResponse(
            status=resource_pb2.GetResponse.STATUS_OCCUPIED,
            owner_task_id=TASK_ID,
            ref_count=1,
        )
    )
    with pytest.raises(ResourceValidationError) as cross_summary:
        validate_get_resource_response(
            resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_GRANTED)
        )
    assert cross_summary.value.reason is ResourceValidationReason.INVALID_STATUS
    with pytest.raises(ResourceValidationError) as free_detail:
        validate_get_resource_response(
            resource_pb2.GetResponse(
                status=resource_pb2.GetResponse.STATUS_FREE,
                owner_task_id=TASK_ID,
            )
        )
    assert free_detail.value.reason is ResourceValidationReason.INVALID_SUMMARY_FIELDS
    with pytest.raises(ResourceValidationError) as partial_occupied:
        validate_get_resource_response(
            resource_pb2.GetResponse(
                status=resource_pb2.GetResponse.STATUS_OCCUPIED,
                owner_task_id=TASK_ID,
            )
        )
    assert partial_occupied.value.reason is ResourceValidationReason.INVALID_SUMMARY_FIELDS
    with pytest.raises(ResourceValidationError):
        validate_get_resource_response(
            resource_pb2.GetResponse(
                status=resource_pb2.GetResponse.STATUS_OCCUPIED,
                owner_task_id="",
                ref_count=0,
            )
        )

    for status in (
        resource_pb2.GetResponse.STATUS_GRANTED,
        resource_pb2.GetResponse.STATUS_BUSY,
        resource_pb2.GetResponse.STATUS_CLOSED,
        resource_pb2.GetResponse.STATUS_NOT_FOUND,
    ):
        validate_get_claim_response(resource_pb2.GetResponse(status=status))
    for status in (
        resource_pb2.GetResponse.STATUS_FREE,
        resource_pb2.GetResponse.STATUS_OCCUPIED,
        resource_pb2.GetResponse.STATUS_UNSPECIFIED,
    ):
        with pytest.raises(ResourceValidationError) as cross_claim:
            validate_get_claim_response(resource_pb2.GetResponse(status=status))
        assert cross_claim.value.reason is ResourceValidationReason.INVALID_STATUS
    for response in (
        resource_pb2.GetResponse(
            status=resource_pb2.GetResponse.STATUS_GRANTED,
            owner_task_id=TASK_ID,
        ),
        resource_pb2.GetResponse(
            status=resource_pb2.GetResponse.STATUS_GRANTED,
            ref_count=1,
        ),
    ):
        with pytest.raises(ResourceValidationError) as claim_detail:
            validate_get_claim_response(response)
        assert claim_detail.value.reason is ResourceValidationReason.INVALID_SUMMARY_FIELDS


def test_a302_resource_and_claim_validation_reject_invalid_ids_and_wrong_site() -> None:
    """A3-02: empty IDs, malformed UUIDs, missing resources, and wrong site fail."""
    assert validate_resource_key(_resource(), expected_site_id=SITE_ID) == _resource()
    with pytest.raises(ResourceValidationError) as expected_site:
        validate_resource_key(_resource(), expected_site_id=" ")
    assert expected_site.value.reason is ResourceValidationReason.INVALID_SITE_ID
    with pytest.raises(ResourceValidationError) as empty_site:
        validate_resource_key(_resource(site_id=" "), expected_site_id=SITE_ID)
    assert empty_site.value.reason is ResourceValidationReason.INVALID_SITE_ID
    with pytest.raises(ResourceValidationError) as wrong_site:
        validate_resource_key(_resource(site_id="site-b"), expected_site_id=SITE_ID)
    assert wrong_site.value.reason is ResourceValidationReason.SITE_MISMATCH
    with pytest.raises(ResourceValidationError) as empty_resource:
        validate_resource_key(_resource(resource_id=" "), expected_site_id=SITE_ID)
    assert empty_resource.value.reason is ResourceValidationReason.INVALID_RESOURCE_ID

    assert validate_claim(_claim(), expected_site_id=SITE_ID) == _claim()
    missing_resource = resource_pb2.Claim(task_id=TASK_ID, claim_id=CLAIM_ID)
    with pytest.raises(ResourceValidationError) as no_resource:
        validate_claim(missing_resource, expected_site_id=SITE_ID)
    assert no_resource.value.reason is ResourceValidationReason.MISSING_RESOURCE
    with pytest.raises(ResourceValidationError) as no_task:
        validate_claim(_claim(task_id=" "), expected_site_id=SITE_ID)
    assert no_task.value.reason is ResourceValidationReason.MISSING_TASK_ID
    with pytest.raises(ResourceValidationError) as no_claim:
        validate_claim(_claim(claim_id=" "), expected_site_id=SITE_ID)
    assert no_claim.value.reason is ResourceValidationReason.MISSING_CLAIM_ID
    for invalid_uuid in (
        "not-a-uuid",
        CLAIM_ID.upper(),
        "{" + CLAIM_ID + "}",
        CLAIM_ID.replace("-", ""),
    ):
        with pytest.raises(ResourceValidationError) as invalid:
            validate_claim(_claim(claim_id=invalid_uuid), expected_site_id=SITE_ID)
        assert invalid.value.reason is ResourceValidationReason.INVALID_CLAIM_ID
    with pytest.raises(ResourceValidationError) as claim_site:
        validate_claim(_claim(site_id="site-b"), expected_site_id=SITE_ID)
    assert claim_site.value.reason is ResourceValidationReason.SITE_MISMATCH


def test_a302_request_validation_is_separate_for_write_and_get_methods() -> None:
    """A3-02: missing claims, missing targets, and swapped branches fail explicitly."""
    claim = _claim()
    assert (
        validate_acquire_request(
            resource_pb2.AcquireRequest(claim=claim),
            expected_site_id=SITE_ID,
        )
        == claim
    )
    assert (
        validate_release_request(
            resource_pb2.ReleaseRequest(claim=claim),
            expected_site_id=SITE_ID,
        )
        == claim
    )
    assert (
        validate_withdraw_request(
            resource_pb2.WithdrawRequest(claim=claim),
            expected_site_id=SITE_ID,
        )
        == claim
    )

    for validator, request in (
        (validate_acquire_request, resource_pb2.AcquireRequest()),
        (validate_release_request, resource_pb2.ReleaseRequest()),
        (validate_withdraw_request, resource_pb2.WithdrawRequest()),
    ):
        with pytest.raises(ResourceValidationError) as missing:
            validator(request, expected_site_id=SITE_ID)
        assert missing.value.reason is ResourceValidationReason.MISSING_CLAIM

    with pytest.raises(TypeError, match="AcquireRequest"):
        validate_acquire_request(
            resource_pb2.ReleaseRequest(claim=claim),
            expected_site_id=SITE_ID,
        )
    with pytest.raises(TypeError, match="ReleaseRequest"):
        validate_release_request(
            resource_pb2.AcquireRequest(claim=claim),
            expected_site_id=SITE_ID,
        )
    with pytest.raises(TypeError, match="WithdrawRequest"):
        validate_withdraw_request(
            resource_pb2.AcquireRequest(claim=claim),
            expected_site_id=SITE_ID,
        )

    assert (
        validate_get_resource_request(
            resource_pb2.GetRequest(resource=_resource()),
            expected_site_id=SITE_ID,
        )
        == _resource()
    )
    assert (
        validate_get_claim_request(
            resource_pb2.GetRequest(claim=claim),
            expected_site_id=SITE_ID,
        )
        == claim
    )

    with pytest.raises(ResourceValidationError) as get_missing:
        validate_get_resource_request(resource_pb2.GetRequest(), expected_site_id=SITE_ID)
    assert get_missing.value.reason is ResourceValidationReason.MISSING_TARGET
    with pytest.raises(ResourceValidationError) as claim_missing:
        validate_get_claim_request(resource_pb2.GetRequest(), expected_site_id=SITE_ID)
    assert claim_missing.value.reason is ResourceValidationReason.MISSING_TARGET
    with pytest.raises(ResourceValidationError) as get_swapped:
        validate_get_resource_request(
            resource_pb2.GetRequest(claim=claim),
            expected_site_id=SITE_ID,
        )
    assert get_swapped.value.reason is ResourceValidationReason.WRONG_TARGET_BRANCH
    with pytest.raises(ResourceValidationError) as claim_swapped:
        validate_get_claim_request(
            resource_pb2.GetRequest(resource=_resource()),
            expected_site_id=SITE_ID,
        )
    assert claim_swapped.value.reason is ResourceValidationReason.WRONG_TARGET_BRANCH

    with pytest.raises(TypeError, match="GetRequest"):
        validate_get_resource_request(
            resource_pb2.AcquireRequest(claim=claim),
            expected_site_id=SITE_ID,
        )
    with pytest.raises(TypeError, match="GetRequest"):
        validate_get_claim_request(
            resource_pb2.AcquireRequest(claim=claim),
            expected_site_id=SITE_ID,
        )
