"""Open API wire framing: 4-byte big-endian length prefix + serialized ``ProtoMessage``.

Verified against the demo server (findings §4). The envelope carries ``payloadType``,
the inner message bytes and an optional ``clientMsgId`` for request/response correlation.
"""

from __future__ import annotations

import asyncio
import struct
from dataclasses import dataclass
from typing import Final

from google.protobuf.message import DecodeError, Message

from engine.transport.proto import OpenApiCommonMessages_pb2 as common
from engine.transport.proto import OpenApiMessages_pb2 as oa

_LEN: Final = struct.Struct(">I")
# Historical tick/trendbar responses are the largest messages; anything above this is a
# corrupt or hostile stream and the connection is dropped.
MAX_FRAME_BYTES: Final = 32 * 1024 * 1024


class FramingError(Exception):
    """Malformed or oversized frame: the stream is unusable and must be reconnected."""


def _payload_types() -> dict[int, type[Message]]:
    """payloadType -> message class, built from the descriptors (nothing hardcoded)."""
    out: dict[int, type[Message]] = {}
    for mod in (common, oa):
        for desc in mod.DESCRIPTOR.message_types_by_name.values():
            field = desc.fields_by_name.get("payloadType")
            if field is None or not field.has_default_value:
                continue
            cls = getattr(mod, desc.name)
            out[int(field.default_value)] = cls
    return out


PAYLOAD_TYPES: Final = _payload_types()


def payload_type_of(msg: Message) -> int:
    value = getattr(msg, "payloadType", None)
    if not isinstance(value, int) or value == 0:
        raise TypeError(f"{type(msg).__name__} has no payloadType")
    return value


def encode(msg: Message, client_msg_id: str | None = None) -> bytes:
    env = common.ProtoMessage(payloadType=payload_type_of(msg), payload=msg.SerializeToString())
    if client_msg_id is not None:
        env.clientMsgId = client_msg_id
    body = env.SerializeToString()
    if len(body) > MAX_FRAME_BYTES:
        raise FramingError(f"outgoing frame too large: {len(body)} bytes")
    return _LEN.pack(len(body)) + body


@dataclass(frozen=True, slots=True)
class Frame:
    payload_type: int
    message: Message | None  # None if the payloadType is unknown to our vendored protos
    client_msg_id: str | None
    raw_payload: bytes


def decode_body(body: bytes) -> Frame:
    env = common.ProtoMessage()
    try:
        env.ParseFromString(body)
    except DecodeError as e:
        raise FramingError(f"undecodable envelope: {e}") from None
    cid = env.clientMsgId if env.HasField("clientMsgId") else None
    cls = PAYLOAD_TYPES.get(env.payloadType)
    if cls is None:
        return Frame(env.payloadType, None, cid, env.payload)
    msg = cls()
    try:
        msg.ParseFromString(env.payload)
    except DecodeError as e:
        raise FramingError(f"undecodable {cls.__name__}: {e}") from None
    return Frame(env.payloadType, msg, cid, env.payload)


async def read_frame(reader: asyncio.StreamReader) -> Frame:
    """Read exactly one frame. Raises ``asyncio.IncompleteReadError`` on EOF."""
    header = await reader.readexactly(_LEN.size)
    (n,) = _LEN.unpack(header)
    if n > MAX_FRAME_BYTES:
        raise FramingError(f"incoming frame too large: {n} bytes")
    body = await reader.readexactly(n) if n else b""
    return decode_body(body)
