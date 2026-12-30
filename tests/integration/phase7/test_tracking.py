"""P7-02 A7-01 through A7-03 tracking, expiry, and result-wait regressions."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx
import pytest

from tests.integration.phase7.observations import RunObservations, TaskControlObservations
from tests.integration.phase7.resource_probe import probe_resource_claim
from tests.integration.phase7.site_driver import CLAIM_CLOSED as _CLAIM_CLOSED
from tests.integration.phase7.site_driver import CLAIM_GRANTED as _CLAIM_GRANTED
from tests.integration.phase7.site_driver import SUMMARY_FREE as _SUMMARY_FREE
from tests.integration.phase7.site_driver import SUMMARY_OCCUPIED as _SUMMARY_OCCUPIED
from tests.integration.phase7.site_driver import SiteFactory
from tests.integration.phase7.site_driver import advance_device as _advance_device
from tests.integration.phase7.site_driver import advance_task_clock as _advance_task_clock
from tests.integration.phase7.site_driver import enqueue_count as _enqueue_count
from tests.integration.phase7.site_driver import mapping as _mapping
from tests.integration.phase7.site_driver import move_payload as _move_payload
from tests.integration.phase7.site_driver import read_json as _read_json
from tests.integration.phase7.site_driver import require_report as _require_report
from tests.integration.phase7.site_driver import response_object as _response_object
from tests.integration.phase7.site_driver import start_task as _start_task
from tests.integration.phase7.site_driver import submit_payload as _submit_payload
from tests.integration.phase7.site_driver import task_id as _task_id
from tests.integration.phase7.site_driver import task_summary as _task_summary
from tests.integration.phase7.site_driver import wait_file as _wait_file
from tests.integration.phase7.site_driver import wait_resource as _wait_resource
from tests.integration.phase7.site_driver import wait_task_not_found as _wait_task_not_found
from tests.integration.phase7.site_driver import wait_task_status as _wait_task_status
from tests.integration.phase7.site_driver import wake_device as _wake_device
from tests.integration.phase7.site_driver import write_signal as _write_signal
from tests.support.task_control_scenarios import (
    TAG_CANCEL_DENIED_ACTIVE,
    TAG_CANCEL_REPLY_UNKNOWN,
    TAG_LATE_CANCEL_REPLY,
    TAG_RESULT_TIMEOUT_RUNNING,
    TAG_SUBMIT_UNKNOWN,
    speed_for_tag,
)

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_a7_01_http_truncation_and_root_acceptance_loss(
    phase7_site: SiteFactory,
    tmp_path: Path,
) -> None:
    browser_report_path = tmp_path / "a7-01-fault-normal.json"
    with phase7_site(task_control_worker=True, device_faults=True) as site:
        site.run_browser_spec("e2e-real/fault-normal.spec.ts", browser_report_path)
        browser_report = _read_json(browser_report_path)
        truncated = _mapping(browser_report["truncated_http"], label="truncated_http")
        truncated_task = cast(str, truncated["task_id"])
        assert truncated["post_attempts"] == 1
        assert truncated["upstream_status"] == 202
        assert truncated["conflict_status"] == 409

        async with httpx.AsyncClient(base_url=site.gateway_url, timeout=10.0) as client:
            count_before = _enqueue_count(site)
            request_id = str(uuid4())
            payload = _move_payload(
                request_id=request_id,
                speed_mps=speed_for_tag(TAG_SUBMIT_UNKNOWN),
                frame_id="map1",
                x=20.0,
                y=20.0,
            )
            pending = await _submit_payload(client, payload)
            accepted_task = _task_id(pending)
            enqueued_path = site.control_dir / f"enqueued-{accepted_task}.json"
            await _wait_file(enqueued_path)
            assert _enqueue_count(site) == count_before + 1

            unknown = await _wait_task_status(
                client,
                accepted_task,
                status="UNKNOWN",
                reason="SUBMISSION_UNKNOWN",
            )
            assert "finished_at" not in _task_summary(unknown)

            replay = await client.post("/api/v1/tasks", json=payload)
            assert replay.status_code == 202, replay.text
            assert _task_id(_response_object(replay)) == accepted_task
            assert _enqueue_count(site) == count_before + 1

            conflict = await client.post(
                "/api/v1/tasks",
                json=_move_payload(
                    request_id=request_id,
                    speed_mps=1.0,
                    frame_id="map1",
                    x=21.0,
                    y=20.0,
                ),
            )
            assert conflict.status_code == 409, conflict.text
            assert _response_object(conflict)["code"] == "REQUEST_CONFLICT"
            assert _enqueue_count(site) == count_before + 1

            await _wait_resource(
                client,
                "UAV-001",
                status="OCCUPIED",
                owner_task_id=accepted_task,
                ref_count=1,
            )
            await _start_task(site, accepted_task)
            await _advance_device(site, 96.0)
            await _wait_file(site.control_dir / f"finished-{accepted_task}.json")
            await _wait_resource(client, "UAV-001", status="FREE")
            still_unknown = await _wait_task_status(
                client,
                accepted_task,
                status="UNKNOWN",
                reason="SUBMISSION_UNKNOWN",
            )
            assert "finished_at" not in _task_summary(still_unknown)

    observations = RunObservations.from_reports(
        resource_report=_require_report(site.resource_report, "resource manager"),
        device_report=_require_report(site.device_report, "device manager"),
    )
    task_control = TaskControlObservations.from_report(
        _require_report(site.task_control_report, "task control")
    )
    truncated_command = observations.assert_single_enqueue(
        task_id=truncated_task,
        device_id="UAV-001",
    )
    observations.assert_claim_lifecycle(
        task_id=truncated_task,
        device_id="UAV-001",
        expected_claim_ids=(truncated_command.claim_id,),
    )
    accepted_command = observations.assert_single_enqueue(
        task_id=accepted_task,
        device_id="UAV-001",
    )
    assert accepted_command.status == "SUCCEEDED"
    observations.assert_claim_lifecycle(
        task_id=accepted_task,
        device_id="UAV-001",
        expected_claim_ids=(accepted_command.claim_id,),
    )
    assert task_control.send_calls[truncated_task] == 1
    assert task_control.send_calls[accepted_task] == 1
    assert accepted_task not in task_control.result_calls
    assert accepted_task not in task_control.cancel_calls
    task_control.assert_stopped()
    observations.assert_clean_teardown()


@pytest.mark.asyncio
async def test_a7_02_task_record_expiry_keeps_claim_until_device_finishes(
    phase7_site: SiteFactory,
) -> None:
    with phase7_site(
        task_control_worker=True,
        task_control_result_timeout_s=5.0,
    ) as site:
        async with httpx.AsyncClient(base_url=site.gateway_url, timeout=10.0) as client:
            request_a = str(uuid4())
            task_a = _task_id(
                await _submit_payload(
                    client,
                    _move_payload(
                        request_id=request_a,
                        speed_mps=speed_for_tag(TAG_SUBMIT_UNKNOWN),
                    ),
                )
            )
            enqueued_a = site.control_dir / f"enqueued-{task_a}.json"
            await _wait_file(enqueued_a)
            marker_a = _read_json(enqueued_a)
            claim_a = cast(str, marker_a["claim_id"])
            await _wait_task_status(
                client,
                task_a,
                status="UNKNOWN",
                reason="SUBMISSION_UNKNOWN",
            )
            await _start_task(site, task_a)
            await _wait_resource(
                client,
                "UAV-001",
                status="OCCUPIED",
                owner_task_id=task_a,
                ref_count=1,
            )
            before_expiry = await probe_resource_claim(
                endpoint=site.endpoint,
                device_id="UAV-001",
                task_id=task_a,
                claim_id=claim_a,
            )
            assert before_expiry.summary_status == _SUMMARY_OCCUPIED
            assert before_expiry.owner_task_id == task_a
            assert before_expiry.ref_count == 1
            assert before_expiry.claim_status == _CLAIM_GRANTED

            await _advance_task_clock(site, sequence=1, value=1004.9)
            before_response = await client.get(f"/api/v1/tasks/{task_a}")
            assert before_response.status_code == 200
            assert _task_summary(_response_object(before_response))["status"] == "UNKNOWN"

            await _advance_task_clock(site, sequence=2, value=1005.0)
            await _wait_task_not_found(client, task_a)
            await _advance_task_clock(site, sequence=3, value=1005.1)
            await _wait_task_not_found(client, task_a)

            after_expiry = await probe_resource_claim(
                endpoint=site.endpoint,
                device_id="UAV-001",
                task_id=task_a,
                claim_id=claim_a,
            )
            assert after_expiry.summary_status == _SUMMARY_OCCUPIED
            assert after_expiry.owner_task_id == task_a
            assert after_expiry.ref_count == 1
            assert after_expiry.claim_status == _CLAIM_GRANTED

            task_b = _task_id(
                await _submit_payload(
                    client,
                    _move_payload(request_id=str(uuid4()), speed_mps=1.0),
                )
            )
            await _wait_task_status(client, task_b, status="FAILED", reason="DEVICE_BUSY")
            assert not (site.control_dir / f"enqueued-{task_b}.json").exists()
            blocked = await probe_resource_claim(
                endpoint=site.endpoint,
                device_id="UAV-001",
                task_id=task_a,
                claim_id=claim_a,
            )
            assert blocked.summary_status == _SUMMARY_OCCUPIED
            assert blocked.claim_status == _CLAIM_GRANTED

            await _advance_device(site, 211.0)
            await _wait_file(site.control_dir / f"finished-{task_a}.json")
            await _wait_resource(client, "UAV-001", status="FREE")
            released = await probe_resource_claim(
                endpoint=site.endpoint,
                device_id="UAV-001",
                task_id=task_a,
                claim_id=claim_a,
            )
            assert released.summary_status == _SUMMARY_FREE
            assert released.claim_status == _CLAIM_CLOSED

            task_c = _task_id(
                await _submit_payload(
                    client,
                    _move_payload(
                        request_id=str(uuid4()),
                        speed_mps=1.0,
                        y=60.0,
                    ),
                )
            )
            await _wait_file(site.control_dir / f"enqueued-{task_c}.json")
            await _start_task(site, task_c)
            await _advance_device(site, 32.0)
            await _wait_file(site.control_dir / f"finished-{task_c}.json")
            await _wait_task_status(client, task_c, status="SUCCEEDED")
            await _wait_resource(client, "UAV-001", status="FREE")

    observations = RunObservations.from_reports(
        resource_report=_require_report(site.resource_report, "resource manager"),
        device_report=_require_report(site.device_report, "device manager"),
    )
    task_control = TaskControlObservations.from_report(
        _require_report(site.task_control_report, "task control")
    )
    command_a = observations.assert_single_enqueue(task_id=task_a, device_id="UAV-001")
    assert command_a.status == "SUCCEEDED"
    observations.assert_claim_lifecycle(
        task_id=task_a,
        device_id="UAV-001",
        expected_claim_ids=(command_a.claim_id,),
    )
    observations.assert_no_enqueue(task_b)
    observations.assert_conflict(task_id=task_b, device_id="UAV-001")
    command_c = observations.assert_single_enqueue(task_id=task_c, device_id="UAV-001")
    assert command_c.status == "SUCCEEDED"
    observations.assert_claim_lifecycle(
        task_id=task_c,
        device_id="UAV-001",
        expected_claim_ids=(command_c.claim_id,),
    )
    assert len(observations.enqueues) == 2
    assert task_control.send_calls[task_a] == 1
    assert task_control.send_calls[task_b] == 1
    assert task_control.send_calls[task_c] == 1
    task_control.assert_stopped()
    observations.assert_clean_teardown()


@pytest.mark.asyncio
async def test_a7_03_result_wait_ordinary_reads_refresh_and_cancel_order(
    phase7_site: SiteFactory,
) -> None:
    with phase7_site(task_control_worker=True) as site:
        async with httpx.AsyncClient(base_url=site.gateway_url, timeout=10.0) as client:
            timeout_task = _task_id(
                await _submit_payload(
                    client,
                    _move_payload(
                        request_id=str(uuid4()),
                        speed_mps=speed_for_tag(TAG_RESULT_TIMEOUT_RUNNING),
                    ),
                )
            )
            await _wait_file(site.control_dir / f"enqueued-{timeout_task}.json")
            await _start_task(site, timeout_task)
            await _wait_file(site.control_dir / f"result-call-{timeout_task}-1.json")
            await _wait_task_status(
                client,
                timeout_task,
                status="RUNNING",
                reason="RESULT_TIMEOUT",
            )

            assert (await client.get(f"/api/v1/tasks/{timeout_task}")).status_code == 200
            assert (await client.get("/api/v1/tasks")).status_code == 200
            assert (await client.get("/api/v1/devices/UAV-001")).status_code == 200
            assert not (site.control_dir / f"result-call-{timeout_task}-2.json").exists()

            refresh_responses = await asyncio.gather(
                client.post(f"/api/v1/tasks/{timeout_task}/refresh-result"),
                client.post(f"/api/v1/tasks/{timeout_task}/refresh-result"),
            )
            assert [response.status_code for response in refresh_responses] == [200, 200]
            assert all(
                _task_summary(_response_object(response))["status"] == "RUNNING"
                for response in refresh_responses
            )
            await _wait_file(site.control_dir / f"result-call-{timeout_task}-2.json")
            assert not (site.control_dir / f"result-call-{timeout_task}-3.json").exists()
            await _advance_device(site, 167.0)
            await _wait_file(site.control_dir / f"finished-{timeout_task}.json")
            await _wait_task_status(client, timeout_task, status="SUCCEEDED")
            await _wait_resource(client, "UAV-001", status="FREE")

            late_cancel_task = _task_id(
                await _submit_payload(
                    client,
                    _move_payload(
                        request_id=str(uuid4()),
                        speed_mps=speed_for_tag(TAG_LATE_CANCEL_REPLY),
                        y=60.0,
                    ),
                )
            )
            await _wait_file(site.control_dir / f"enqueued-{late_cancel_task}.json")
            await _start_task(site, late_cancel_task)
            await _wait_task_status(client, late_cancel_task, status="RUNNING")
            await _wait_file(site.control_dir / f"result-call-{late_cancel_task}-1.json")

            cancel_response = await client.post(f"/api/v1/tasks/{late_cancel_task}/cancel")
            assert cancel_response.status_code == 200, cancel_response.text
            assert _task_summary(_response_object(cancel_response))["status"] == "CANCELING"
            await _wait_file(site.control_dir / "reach-tc-before-cancel-send-11.json")
            pending_refresh = await client.post(f"/api/v1/tasks/{late_cancel_task}/refresh-result")
            assert pending_refresh.status_code == 200
            assert _task_summary(_response_object(pending_refresh))["status"] == "CANCELING"
            assert not (site.control_dir / f"result-call-{late_cancel_task}-2.json").exists()
            _write_signal(site.control_dir, "release-tc-before-cancel-send-11.json")
            await _wait_file(site.control_dir / "reach-tc-cancel-reply-11.json")
            await _wait_file(site.control_dir / f"stop-requested-{late_cancel_task}.json")
            _write_signal(
                site.control_dir,
                f"release-stop-{late_cancel_task}.json",
                {"task_id": late_cancel_task},
            )
            await _wake_device(site)
            await _wait_file(site.control_dir / f"finished-{late_cancel_task}.json")
            await _wait_task_status(client, late_cancel_task, status="CANCELED")
            await _wait_resource(client, "UAV-001", status="FREE")

            unknown_cancel_task = _task_id(
                await _submit_payload(
                    client,
                    _move_payload(
                        request_id=str(uuid4()),
                        speed_mps=speed_for_tag(TAG_CANCEL_REPLY_UNKNOWN),
                        y=60.0,
                    ),
                )
            )
            await _wait_file(site.control_dir / f"enqueued-{unknown_cancel_task}.json")
            await _start_task(site, unknown_cancel_task)
            await _wait_task_status(client, unknown_cancel_task, status="RUNNING")
            cancel_unknown = await client.post(f"/api/v1/tasks/{unknown_cancel_task}/cancel")
            assert cancel_unknown.status_code == 200, cancel_unknown.text
            assert _task_summary(_response_object(cancel_unknown))["status"] == "CANCELING"
            await _wait_file(site.control_dir / "reach-tc-cancel-reply-unknown-19.json")
            await _wait_file(site.control_dir / f"stop-requested-{unknown_cancel_task}.json")
            after_unknown_reply = await client.get(f"/api/v1/tasks/{unknown_cancel_task}")
            assert after_unknown_reply.status_code == 200
            assert _task_summary(_response_object(after_unknown_reply))["status"] == "CANCELING"
            _write_signal(
                site.control_dir,
                f"release-stop-{unknown_cancel_task}.json",
                {"task_id": unknown_cancel_task},
            )
            await _wake_device(site)
            await _wait_file(site.control_dir / f"finished-{unknown_cancel_task}.json")
            await _wait_task_status(client, unknown_cancel_task, status="CANCELED")
            await _wait_resource(client, "UAV-001", status="FREE")

            denied_task = _task_id(
                await _submit_payload(
                    client,
                    _move_payload(
                        request_id=str(uuid4()),
                        speed_mps=speed_for_tag(TAG_CANCEL_DENIED_ACTIVE),
                        y=60.0,
                    ),
                )
            )
            await _wait_file(site.control_dir / f"enqueued-{denied_task}.json")
            await _start_task(site, denied_task)
            await _wait_task_status(client, denied_task, status="RUNNING")
            denied_reply = await client.post(f"/api/v1/tasks/{denied_task}/cancel")
            assert denied_reply.status_code == 200, denied_reply.text
            await _wait_file(site.control_dir / "reach-tc-cancel-denied-18.json")
            await _wait_task_status(client, denied_task, status="RUNNING")
            accepted_reply = await client.post(f"/api/v1/tasks/{denied_task}/cancel")
            assert accepted_reply.status_code == 200, accepted_reply.text
            assert _task_summary(_response_object(accepted_reply))["status"] == "CANCELING"
            await _wait_file(site.control_dir / f"stop-requested-{denied_task}.json")
            _write_signal(
                site.control_dir,
                f"release-stop-{denied_task}.json",
                {"task_id": denied_task},
            )
            await _wake_device(site)
            await _wait_file(site.control_dir / f"finished-{denied_task}.json")
            await _wait_task_status(client, denied_task, status="CANCELED")
            await _wait_resource(client, "UAV-001", status="FREE")

    observations = RunObservations.from_reports(
        resource_report=_require_report(site.resource_report, "resource manager"),
        device_report=_require_report(site.device_report, "device manager"),
    )
    task_control = TaskControlObservations.from_report(
        _require_report(site.task_control_report, "task control")
    )
    timeout_command = observations.assert_single_enqueue(
        task_id=timeout_task,
        device_id="UAV-001",
    )
    assert timeout_command.status == "SUCCEEDED"
    observations.assert_claim_lifecycle(
        task_id=timeout_task,
        device_id="UAV-001",
        expected_claim_ids=(timeout_command.claim_id,),
    )
    for task_id, expected_status in (
        (late_cancel_task, "CANCELED"),
        (unknown_cancel_task, "CANCELED"),
        (denied_task, "CANCELED"),
    ):
        command = observations.assert_single_enqueue(
            task_id=task_id,
            device_id="UAV-001",
        )
        assert command.status == expected_status
        assert command.stop_confirmed is True
        observations.assert_stop_request(task_id=task_id, goal_id=command.goal_id)
        observations.assert_claim_lifecycle(
            task_id=task_id,
            device_id="UAV-001",
            expected_claim_ids=(command.claim_id,),
        )

    for task_id in (
        timeout_task,
        late_cancel_task,
        unknown_cancel_task,
        denied_task,
    ):
        assert task_control.send_calls[task_id] == 1
    assert task_control.result_calls[timeout_task] == 2
    assert task_control.result_calls.get(late_cancel_task) == 1
    assert task_control.result_calls.get(unknown_cancel_task) == 1
    assert task_control.result_calls.get(denied_task) == 1
    assert task_control.cancel_calls.get(timeout_task, 0) == 0
    assert task_control.cancel_calls.get(late_cancel_task) == 1
    assert task_control.cancel_calls.get(unknown_cancel_task) == 1
    assert task_control.cancel_calls.get(denied_task) == 2
    task_control.assert_stopped()
    observations.assert_clean_teardown()


@pytest.mark.asyncio
async def test_a7_03_expired_sdk_result_becomes_unknown_without_rebuild(
    phase7_site: SiteFactory,
) -> None:
    with phase7_site(
        task_control_worker=True,
        action_clock=True,
        action_result_timeout_s=5.0,
    ) as site:
        async with httpx.AsyncClient(base_url=site.gateway_url, timeout=10.0) as client:
            task_id = _task_id(
                await _submit_payload(
                    client,
                    _move_payload(
                        request_id=str(uuid4()),
                        speed_mps=speed_for_tag(TAG_RESULT_TIMEOUT_RUNNING),
                    ),
                )
            )
            await _wait_file(site.control_dir / f"enqueued-{task_id}.json")
            await _start_task(site, task_id)
            await _wait_file(site.control_dir / f"result-call-{task_id}-1.json")
            await _wait_file(site.control_dir / "reach-tc-result-timeout-1-9.json")
            await _wait_task_status(
                client,
                task_id,
                status="RUNNING",
                reason="RESULT_TIMEOUT",
            )

            assert (await client.get(f"/api/v1/tasks/{task_id}")).status_code == 200
            assert (await client.get("/api/v1/tasks")).status_code == 200
            assert not (site.control_dir / f"result-call-{task_id}-2.json").exists()

            await _advance_device(site, 167.0)
            await _wait_file(site.control_dir / f"finished-{task_id}.json")
            await _wait_resource(client, "UAV-001", status="FREE")
            running = await _wait_task_status(
                client,
                task_id,
                status="RUNNING",
                reason="RESULT_TIMEOUT",
            )
            assert _task_summary(running)["status"] == "RUNNING"

            await _advance_device(site, 6.0)
            refresh = await client.post(f"/api/v1/tasks/{task_id}/refresh-result")
            assert refresh.status_code == 200, refresh.text
            unknown = await _wait_task_status(
                client,
                task_id,
                status="UNKNOWN",
                reason="RESULT_UNAVAILABLE",
            )
            assert "finished_at" not in _task_summary(unknown)
            assert (await client.get(f"/api/v1/tasks/{task_id}")).status_code == 200
            assert (await client.get("/api/v1/tasks")).status_code == 200
            assert not (site.control_dir / f"result-call-{task_id}-3.json").exists()

    observations = RunObservations.from_reports(
        resource_report=_require_report(site.resource_report, "resource manager"),
        device_report=_require_report(site.device_report, "device manager"),
    )
    task_control = TaskControlObservations.from_report(
        _require_report(site.task_control_report, "task control")
    )
    command = observations.assert_single_enqueue(task_id=task_id, device_id="UAV-001")
    assert command.status == "SUCCEEDED"
    observations.assert_claim_lifecycle(
        task_id=task_id,
        device_id="UAV-001",
        expected_claim_ids=(command.claim_id,),
    )
    assert task_control.send_calls[task_id] == 1
    assert task_control.result_calls[task_id] == 2
    assert task_control.cancel_calls.get(task_id, 0) == 0
    task_control.assert_stopped()
    observations.assert_clean_teardown()
