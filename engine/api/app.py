"""FastAPI app (CONTRACTS §7). No reset endpoint exists, by design: reset is CLI-only."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import Scope

from engine.api import backtests
from engine.api.hub import Hub
from engine.api.models import (
    WS_ADAPTER,
    BacktestComparison,
    BacktestDetail,
    BacktestRun,
    EquityPoint,
    KillRequest,
    KillResponse,
    LatencySummary,
    LimitsView,
    StateResponse,
)
from engine.api.recorder import Recorder
from engine.api.state import StateTracker
from engine.bus import Bus
from engine.config import REPO_ROOT, AppConfig
from engine.contracts import (
    ClosedTrade,
    RiskAction,
    RiskActionKind,
    RiskEvent,
    Topic,
)
from engine.storage import Database

MAX_EQUITY_POINTS = 2000
KILL_REASON = "manual: dashboard kill button"
KillHandler = Callable[[str], Awaitable[None]]
log = logging.getLogger(__name__)


def resolve_bind(host: str, bind_lan: bool) -> str:
    """127.0.0.1 unless ``api.bind_lan`` is true (then 0.0.0.0). A non-loopback ``api.host`` is
    ignored while ``bind_lan`` is false, so a typo can never expose the kill switch."""
    if bind_lan:
        return "0.0.0.0"
    return host if host in ("127.0.0.1", "localhost", "::1") else "127.0.0.1"


def _origin_ok(origin: str | None, host: str | None) -> bool:
    """Reject cross-origin WebSocket handshakes (a page on another site reading the feed)."""
    if origin is None:
        return True  # non-browser clients
    return host is not None and urlparse(origin).netloc == host


def _downsample[T](items: list[T], limit: int) -> list[T]:
    if len(items) <= limit:
        return items
    step = len(items) / limit
    out = [items[int(i * step)] for i in range(limit - 1)]
    out.append(items[-1])
    return out


class _SPAStatic(StaticFiles):
    """Static files with an index.html fallback for client-side routes."""

    async def get_response(self, path: str, scope: Scope) -> Any:
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code != 404:
                raise
            return FileResponse(Path(str(self.directory)) / "index.html")


def create_app(
    cfg: AppConfig,
    bus: Bus,
    db: Database,
    *,
    dashboard_dist: Path | None = None,
    run_background: bool = True,
    record: bool = True,
    kill_handler: KillHandler | None = None,
) -> FastAPI:
    """Build the app.

    - ``run_background=False`` skips every bus consumer (tests that drive them by hand).
    - ``record=False`` skips the SQLite recorder: the engine runs its own, and a second one
      would write every row twice.
    - ``kill_handler`` is what ``POST /kill`` calls (the engine's kill path, the same one the
      CLI uses). Without it the endpoint publishes ``RiskAction(KILL)`` on the bus instead.
    """
    api_cfg = cfg.engine.api
    tracker = StateTracker(float(cfg.risk.filters.stale_after_seconds))
    hub = Hub(bus, api_cfg.ws_tick_hz)
    recorder = Recorder(db)
    runs_dir = Path(cfg.engine.storage.runs_dir)
    if not runs_dir.is_absolute():
        runs_dir = REPO_ROOT / runs_dir

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        stored_kill = await db.get_kill_state()
        if stored_kill is not None:
            tracker.kill = stored_kill
        for stage in await db.latency_stages():
            tracker.seed_latency(stage, await db.latency_values(stage))
        tasks: list[asyncio.Task[None]] = []
        if run_background:
            tasks = [
                asyncio.create_task(tracker.run(bus), name="api-state"),
                asyncio.create_task(hub.run(), name="api-hub"),
            ]
            if record:
                tasks.append(asyncio.create_task(recorder.run(bus), name="api-recorder"))
            await asyncio.sleep(0)  # let the subscriptions register before serving
        try:
            yield
        finally:
            for t in tasks:
                t.cancel()
            for t in tasks:
                with suppress(asyncio.CancelledError):
                    await t

    app = FastAPI(title="xau-exec API", version="1", lifespan=lifespan)
    app.state.tracker = tracker
    app.state.hub = hub
    app.state.recorder = recorder

    @app.get("/state")
    async def get_state() -> StateResponse:
        return tracker.response()

    @app.get("/limits")
    async def get_limits() -> LimitsView:
        r, e = cfg.risk, cfg.engine
        return LimitsView(
            env=e.env,
            symbol=e.symbol,
            display_tz=e.display_tz,
            daily_loss_pct=r.limits.daily_loss_pct,
            trailing_dd_kill_pct=r.limits.trailing_dd_kill_pct,
            hard_loss_kill_pct=r.limits.hard_loss_kill_pct,
            margin_warn_pct=r.margin_guard.block_entries_below_pct,
            margin_close_pct=r.margin_guard.close_worst_below_pct,
            max_spread=r.filters.max_spread,
            stale_after_seconds=r.filters.stale_after_seconds,
            ws_tick_hz=e.api.ws_tick_hz,
            sharpe_threshold=r.gate.sharpe_threshold,
        )

    @app.get("/trades")
    async def get_trades(
        from_ts_ns: Annotated[int | None, Query(alias="from", ge=0)] = None,
        to_ts_ns: Annotated[int | None, Query(alias="to", ge=0)] = None,
    ) -> list[ClosedTrade]:
        return await db.closed_trades(from_ts_ns, to_ts_ns)

    @app.get("/equity")
    async def get_equity(
        from_ts_ns: Annotated[int | None, Query(alias="from", ge=0)] = None,
        to_ts_ns: Annotated[int | None, Query(alias="to", ge=0)] = None,
        max_points: Annotated[int, Query(ge=2, le=20000)] = MAX_EQUITY_POINTS,
    ) -> list[EquityPoint]:
        rows = await db.equity_snapshots(from_ts_ns, to_ts_ns)
        pts = [EquityPoint(ts_ns=a.ts_ns, equity=a.equity, balance=a.balance) for a in rows]
        return _downsample(pts, max_points)

    @app.get("/risk-events")
    async def get_risk_events(
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    ) -> list[RiskEvent]:
        return await db.risk_events(limit)

    @app.get("/latency/summary")
    async def get_latency_summary() -> LatencySummary:
        return tracker.latency_summary()

    @app.get("/backtests")
    async def list_backtests() -> list[BacktestRun]:
        return await asyncio.to_thread(backtests.list_runs, runs_dir)

    @app.get("/backtests/{run_id}")
    async def get_backtest(run_id: str) -> BacktestDetail:
        if not backtests.RUN_ID.match(run_id):
            raise HTTPException(404, "unknown run")
        run = await asyncio.to_thread(backtests.load_run, runs_dir, run_id)
        if run is None:
            raise HTTPException(404, "unknown run")
        return run

    @app.get("/backtests/{run_id}/comparison")
    async def get_comparison(
        run_id: str,
        from_ts_ns: Annotated[int | None, Query(alias="from", ge=0)] = None,
        to_ts_ns: Annotated[int | None, Query(alias="to", ge=0)] = None,
    ) -> BacktestComparison:
        """The run against what the engine has actually done on demo/live (same definitions)."""
        if not backtests.RUN_ID.match(run_id):
            raise HTTPException(404, "unknown run")
        bt = await asyncio.to_thread(backtests.backtest_side, runs_dir, run_id)
        if bt is None:
            raise HTTPException(404, "unknown run")
        trades = await db.closed_trades(from_ts_ns, to_ts_ns)
        orders = await db.orders_between(from_ts_ns, to_ts_ns)
        execs = await db.executions_between(from_ts_ns, to_ts_ns)
        ack = tracker.latency_summary().stages.get("send_to_ack")
        live = backtests.live_side(
            cfg.engine.env,
            trades,
            orders,
            execs,
            None if ack is None else (ack.p50, ack.p95),
        )
        notes = []
        if live.n_trades == 0 and not live.orders_sent:
            notes.append(f"No {cfg.engine.env} trades or orders recorded yet.")
        elif live.n_trades < 30:
            notes.append(
                f"Only {live.n_trades} {cfg.engine.env} trades: Sharpe is not meaningful yet."
            )
        return BacktestComparison(run_id=run_id, backtest=bt, live=live, notes=notes)

    @app.post("/kill", status_code=202)
    async def post_kill(body: KillRequest) -> KillResponse:
        """Ask the engine to run the kill switch. Idempotent; confirmation is the typed body."""
        del body  # validated by the schema: confirm must equal "KILL"
        if tracker.kill.killed:
            return KillResponse(accepted=True, already_killed=True, kill=tracker.kill)
        action = RiskAction(kind=RiskActionKind.KILL, position_id=None, reason=KILL_REASON)
        if kill_handler is None:
            bus.publish(Topic.RISK_ACTION, action)
        else:
            try:
                await kill_handler(KILL_REASON)
            except Exception as exc:
                log.exception("kill handler failed")
                # Belt and braces: the risk loop also listens for this action on the bus.
                with suppress(Exception):
                    bus.publish(Topic.RISK_ACTION, action)
                raise HTTPException(
                    500, f"kill handler failed ({type(exc).__name__}); fallback action published"
                ) from exc
            await asyncio.sleep(0)  # let the tracker see the KillState the handler published
        return KillResponse(accepted=True, already_killed=False, kill=tracker.kill)

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket) -> None:
        if not _origin_ok(ws.headers.get("origin"), ws.headers.get("host")):
            await ws.close(code=1008)
            return
        await ws.accept()
        client = hub.add()

        async def sender() -> None:
            while True:
                msg = await client.queue.get()
                if msg is None:
                    await ws.close(code=1013)  # try again later: client re-syncs via /state
                    return
                await ws.send_text(msg)

        async def receiver() -> None:
            while True:
                await ws.receive_text()  # ignore input; detects disconnects

        tasks = [asyncio.create_task(sender()), asyncio.create_task(receiver())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            hub.remove(client)
            with suppress(Exception, asyncio.CancelledError):
                await asyncio.gather(*tasks, return_exceptions=True)
        with suppress(WebSocketDisconnect, RuntimeError):
            await ws.close()

    dist = dashboard_dist
    if dist is not None and (dist / "index.html").is_file():
        app.mount("/", _SPAStatic(directory=dist, html=True), name="dashboard")

    _install_openapi(app)
    return app


# ----------------------------------------------------------------------------- openapi


def _decimal_as_string(node: Any) -> Any:
    """Decimals travel as JSON strings; make the schema say so (pydantic's validation-mode
    schema allows number|string, which would generate a misleading ``number | string``)."""
    if isinstance(node, dict):
        any_of = node.get("anyOf")
        if (
            isinstance(any_of, list)
            and len(any_of) == 2
            and {x.get("type") for x in any_of if isinstance(x, dict)} == {"number", "string"}
        ):
            out = {k: v for k, v in node.items() if k != "anyOf"}
            out["type"] = "string"
            return {k: _decimal_as_string(v) for k, v in out.items()}
        return {k: _decimal_as_string(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_decimal_as_string(v) for v in node]
    return node


def build_openapi(app: FastAPI) -> dict[str, Any]:
    """OpenAPI document including the WebSocket message schemas (``WsMessage``)."""
    from fastapi.openapi.utils import get_openapi

    schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
    ws_schema = WS_ADAPTER.json_schema(
        ref_template="#/components/schemas/{model}", mode="serialization"
    )
    defs = ws_schema.pop("$defs", {})
    comps = schema.setdefault("components", {}).setdefault("schemas", {})
    for name, definition in defs.items():
        comps.setdefault(name, definition)
    comps["WsMessage"] = ws_schema
    return _decimal_as_string(schema)  # type: ignore[no-any-return]


def _install_openapi(app: FastAPI) -> None:
    def custom() -> dict[str, Any]:
        if app.openapi_schema is None:
            app.openapi_schema = build_openapi(app)
        return app.openapi_schema

    app.openapi = custom  # type: ignore[method-assign]
