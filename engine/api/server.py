"""Run the API inside the engine's event loop (production; ``python -m engine.api --mock``
is for UI development only).

``ApiServer`` wraps ``uvicorn.Server`` so the engine owns the signal handlers and the
lifecycle: ``await api.start()`` returns once the socket is listening (or raises), and
``await api.stop()`` shuts it down. The bind address follows ``resolve_bind``: loopback unless
``api.bind_lan`` is true."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Iterator
from pathlib import Path

import uvicorn

from engine.api.app import KillHandler, create_app, resolve_bind
from engine.bus import Bus
from engine.config import AppConfig
from engine.storage import Database

log = logging.getLogger(__name__)


class _EmbeddedServer(uvicorn.Server):
    """uvicorn without its own SIGINT/SIGTERM handlers: the engine's handlers stay in charge."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


class ApiServer:
    def __init__(
        self,
        cfg: AppConfig,
        bus: Bus,
        db: Database,
        *,
        kill: KillHandler | None = None,
        dashboard_dist: Path | None = None,
        record: bool = False,
        port: int | None = None,
        start_timeout_s: float = 10.0,
    ) -> None:
        """``record=False`` by default: the engine runs the storage recorder itself."""
        api = cfg.engine.api
        self.host = resolve_bind(api.host, api.bind_lan)
        self._start_timeout_s = start_timeout_s
        self.app = create_app(
            cfg, bus, db, dashboard_dist=dashboard_dist, record=record, kill_handler=kill
        )
        self._server = _EmbeddedServer(
            uvicorn.Config(
                self.app,
                host=self.host,
                port=api.port if port is None else port,
                log_level="warning",
                access_log=False,
            )
        )
        self._task: asyncio.Task[None] | None = None

    @property
    def port(self) -> int:
        """The bound port (useful when started with ``port=0``)."""
        servers = self._server.servers
        if not servers or not servers[0].sockets:
            raise RuntimeError("API server is not listening")
        return int(servers[0].sockets[0].getsockname()[1])

    async def _serve(self) -> None:
        try:
            await self._server.serve()
        except SystemExit as exc:
            # uvicorn calls sys.exit(1) when it cannot bind; never let that kill the engine loop.
            raise RuntimeError(f"uvicorn exited with status {exc.code} (port in use?)") from None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._serve(), name="api-server")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._start_timeout_s
        while not self._server.started:
            if self._task.done():
                exc = self._task.exception() if not self._task.cancelled() else None
                raise RuntimeError(f"API server failed to start: {exc or 'exited'}")
            if loop.time() > deadline:
                await self.stop()
                raise RuntimeError("API server did not start in time")
            await asyncio.sleep(0.02)
        log.warning("dashboard API listening on %s:%s", self.host, self.port)

    async def stop(self) -> None:
        self._server.should_exit = True
        if self._task is not None:
            task, self._task = self._task, None
            try:
                await asyncio.wait_for(task, 5)
            except TimeoutError:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            except Exception:
                log.exception("API server stopped with an error")
