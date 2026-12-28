"""P7-01 no-fault baselines over the real three-device Phase 6 site."""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import cast

import pytest

from tests.integration.phase7.observations import RunObservations
from tests.support.phase6_site import Phase6Site

pytestmark = pytest.mark.integration


def _read_json(path: Path) -> dict[str, object]:
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return cast(dict[str, object], raw)


def _require_report(value: dict[str, object] | None, label: str) -> dict[str, object]:
    assert value is not None, f"{label} report was not written"
    return value


def _task_map(report: dict[str, object]) -> dict[str, str]:
    raw = report.get("tasks")
    assert isinstance(raw, dict)
    tasks = cast(dict[str, object], raw)
    return {key: cast(str, value) for key, value in tasks.items()}


@pytest.mark.asyncio
async def test_p701_normal_success_correlates_ids_and_cleans_up(
    phase7_site: Callable[..., AbstractContextManager[Phase6Site]],
    tmp_path: Path,
) -> None:
    report_path = tmp_path / "p701-normal.json"
    with phase7_site() as site:
        site.run_browser_spec("e2e-real/full-flow.spec.ts", report_path)

    observations = RunObservations.from_reports(
        resource_report=_require_report(site.resource_report, "resource manager"),
        device_report=_require_report(site.device_report, "device manager"),
    )
    report = _read_json(report_path)
    task_id = cast(str, report["task_id"])
    wrong_frame_task_id = cast(str, report["wrong_frame_task_id"])

    command = observations.assert_single_enqueue(task_id=task_id, device_id="UAV-001")
    assert command.status == "SUCCEEDED"
    assert command.stop_confirmed is True
    observations.assert_claim_lifecycle(
        task_id=task_id,
        device_id="UAV-001",
        expected_claim_ids=(command.claim_id,),
    )
    observations.assert_no_enqueue(wrong_frame_task_id)
    observations.assert_no_resource_events(wrong_frame_task_id)
    observations.assert_clean_teardown()


@pytest.mark.asyncio
async def test_p701_cancel_and_conflict_baseline_counts_one_one_zero(
    phase7_site: Callable[..., AbstractContextManager[Phase6Site]],
    tmp_path: Path,
) -> None:
    report_path = tmp_path / "p701-cancel-conflict.json"
    with phase7_site() as site:
        site.run_browser_spec("e2e-real/cancel-conflict.spec.ts", report_path)

    observations = RunObservations.from_reports(
        resource_report=_require_report(site.resource_report, "resource manager"),
        device_report=_require_report(site.device_report, "device manager"),
    )
    tasks = _task_map(_read_json(report_path))
    cancelled_task = tasks["a"]
    conflict_task = tasks["b"]
    recovered_task = tasks["c"]
    natural_task = tasks["d"]

    cancelled = observations.assert_single_enqueue(task_id=cancelled_task, device_id="UAV-001")
    assert cancelled.status == "CANCELED"
    assert cancelled.stop_confirmed is True
    observations.assert_stop_request(task_id=cancelled_task, goal_id=cancelled.goal_id)
    observations.assert_claim_lifecycle(
        task_id=cancelled_task,
        device_id="UAV-001",
        expected_claim_ids=(cancelled.claim_id,),
    )

    observations.assert_no_enqueue(conflict_task)
    observations.assert_conflict(task_id=conflict_task, device_id="UAV-001")

    for task_id in (recovered_task, natural_task):
        command = observations.assert_single_enqueue(task_id=task_id, device_id="UAV-001")
        assert command.status == "SUCCEEDED"
        assert command.stop_confirmed is True
        observations.assert_claim_lifecycle(
            task_id=task_id,
            device_id="UAV-001",
            expected_claim_ids=(command.claim_id,),
        )
    assert len(observations.enqueues) == 3
    observations.assert_clean_teardown()
