"""Shared Phase 7 site factory over the existing P6-08 real-process harness."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

import pytest

from tests.integration.phase7.observations import collect_run_metadata, write_json_atomic
from tests.support.phase6_site import Phase6Site, start_phase6_site
from tests.support.router import RouterEndpoint


@pytest.fixture
def phase7_site(
    isolated_router: RouterEndpoint,
    tmp_path_factory: pytest.TempPathFactory,
    built_web: Path,
) -> Callable[..., AbstractContextManager[Phase6Site]]:
    """Return a factory that starts isolated three-device Phase 7 sites."""
    assert built_web.is_file()

    def start(
        *,
        task_control_worker: bool = False,
        task_control_max_tasks: int = 64,
        task_control_result_timeout_s: float = 60.0,
        device_faults: bool = False,
        action_clock: bool = False,
        action_result_timeout_s: float = 60.0,
        action_max_goals: int | None = None,
        gateway_metrics: bool = False,
        gateway_faults: bool = False,
        queue_capacity: int = 128,
        real_time: bool = False,
    ) -> AbstractContextManager[Phase6Site]:
        directory = tmp_path_factory.mktemp("phase7-site")
        write_json_atomic(
            directory / "run.json",
            collect_run_metadata(
                profile="three_device_browser",
                parameters={
                    "task_control_worker": task_control_worker,
                    "task_control_max_tasks": task_control_max_tasks,
                    "task_control_result_timeout_s": task_control_result_timeout_s,
                    "device_faults": device_faults,
                    "action_clock": action_clock,
                    "action_result_timeout_s": action_result_timeout_s,
                    "action_max_goals": action_max_goals,
                    "gateway_metrics": gateway_metrics,
                    "gateway_faults": gateway_faults,
                    "queue_capacity": queue_capacity,
                    "real_time": real_time,
                },
            ),
        )
        return start_phase6_site(
            endpoint=isolated_router.endpoint,
            tmp_path=directory,
            task_control_worker=task_control_worker,
            task_control_max_tasks=task_control_max_tasks,
            task_control_result_timeout_s=task_control_result_timeout_s,
            device_faults=device_faults,
            action_clock=action_clock,
            action_result_timeout_s=action_result_timeout_s,
            action_max_goals=action_max_goals,
            gateway_metrics=gateway_metrics,
            gateway_faults=gateway_faults,
            queue_capacity=queue_capacity,
            real_time=real_time,
        )

    return start
