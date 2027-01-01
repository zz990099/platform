"""Real-process code-tree and XML-tree equivalence for the inspection example."""

from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

from tests.support.router import RouterEndpoint
from tests.support.stage2_inspection_process import run_inspection_process_acceptance

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[4]
DEFAULT_XML = (
    ROOT
    / "applications"
    / "inspection"
    / "server"
    / "src"
    / "inspection_server"
    / "inspection-tree.xml"
)
NESTED_XML = ROOT / "tests" / "fixtures" / "phase2" / "inspection_xml" / "nested_two_leg.xml"


def _mapping(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise AssertionError(f"{label} must be a JSON object")
    return cast(dict[str, object], value)


def _mappings(value: object, *, label: str) -> list[dict[str, object]]:
    if not isinstance(value, list):
        raise AssertionError(f"{label} must be a JSON array")
    return [_mapping(item, label=label) for item in cast(list[object], value)]


def _position(value: object, *, label: str) -> tuple[str, float, float, float]:
    position = _mapping(value, label=label)
    # Client feedback uses protobuf-JSON branch records; Mock commands flatten
    # the already-validated local target.
    if "branch" in position and position["branch"] != "local":
        raise AssertionError(f"{label} must be a local position")
    return (
        cast(str, position["frame_id"]),
        float(cast(float, position["x"])),
        float(cast(float, position["y"])),
        float(cast(float, position["z"])),
    )


def _feedback_trace(record: dict[str, object]) -> list[tuple[int, tuple[str, float, float, float]]]:
    trace: list[tuple[int, tuple[str, float, float, float]]] = []
    for index, feedback in enumerate(
        _mappings(record.get("feedback"), label="inspection feedback")
    ):
        observation = (
            cast(int, feedback["completed_legs"]),
            _position(feedback.get("active_target"), label=f"feedback[{index}] target"),
        )
        if not trace or trace[-1] != observation:
            trace.append(observation)
    return trace


def _business_record(
    record: dict[str, object],
    *,
    include_feedback: bool,
) -> dict[str, object]:
    normalized: dict[str, object] = {
        "status": record["status"],
        "reason": record["reason"],
        "stop_reason": record["stop_reason"],
        "result": record["result"],
    }
    if include_feedback:
        normalized["feedback_trace"] = _feedback_trace(record)
    return normalized


def _command_records(report: dict[str, object]) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for index, command in enumerate(
        _mappings(report.get("commands"), label="device manager commands")
    ):
        target = _position(command.get("target"), label=f"command[{index}] target")
        records.append(
            {
                "task_id": command["task_id"],
                "device_id": command["device_id"],
                "speed_mps": command["speed_mps"],
                "target": target,
                "status": command["status"],
                "reason": command["reason"],
                "stop_reason": command["stop_reason"],
            }
        )
    return records


def _without_speed(record: dict[str, object]) -> dict[str, object]:
    return {key: value for key, value in record.items() if key != "speed_mps"}


def _assert_clean_process(
    *,
    rm_report: dict[str, object],
    dm_report: dict[str, object],
    inspection_start: dict[str, object],
) -> None:
    assert rm_report["active"] == []
    assert dm_report["runtime_closed"] is True
    assert dm_report["node_closed"] is True
    assert dm_report["active_operations_before_close"] == {
        "UAV-001": 0,
        "UAV-002": 0,
    }
    assert inspection_start["action_uid"] == "inspection/execute"


def test_code_and_xml_inspection_trees_match_with_two_concurrent_xml_files(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
) -> None:
    """Same root contract, Mock calls, feedback, results, cancellation, and cleanup."""
    assert DEFAULT_XML.is_file()
    assert NESTED_XML.is_file()
    assert DEFAULT_XML.read_bytes() != NESTED_XML.read_bytes()
    code_tmp = tmp_path / "code"
    xml_tmp = tmp_path / "xml"
    code_tmp.mkdir()
    xml_tmp.mkdir()

    code = run_inspection_process_acceptance(
        endpoint=isolated_router.endpoint,
        tmp_path=code_tmp,
    )
    xml = run_inspection_process_acceptance(
        endpoint=isolated_router.endpoint,
        tmp_path=xml_tmp,
        server_args=("--xml", str(DEFAULT_XML)),
        client_args=(
            "--tree-a",
            str(DEFAULT_XML),
            "--tree-b",
            str(NESTED_XML),
        ),
    )

    code_rm, code_dm, code_start, code_client = code
    xml_rm, xml_dm, xml_start, xml_client = xml
    _assert_clean_process(
        rm_report=code_rm,
        dm_report=code_dm,
        inspection_start=code_start,
    )
    _assert_clean_process(
        rm_report=xml_rm,
        dm_report=xml_dm,
        inspection_start=xml_start,
    )
    code_commands = _command_records(code_dm)
    xml_commands = _command_records(xml_dm)
    code_b = [record for record in code_commands if record["task_id"] == "inspection-task-b"]
    xml_b = [record for record in xml_commands if record["task_id"] == "inspection-task-b"]
    assert [record["speed_mps"] for record in code_b] == [1.0, 1.0]
    assert [record["speed_mps"] for record in xml_b] == [1.25, 1.25]
    assert [_without_speed(record) for record in code_b] == [
        _without_speed(record) for record in xml_b
    ]
    assert [record for record in code_commands if record["task_id"] != "inspection-task-b"] == [
        record for record in xml_commands if record["task_id"] != "inspection-task-b"
    ]

    code_happy = _mapping(code_client["happy"], label="code happy")
    xml_happy = _mapping(xml_client["happy"], label="xml happy")
    assert _business_record(code_happy, include_feedback=True) == _business_record(
        xml_happy,
        include_feedback=True,
    )
    happy_trace = _feedback_trace(xml_happy)
    assert [stage for stage, _target in happy_trace] == [0, 1]
    assert happy_trace[0][1] == ("map2", 10.25, 5.0, 0.0)
    assert happy_trace[1][1] == ("map2", 10.5, 5.0, 0.0)

    code_concurrent = _mapping(code_client["concurrent"], label="code concurrent")
    xml_concurrent = _mapping(xml_client["concurrent"], label="xml concurrent")
    assert code_concurrent["steps"] == xml_concurrent["steps"]
    assert _business_record(
        _mapping(code_concurrent["a"], label="code concurrent A"),
        include_feedback=False,
    ) == _business_record(
        _mapping(xml_concurrent["a"], label="xml concurrent A"),
        include_feedback=False,
    )
    assert _business_record(
        _mapping(code_concurrent["b"], label="code concurrent B"),
        include_feedback=True,
    ) == _business_record(
        _mapping(xml_concurrent["b"], label="xml concurrent B"),
        include_feedback=True,
    )
    b_trace = _feedback_trace(_mapping(xml_concurrent["b"], label="xml concurrent B"))
    assert [stage for stage, _target in b_trace] == [0, 1]
    assert b_trace[0][1] == ("map1", 10.35, 10.0, 0.0)
    assert b_trace[1][1] == ("map1", 10.75, 10.0, 0.0)

    code_conflict = _mapping(code_client["conflict"], label="code conflict")
    xml_conflict = _mapping(xml_client["conflict"], label="xml conflict")
    assert code_conflict["steps"] == xml_conflict["steps"]
    assert _business_record(
        _mapping(code_conflict["conflict"], label="code conflict root"),
        include_feedback=False,
    ) == _business_record(
        _mapping(xml_conflict["conflict"], label="xml conflict root"),
        include_feedback=False,
    )
    assert _business_record(
        _mapping(code_conflict["atomic"], label="code atomic root"),
        include_feedback=False,
    ) == _business_record(
        _mapping(xml_conflict["atomic"], label="xml atomic root"),
        include_feedback=False,
    )

    task_order = [cast(str, record["task_id"]) for record in _command_records(xml_dm)]
    assert task_order == [
        "inspection-happy",
        "inspection-happy",
        "t1-inspection-a",
        "inspection-task-b",
        "inspection-task-b",
        "t1-inspection-atomic",
    ]
