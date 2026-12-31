"""Validation checks for the image-level A7-10 soak evidence."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.integration.phase8 import test_image_soak

pytestmark = pytest.mark.unit


def _baseline() -> dict[str, object]:
    return {
        "device_enqueues_total": 0,
        "mock_stops_succeeded": 0,
        "mock_stops_canceled": 0,
        "resource_acquire_granted": 0,
        "resource_acquire_busy": 0,
        "resource_release_released": 0,
        "task_submissions_registered": 0,
        "gateway_submit_returned": 0,
    }


def _final() -> dict[str, object]:
    return {
        "active_tasks": 0,
        "retained_tasks": 0,
        "occupied_resources": 0,
        "all_programs_running": True,
        "device_enqueues_total": 49,
        "mock_stops_succeeded": 37,
        "mock_stops_canceled": 12,
        "mock_stops_aborted": 0,
        "mock_stops_unconfirmed": 0,
        "mock_stops_unknown": 0,
        "resource_acquire_granted": 49,
        "resource_acquire_busy": 12,
        "resource_release_released": 49,
        "active_resources": 0,
        "active_claims": 0,
        "pending_claims": 0,
        "task_submissions_registered": 61,
        "gateway_submit_returned": 61,
        "gateway_query_failures": 0,
        "task_result_wait_failures": 0,
        "ws_active_connections": 0,
        "ws_sender_tasks": 0,
        "ws_queued_frames": 0,
        "ws_max_queue_depth": 4,
    }


def _observation() -> dict[str, object]:
    return {
        "active_tasks": 1,
        "occupied_resources": 1,
        "ws_active_connections": 2,
        "all_programs_running": True,
    }


def test_final_metrics_accept_exact_real_workload_and_reject_residue() -> None:
    baseline = _baseline()
    final = _final()
    summary = test_image_soak.validate_final_metrics(
        baseline=baseline,
        observation_samples=[_observation()],
        final=final,
    )
    assert summary["enqueue_count"] == 49
    assert summary["conflict_count"] == 12
    assert summary["ws_max_queue_depth"] == 4

    wrong_enqueue = {**final, "device_enqueues_total": 48}
    with pytest.raises(AssertionError):
        test_image_soak.validate_final_metrics(
            baseline=baseline,
            observation_samples=[_observation()],
            final=wrong_enqueue,
        )

    residual_queue = {**final, "ws_queued_frames": 1}
    with pytest.raises(AssertionError, match="ws_queued_frames"):
        test_image_soak.validate_final_metrics(
            baseline=baseline,
            observation_samples=[_observation()],
            final=residual_queue,
        )

    over_capacity = {**final, "ws_max_queue_depth": 129}
    with pytest.raises(AssertionError):
        test_image_soak.validate_final_metrics(
            baseline=baseline,
            observation_samples=[_observation()],
            final=over_capacity,
        )

    single_page = _observation()
    single_page["ws_active_connections"] = 1
    with pytest.raises(AssertionError):
        test_image_soak.validate_final_metrics(
            baseline=baseline,
            observation_samples=[single_page],
            final=final,
        )


def test_metric_sum_collects_all_label_series() -> None:
    metrics = "\n".join(
        [
            "# TYPE failures counter",
            'failures{operation="task_get"} 2',
            'failures{operation="task_list"} 3',
            'other{operation="task_get"} 100',
        ]
    )
    assert test_image_soak.metric_sum(metrics, "failures") == 5.0


def test_failure_summary_redacts_transport_config_marker(tmp_path: Path) -> None:
    path = tmp_path / "summary.md"
    test_image_soak.write_failure_summary(
        path,
        run_id="redaction-check",
        error=RuntimeError("connect_private_key and BEGIN PRIVATE KEY"),
    )
    rendered = path.read_text(encoding="utf-8")
    assert "connect_private_key" not in rendered
    assert "BEGIN PRIVATE KEY" not in rendered
    assert "[redacted]" in rendered
