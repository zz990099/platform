"""Server-scoped runtime resources shared by standard behavior-tree nodes."""

from __future__ import annotations

from threading import RLock
from typing import Any, cast

from google.protobuf import message

from command_platform_sdk import Node, Publisher, ServiceClient, ServiceSpec

NODE_RUNTIME_DEPENDENCY = "node_runtime"


class NodeRuntimeError(RuntimeError):
    """Raised when shared node runtime resources conflict."""


class NodeRuntime:
    """Own one Server Node's finite cache of reusable Service clients and Publishers."""

    def __init__(self, node: Node) -> None:
        self._node = node
        self._lock = RLock()
        self._service_clients: dict[
            str,
            tuple[ServiceSpec[Any, Any], ServiceClient[Any, Any]],
        ] = {}
        self._publishers: dict[
            str,
            tuple[type[message.Message], Publisher[Any]],
        ] = {}

    def service_client[
        RequestT: message.Message,
        ResponseT: message.Message,
    ](
        self,
        uid: str,
        spec: ServiceSpec[RequestT, ResponseT],
    ) -> ServiceClient[RequestT, ResponseT]:
        """Return the fixed-UID client after lazy runtime creation.

        The same UID may be reused only with the exact same ServiceSpec. The
        caller's finite set of registered nodes bounds the cache; no UID or
        type is accepted from XML or Blackboard at runtime.
        """
        if not isinstance(spec, ServiceSpec):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("spec must be a ServiceSpec")
        if not callable(getattr(self._node, "create_client", None)):
            raise TypeError("node must provide create_client for Service nodes")
        with self._lock:
            existing = self._service_clients.get(uid)
            if existing is not None:
                existing_spec, existing_client = existing
                if existing_spec != spec:
                    raise NodeRuntimeError(
                        f"Service UID {uid!r} is already bound to "
                        f"{existing_spec.contract!r}, not {spec.contract!r}"
                    )
                return cast(ServiceClient[RequestT, ResponseT], existing_client)
            client = self._node.create_client(uid, spec)
            self._service_clients[uid] = (
                cast(ServiceSpec[Any, Any], spec),
                cast(ServiceClient[Any, Any], client),
            )
            return client

    def publisher[MessageT: message.Message](
        self,
        uid: str,
        message_type: type[MessageT],
    ) -> Publisher[MessageT]:
        """Return the fixed-UID Publisher after lazy runtime creation.

        The same UID may be reused only with the exact generated message type.
        The finite set of registered nodes bounds the cache; registration and
        unused nodes do not declare native Publishers.
        """
        raw_message_type: Any = message_type
        if (
            not isinstance(raw_message_type, type)
            or not issubclass(raw_message_type, message.Message)
            or getattr(raw_message_type, "DESCRIPTOR", None) is None
        ):
            raise TypeError("message_type must be a generated Protobuf message class")
        if not callable(getattr(self._node, "create_publisher", None)):
            raise TypeError("node must provide create_publisher for Event nodes")
        with self._lock:
            existing = self._publishers.get(uid)
            if existing is not None:
                existing_type, existing_publisher = existing
                if existing_type is not message_type:
                    raise NodeRuntimeError(
                        f"Event UID {uid!r} is already bound to "
                        f"{existing_type.DESCRIPTOR.full_name!r}, not "
                        f"{message_type.DESCRIPTOR.full_name!r}"
                    )
                return cast(Publisher[MessageT], existing_publisher)
            publisher = self._node.create_publisher(uid, message_type)
            self._publishers[uid] = (
                cast(type[message.Message], message_type),
                cast(Publisher[Any], publisher),
            )
            return publisher


__all__ = [
    "NODE_RUNTIME_DEPENDENCY",
    "NodeRuntime",
    "NodeRuntimeError",
]
