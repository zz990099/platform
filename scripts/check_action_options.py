#!/usr/bin/env python3
"""Reject incompatible changes to the public Action MethodOptions extension."""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

from google.protobuf import descriptor_pb2

from command_platform_sdk.platform.contract.v1 import options_pb2

ACTION_EXTENSION_PACKAGE = "platform.contract.v1"
ACTION_EXTENSION_NAME = "action"
METHOD_OPTIONS_EXTENDEE = ".google.protobuf.MethodOptions"


@dataclass(frozen=True)
class ActionOption:
    """Action option state for one baseline or current service method."""

    present: bool
    feedback_type: str


@dataclass(frozen=True)
class DescriptorContents:
    """Action-related data extracted from one FileDescriptorSet."""

    methods: dict[str, ActionOption]
    extension_number: int | None
    extension_type_name: str | None


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--current", type=Path, required=True)
    return parser.parse_args()


def normalize_type_name(raw_name: str) -> str:
    """Normalize a leading-dot full name for compatibility comparison."""
    return raw_name[1:] if raw_name.startswith(".") else raw_name


def load_descriptor_contents(path: Path) -> DescriptorContents:
    """Read Action methods and extension identity from one descriptor set."""
    descriptor_set = descriptor_pb2.FileDescriptorSet.FromString(path.read_bytes())
    extension_number: int | None = None
    extension_type_name: str | None = None
    methods: dict[str, ActionOption] = {}

    for file_proto in descriptor_set.file:
        if file_proto.package == ACTION_EXTENSION_PACKAGE:
            for extension in file_proto.extension:
                if (
                    extension.name == ACTION_EXTENSION_NAME
                    and extension.extendee == METHOD_OPTIONS_EXTENDEE
                ):
                    extension_number = extension.number
                    extension_type_name = normalize_type_name(extension.type_name)

        prefix = f"{file_proto.package}." if file_proto.package else ""
        for service in file_proto.service:
            for method in service.method:
                key = f"{prefix}{service.name}.{method.name}"
                has_action = method.options.HasExtension(
                    options_pb2.action  # pyright: ignore[reportArgumentType]
                )
                feedback_type = ""
                if has_action:
                    action_options: object = method.options.Extensions[  # pyright: ignore[reportArgumentType, reportUnknownVariableType]
                        options_pb2.action  # pyright: ignore[reportArgumentType]
                    ]
                    if not isinstance(action_options, options_pb2.ActionMethodOptions):
                        raise ValueError(f"{key}: Action option payload has an unexpected type")
                    feedback_type = action_options.feedback_type
                methods[key] = ActionOption(
                    present=has_action,
                    feedback_type=feedback_type,
                )

    return DescriptorContents(
        methods=methods,
        extension_number=extension_number,
        extension_type_name=extension_type_name,
    )


def compare_contents(baseline: DescriptorContents, current: DescriptorContents) -> list[str]:
    """Return compatibility violations between baseline and current descriptors."""
    errors: list[str] = []
    if baseline.extension_number is not None and (
        current.extension_number != baseline.extension_number
        or current.extension_type_name != baseline.extension_type_name
    ):
        errors.append(
            "platform.contract.v1.action extension identity changed: "
            f"{baseline.extension_number}/{baseline.extension_type_name} -> "
            f"{current.extension_number}/{current.extension_type_name}"
        )

    for method_key, baseline_option in baseline.methods.items():
        current_option = current.methods.get(method_key)
        if current_option is None:
            if baseline_option.present:
                errors.append(f"{method_key}: Action method was removed")
            continue
        if baseline_option.present and not current_option.present:
            errors.append(f"{method_key}: Action option was removed")
            continue
        if not baseline_option.present and current_option.present:
            errors.append(f"{method_key}: Action option was added to an existing method")
            continue
        if baseline_option.present and current_option.present:
            baseline_feedback = normalize_type_name(baseline_option.feedback_type)
            current_feedback = normalize_type_name(current_option.feedback_type)
            if baseline_feedback != current_feedback:
                errors.append(
                    f"{method_key}: feedback_type changed from "
                    f"{baseline_option.feedback_type!r} to {current_option.feedback_type!r}"
                )
    return errors


def main() -> int:
    """Run the custom option compatibility check."""
    args = parse_args()
    try:
        baseline = load_descriptor_contents(args.baseline)
        current = load_descriptor_contents(args.current)
    except OSError as exc:
        print(f"Action option compatibility check failed: {exc}", file=sys.stderr)
        return 1

    errors = compare_contents(baseline, current)
    if errors:
        print("Action option compatibility check failed:", file=sys.stderr)
        for error in errors:
            print(f" - {error}", file=sys.stderr)
        return 1
    action_method_count = sum(
        1 for baseline_option in baseline.methods.values() if baseline_option.present
    )
    print(
        "Action option compatibility check passed: "
        f"{action_method_count} existing Action methods unchanged."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
