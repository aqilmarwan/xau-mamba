"""Run the API against the scripted mock source (UI development, no broker needed):

uv run python -m engine.api --mock [--speed 2] [--lan]
"""

from __future__ import annotations

import argparse
import asyncio
import tempfile
from pathlib import Path

import uvicorn

from engine.api.app import create_app, resolve_bind
from engine.api.mock_source import MockSource
from engine.bus import Bus
from engine.config import REPO_ROOT, load_config
from engine.storage import Database


async def _main(args: argparse.Namespace) -> None:
    cfg = load_config()
    bus = Bus()
    with tempfile.TemporaryDirectory(prefix="xau-mock-") as tmp:
        db = await Database.open(Path(tmp) / "mock.sqlite")
        app = create_app(cfg, bus, db, dashboard_dist=REPO_ROOT / "dashboard" / "dist")
        host = resolve_bind(cfg.engine.api.host, cfg.engine.api.bind_lan)
        server = uvicorn.Server(
            uvicorn.Config(app, host=host, port=cfg.engine.api.port, log_level="info")
        )
        mock = MockSource(bus, speed=args.speed)

        async def start_mock() -> None:
            while not server.started:  # noqa: ASYNC110
                await asyncio.sleep(0.05)
            await mock.run(idle=True)

        task = asyncio.create_task(start_mock())
        try:
            await server.serve()
        finally:
            task.cancel()
            await db.close()


def main() -> None:
    p = argparse.ArgumentParser(prog="python -m engine.api")
    p.add_argument("--mock", action="store_true", required=True, help="serve the scripted mock")
    p.add_argument("--speed", type=float, default=1.0)
    asyncio.run(_main(p.parse_args()))


if __name__ == "__main__":
    main()
