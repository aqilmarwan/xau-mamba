"""Run the app under a REAL uvicorn server: TestClient bypasses the network stack and would
not notice a missing WebSocket backend (websockets/wsproto)."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal as D

import uvicorn
import websockets

from engine.api import create_app
from engine.api.models import WS_ADAPTER
from engine.bus import Bus
from engine.config import AppConfig
from engine.contracts import KillState, Tick, Topic
from engine.storage import Database


async def test_ws_works_under_real_uvicorn(cfg: AppConfig, tmp_path) -> None:  # type: ignore[no-untyped-def]
    bus = Bus()
    db = await Database.open(tmp_path / "real.sqlite")
    server = uvicorn.Server(
        uvicorn.Config(create_app(cfg, bus, db), host="127.0.0.1", port=0, log_level="warning")
    )
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        async with websockets.connect(f"ws://127.0.0.1:{port}/ws") as ws:
            bus.publish(Topic.KILL, KillState(killed=True, reason="x", ts_ns=5))
            bus.publish(Topic.TICK, Tick(ts_ns=6, recv_ts_ns=6, bid=D("2650.10"), ask=D("2650.25")))
            got = [json.loads(await asyncio.wait_for(ws.recv(), 5)) for _ in range(2)]
        assert {g["type"] for g in got} == {"kill", "tick"}
        for g in got:
            WS_ADAPTER.validate_python(g)
    finally:
        server.should_exit = True
        await task
        await db.close()
