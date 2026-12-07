"""Short aliases for the vendored Open API protobuf modules (ADR-007).

``common``: ProtoMessage, ProtoHeartbeatEvent, ProtoErrorRes. ``common_model``: payload/error
enums. ``messages``: every ProtoOA request/response/event. ``model``: ProtoOA entities/enums.
"""

from __future__ import annotations

from engine.transport.proto import OpenApiCommonMessages_pb2 as common
from engine.transport.proto import OpenApiCommonModelMessages_pb2 as common_model
from engine.transport.proto import OpenApiMessages_pb2 as messages
from engine.transport.proto import OpenApiModelMessages_pb2 as model

__all__ = ["common", "common_model", "messages", "model"]
