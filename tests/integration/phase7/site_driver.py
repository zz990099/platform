"""Shared HTTP and test-control helpers for Phase 7 three-device sites."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx

from command_platform.resources.v1 import resource_pb2
from tests.integration.phase7.observations import write_json_atomic
from tests.support.phase6_site import Phase6Site
from tests.support.task_control_scenarios import FILE_CLOCK_REQUEST

type SiteFactory = Callable[..., AbstractContextManager[Phase6Site]]

SUMMARY_FREE = int(resource_pb2.GetResponse.STATUS_FREE)
SUMMARY_OCCUPIED = int(resource_pb2.GetResponse.STATUS_OCCUPIED)
CLAIM_GRANTED = int(resource_pb2.GetResponse.STATUS_GRANTED)
CLAIM_CLOSED = int(resource_pb2.GetResponse.STATUS_CLOSED)


def read_json(path: Path) -> dict[str, object]:
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return cast(dict[str, object], raw)


def mapping(value: object, *, label: str) -> dict[str, object]:
    assert isinstance(value, dict), f"{label} must be a JSON object"
    return cast(dict[str, object], value)


def require_report(value: dict[str, object] | None, label: str) -> dict[str, object]:
    assert value is not None, f"{label} report was not written"
    return value


def response_object(response: httpx.Response) -> dict[str, object]:
    raw: object = response.json()
    assert isinstance(raw, dict), response.text
    return cast(dict[str, object], raw)


def task_summary(task_info: Mapping[str, object]) -> Mapping[str, object]:
    return mapping(task_info.get("summary"), label="task summary")


def task_id(task_info: Mapping[str, object]) -> str:
    return cast(str, task_summary(task_info)["task_id"])


def move_payload(
    *,
    request_id: str,
    speed_mps: float,
    device_id: str = "UAV-001",
    frame_id: str = "map2",
    x: float = 20.0,
    y: float = 35.0,
) -> dict[str, object]:
    return {
        "request_id": request_id,
        "task_type": "move_to",
        "params": {
            "device_id": device_id,
            "target": {"local": {"frame_id": frame_id, "x": x, "y": y, "z": 0.0}},
            "speed_mps": speed_mps,
        },
    }


async def wait_file(path: Path, *, timeout: float = 15.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not path.is_file():
        if loop.time() >= deadline:
            raise TimeoutError(f"timed out waiting for {path.name}")
        await asyncio.sleep(0.01)


def write_signal(
    control_dir: Path,
    name: str,
    payload: Mapping[str, object] | None = None,
) -> None:
    write_json_atomic(control_dir / name, {} if payload is None else payload)


async def submit_payload(
    client: httpx.AsyncClient,
    payload: Mapping[str, object],
) -> dict[str, object]:
    response = await client.post("/api/v1/tasks", json=dict(payload))
    assert response.status_code == 202, response.text
    return response_object(response)


async def wait_task_status(
    client: httpx.AsyncClient,
    task_id: str,
    *,
    status: str,
    reason: str | None = None,
    timeout: float = 15.0,
) -> dict[str, object]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last: tuple[int, object] | None = None
    while True:
        response = await client.get(f"/api/v1/tasks/{task_id}")
        last = (response.status_code, response.text)
        if response.status_code == 200:
            task_info = response_object(response)
            summary = task_summary(task_info)
            if summary.get("status") == status and (
                reason is None or summary.get("reason") == reason
            ):
                return task_info
        if loop.time() >= deadline:
            raise AssertionError(f"task {task_id} did not reach {status}/{reason}; last={last!r}")
        await asyncio.sleep(0.02)


async def wait_task_not_found(
    client: httpx.AsyncClient,
    task_id: str,
    *,
    timeout: float = 10.0,
) -> dict[str, object]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last: tuple[int, object] | None = None
    while True:
        response = await client.get(f"/api/v1/tasks/{task_id}")
        last = (response.status_code, response.text)
        if response.status_code == 404:
            body = response_object(response)
            assert body.get("code") == "TASK_NOT_FOUND"
            return body
        if loop.time() >= deadline:
            raise AssertionError(f"task {task_id} was not removed; last={last!r}")
        await asyncio.sleep(0.02)


async def wait_resource(
    client: httpx.AsyncClient,
    device_id: str,
    *,
    status: str,
    owner_task_id: str | None = None,
    ref_count: int | None = None,
    timeout: float = 10.0,
) -> dict[str, object]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last: dict[str, object] | None = None
    while True:
        response = await client.get(f"/api/v1/devices/{device_id}")
        if response.status_code == 200:
            resource = mapping(
                response_object(response).get("resource"),
                label="device resource",
            )
            last = resource
            if (
                resource.get("status") == status
                and (owner_task_id is None or resource.get("owner_task_id") == owner_task_id)
                and (ref_count is None or resource.get("ref_count") == ref_count)
            ):
                return resource
        if loop.time() >= deadline:
            raise AssertionError(
                f"device {device_id} resource did not reach {status}; last={last!r}"
            )
        await asyncio.sleep(0.02)


async def start_task(site: Phase6Site, task_id: str) -> None:
    write_signal(site.control_dir, f"start-{task_id}.json", {"task_id": task_id})
    await wait_file(site.control_dir / f"started-{task_id}.json")


async def device_command(
    site: Phase6Site,
    payload: Mapping[str, object],
) -> dict[str, object]:
    command_id = str(uuid4())
    write_json_atomic(site.control_dir / f"cmd-{command_id}.json", payload)
    ack_path = site.control_dir / f"ack-{command_id}.json"
    await wait_file(ack_path)
    return read_json(ack_path)


async def advance_device(site: Phase6Site, seconds: float) -> dict[str, object]:
    return await device_command(site, {"op": "advance", "seconds": seconds})


async def wake_device(site: Phase6Site) -> dict[str, object]:
    return await device_command(site, {"op": "wake"})


async def advance_task_clock(
    site: Phase6Site,
    *,
    sequence: int,
    value: float,
) -> None:
    write_json_atomic(
        site.control_dir / FILE_CLOCK_REQUEST,
        {"sequence": sequence, "value": value},
    )
    ack_path = site.control_dir / f"clock-ack-{sequence}.json"
    await wait_file(ack_path)
    ack = read_json(ack_path)
    assert ack["sequence"] == sequence
    assert isinstance(ack["value"], (int, float))
    assert not isinstance(ack["value"], bool)
    assert float(ack["value"]) >= value


def enqueue_count(site: Phase6Site) -> int:
    path = site.control_dir / "enqueue-count.json"
    if not path.is_file():
        return 0
    return cast(int, read_json(path)["count"])
