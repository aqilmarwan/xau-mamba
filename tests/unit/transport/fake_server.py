"""A scriptable local Open API server speaking the real wire format (TCP or TLS).

Handlers map a request class to ``fn(request, client_msg_id) -> list[(message, cid)]`` or
``None`` (no reply: simulates a lost/ignored request). Tests can push unsolicited events,
drop connections, or freeze a connection (stop answering while keeping the socket open).
"""

from __future__ import annotations

import asyncio
import contextlib
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field

from google.protobuf.message import Message

from engine.transport import framing
from engine.transport.proto import OpenApiCommonMessages_pb2 as common
from engine.transport.proto import OpenApiMessages_pb2 as oa

Reply = list[tuple[Message, str | None]]
Handler = Callable[[Message, str | None], Reply | None]


def default_handlers() -> dict[type[Message], Handler]:
    return {
        oa.ProtoOAVersionReq: lambda _m, cid: [(oa.ProtoOAVersionRes(version="102"), cid)],
        oa.ProtoOAApplicationAuthReq: lambda _m, cid: [(oa.ProtoOAApplicationAuthRes(), cid)],
        oa.ProtoOAAccountAuthReq: lambda m, cid: [
            (oa.ProtoOAAccountAuthRes(ctidTraderAccountId=m.ctidTraderAccountId), cid)  # type: ignore[attr-defined]
        ],
    }


@dataclass
class Conn:
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    frozen: bool = False


@dataclass
class FakeOpenApiServer:
    ssl_context: ssl.SSLContext | None = None
    handlers: dict[type[Message], Handler] = field(default_factory=default_handlers)
    received: list[tuple[Message, str | None]] = field(default_factory=list)
    conns: list[Conn] = field(default_factory=list)
    accepted: int = 0
    response_delay_s: float = 0.0
    _server: asyncio.Server | None = None
    port: int = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle, "127.0.0.1", 0, ssl=self.ssl_context
        )
        self.port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        for c in list(self.conns):
            c.writer.close()
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()

    def count(self, cls: type[Message]) -> int:
        return sum(1 for m, _ in self.received if isinstance(m, cls))

    async def push(self, msg: Message, cid: str | None = None) -> None:
        """Send an unsolicited message on every live connection."""
        for c in list(self.conns):
            if not c.writer.is_closing():
                c.writer.write(framing.encode(msg, cid))
                await c.writer.drain()

    async def drop_all(self) -> None:
        for c in list(self.conns):
            c.writer.close()
        self.conns.clear()

    def freeze_all(self) -> None:
        for c in self.conns:
            c.frozen = True

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        conn = Conn(reader, writer)
        self.conns.append(conn)
        self.accepted += 1
        try:
            while True:
                frame = await framing.read_frame(reader)
                if frame.message is None:
                    continue
                self.received.append((frame.message, frame.client_msg_id))
                if conn.frozen or isinstance(frame.message, common.ProtoHeartbeatEvent):
                    continue
                handler = self.handlers.get(type(frame.message))
                if handler is None:
                    continue
                replies = handler(frame.message, frame.client_msg_id)
                if replies is None:
                    continue
                if self.response_delay_s:
                    await asyncio.sleep(self.response_delay_s)
                for msg, cid in replies:
                    writer.write(framing.encode(msg, cid))
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            if conn in self.conns:
                self.conns.remove(conn)
            writer.close()
