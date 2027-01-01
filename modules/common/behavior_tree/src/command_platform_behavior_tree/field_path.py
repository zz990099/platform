"""Shared Protobuf single-field path reader for bindings and Blackboard views."""

from __future__ import annotations

from google.protobuf.message import Message

PROTOBUF_PATH_ABSENT = object()


class FieldPathError(RuntimeError):
    """Raised when a field path cannot be read from a value."""


def read_protobuf_field_path(message: object, path: tuple[str, ...]) -> object:
    """Read one declared singular Protobuf field path with presence semantics."""
    current = message
    for field_name in path:
        if not isinstance(current, Message):
            raise FieldPathError(f"cannot read field {field_name!r} from a non-message value")
        descriptor = current.DESCRIPTOR
        field = descriptor.fields_by_name.get(field_name)
        if field is None:
            raise FieldPathError(f"unknown field {field_name!r} on {descriptor.full_name}")
        if field.is_repeated:
            raise FieldPathError(f"repeated or map field {field_name!r} is not readable")
        if field.has_presence and not current.HasField(field_name):
            return PROTOBUF_PATH_ABSENT
        current = getattr(current, field_name)
    return current
