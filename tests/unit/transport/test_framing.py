from __future__ import annotations

import asyncio
import struct

import pytest

from engine.transport import framing
from engine.transport.proto import OpenApiCommonMessages_pb2 as common
from engine.transport.proto import OpenApiMessages_pb2 as oa


def _reader(data: bytes) -> asyncio.StreamReader:
    r = asyncio.StreamReader()
    r.feed_data(data)
    r.feed_eof()
    return r


def test_payload_map_covers_known_messages() -> None:
    for cls in (oa.ProtoOASpotEvent, oa.ProtoOAExecutionEvent, common.ProtoHeartbeatEvent):
        assert framing.PAYLOAD_TYPES[framing.payload_type_of(cls())] is cls


def test_encode_is_big_endian_length_prefixed() -> None:
    raw = framing.encode(oa.ProtoOAVersionReq(), "cid1")
    (n,) = struct.unpack(">I", raw[:4])
    assert n == len(raw) - 4


async def test_roundtrip_with_and_without_client_msg_id() -> None:
    spot = oa.ProtoOASpotEvent(ctidTraderAccountId=1, symbolId=41, bid=265012345, ask=265014567)
    data = framing.encode(spot, "abc") + framing.encode(common.ProtoHeartbeatEvent())
    r = _reader(data)
    f1 = await framing.read_frame(r)
    f2 = await framing.read_frame(r)
    assert f1.client_msg_id == "abc"
    assert isinstance(f1.message, oa.ProtoOASpotEvent)
    assert f1.message.bid == 265012345
    assert f2.client_msg_id is None
    assert isinstance(f2.message, common.ProtoHeartbeatEvent)
    with pytest.raises(asyncio.IncompleteReadError):
        await framing.read_frame(r)


async def test_split_across_reads() -> None:
    data = framing.encode(oa.ProtoOAVersionRes(version="102"), "x")
    r = asyncio.StreamReader()
    task = asyncio.create_task(framing.read_frame(r))
    for i in range(len(data)):
        r.feed_data(data[i : i + 1])
        await asyncio.sleep(0)
    frame = await task
    assert isinstance(frame.message, oa.ProtoOAVersionRes)
    assert frame.message.version == "102"


async def test_unknown_payload_type_is_surfaced_not_fatal() -> None:
    env = common.ProtoMessage(payloadType=59999, payload=b"\x01\x02")
    body = env.SerializeToString()
    frame = await framing.read_frame(_reader(struct.pack(">I", len(body)) + body))
    assert frame.message is None
    assert frame.payload_type == 59999


async def test_oversized_frame_rejected() -> None:
    with pytest.raises(framing.FramingError):
        await framing.read_frame(_reader(struct.pack(">I", framing.MAX_FRAME_BYTES + 1)))


async def test_garbage_body_rejected() -> None:
    body = b"\xff\xff\xff\xff"
    with pytest.raises(framing.FramingError):
        await framing.read_frame(_reader(struct.pack(">I", len(body)) + body))


def test_message_without_payload_type_rejected() -> None:
    from engine.transport.proto import OpenApiModelMessages_pb2 as model

    with pytest.raises(TypeError):
        framing.encode(model.ProtoOASymbol(symbolId=1))  # a model entity, not a message
