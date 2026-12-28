"""P7-01 synthetic checks that the observation assertions reject false success."""

from __future__ import annotations

from typing import cast

import pytest

from tests.integration.phase7.observations import ObservationError, RunObservations

pytestmark = pytest.mark.unit


def _command(
    *,
    sequence: int,
    task_id: str,
    goal_id: str,
    device_id: str = "UAV-001",
) -> dict[str, object]:
    return {
        "sequence": sequence,
        "task_id": task_id,
        "device_id": device_id,
        "goal_id": goal_id,
        "claim_id": goal_id,
        "status": "SUCCEEDED",
        "stop_confirmed": True,
    }


def _resource_event(
    *,
    sequence: int,
    operation: str,
    task_id: str,
    claim_id: str,
    status: str,
    device_id: str = "UAV-001",
) -> dict[str, object]:
    return {
        "sequence": sequence,
        "operation": operation,
        "resource_id": device_id,
        "task_id": task_id,
        "claim_id": claim_id,
        "status": status,
    }


def _observations(
    *,
    commands: list[dict[str, object]],
    events: list[dict[str, object]],
    active: list[dict[str, object]] | None = None,
) -> RunObservations:
    resource_report: dict[str, object] = {
        "events": events,
        "active": [] if active is None else active,
        "runtime_closed": True,
    }
    device_report: dict[str, object] = {
        "commands": commands,
        "stop_requests": [],
        "pending_claims_before_close": [],
        "runtime_closed": True,
        "active_sessions_after_close": 0,
    }
    return RunObservations.from_reports(
        resource_report=resource_report,
        device_report=device_report,
    )


def test_p701_observation_rejects_duplicate_enqueue() -> None:
    observations = _observations(
        commands=[
            _command(sequence=1, task_id="T-1", goal_id="G-1"),
            _command(sequence=2, task_id="T-1", goal_id="G-1"),
        ],
        events=[
            _resource_event(
                sequence=1,
                operation="acquire",
                task_id="T-1",
                claim_id="G-1",
                status="GRANTED",
            ),
            _resource_event(
                sequence=2,
                operation="release",
                task_id="T-1",
                claim_id="G-1",
                status="RELEASED",
            ),
        ],
    )
    with pytest.raises(ObservationError, match="duplicate enqueue"):
        observations.assert_single_enqueue(task_id="T-1", device_id="UAV-001")


def test_p701_observation_rejects_sibling_claim_release_or_loss() -> None:
    observations = _observations(
        commands=[
            _command(sequence=1, task_id="T-2", goal_id="G-1"),
            _command(sequence=2, task_id="T-2", goal_id="G-2"),
        ],
        events=[
            _resource_event(
                sequence=1,
                operation="acquire",
                task_id="T-2",
                claim_id="G-1",
                status="GRANTED",
            ),
            _resource_event(
                sequence=2,
                operation="acquire",
                task_id="T-2",
                claim_id="G-2",
                status="GRANTED",
            ),
            _resource_event(
                sequence=3,
                operation="release",
                task_id="T-2",
                claim_id="G-1",
                status="RELEASED",
            ),
            _resource_event(
                sequence=4,
                operation="release",
                task_id="T-2",
                claim_id="G-2",
                status="RELEASED",
            ),
        ],
    )
    with pytest.raises(ObservationError, match="sibling claim release"):
        observations.assert_release_claims(
            task_id="T-2",
            expected_claim_ids=("G-1",),
        )

    sibling_lost = _observations(
        commands=[
            _command(sequence=1, task_id="T-3", goal_id="G-1"),
            _command(sequence=2, task_id="T-3", goal_id="G-2"),
        ],
        events=[
            _resource_event(
                sequence=1,
                operation="acquire",
                task_id="T-3",
                claim_id="G-1",
                status="GRANTED",
            ),
            _resource_event(
                sequence=2,
                operation="acquire",
                task_id="T-3",
                claim_id="G-2",
                status="GRANTED",
            ),
            _resource_event(
                sequence=3,
                operation="release",
                task_id="T-3",
                claim_id="G-1",
                status="RELEASED",
            ),
        ],
        active=[],
    )
    with pytest.raises(ObservationError, match="active claim set mismatch"):
        sibling_lost.assert_active_claim_set({"T-3": ("G-2",)})


def test_p701_run_metadata_is_sanitized(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.integration.phase7.observations import collect_run_metadata

    def fake_git_stdout(*args: str) -> str:
        return "deadbeef" if args[:1] == ("rev-parse",) else ""

    monkeypatch.setattr("tests.integration.phase7.observations._git_stdout", fake_git_stdout)
    metadata = collect_run_metadata(
        profile="three_device_browser",
        parameters={"device_faults": False},
    )
    assert metadata["candidate_commit"] == "deadbeef"
    assert metadata["worktree_clean"] is True
    assert cast(dict[str, object], metadata["toolchain"])["python"] == "3.12.13"
    assert set(cast(dict[str, object], metadata["parameters"])) == {"device_faults"}
